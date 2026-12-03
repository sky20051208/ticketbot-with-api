"""ibon 送單。三條路，由場次型態決定走哪一條：

| 函式 | 頁面 | 什麼場次 | 怎麼送 |
|------|------|----------|--------|
| `buy_quantity` | UTK0201_001 / UTK0202 | 電腦配位、不劃位 | 標準 ASP.NET postback（`__doPostBack`） |
| `buy_seats`    | UTK0205               | 自行選位          | ajax `action=ADD_SHOPPING_CAR` |
| `buy_rush`     | Angular               | `Rush=1`          | AES 加密訂單 → 直接開 UTK0206_0 |

**共通**：ibon 不是用 HTTP status 表達成敗（照樣回 200），要看落點網址有沒有到
`UTK0206`（購物車）或回應裡有沒有 `alert('…')`。所以每支都回 `(cart_url, reason)`，
`cart_url` 有值才是真的搶到。
"""
import time
from urllib.parse import quote, urlencode

from ibon_api import ORDERS, UTK02, CART_URL, RUSH_CART_URL, TICKET, parsing, crypto
from ibon_api.catalog import get_iv, send_buy_data
from ibon_api.session import page_headers, post_headers

# 回傳的原因碼。除了 fatal 那幾個以外都可以重試。
REASON_OK = "ok"
REASON_SOLD_OUT = "sold_out"        # 這區剛好被買光 / 張數不夠 → 回頭等回流
REASON_NO_TYPE = "no_type"          # 沒有符合條件的票種 —— 重試無用
REASON_NOT_ENOUGH = "not_enough"    # 剩餘不足指定張數（REQUIRE_FULL_AMOUNT）
REASON_NOT_LOGGED = "not_logged"    # 伺服器叫你登入 —— 重試無用
REASON_RECAPTCHA = "recaptcha"      # 這場開了 reCAPTCHA v3，純封包過不了 —— 重試無用
REASON_BLOCKED = "blocked"          # HTTP 4xx/5xx、逾時
REASON_WAF = "waf"                  # orders 自家 WAF 的「連線安全檢查」→ 要長時間退避
REASON_UNKNOWN = "unknown"          # 伺服器回了沒見過的訊息

FATAL = {REASON_NO_TYPE, REASON_NOT_LOGGED, REASON_RECAPTCHA}

# 回應訊息 → 原因碼。ibon 的錯誤都是中文 alert，沒有錯誤碼可用。
_MSG_RULES = [
    (("已售完", "售完", "無座位", "座位不足", "已無票"), REASON_SOLD_OUT),
    (("張數不足", "剩餘張數", "超過"), REASON_NOT_ENOUGH),
    (("登入", "會員"), REASON_NOT_LOGGED),
    (("驗證", "recaptcha"), REASON_RECAPTCHA),
]


def classify(msg: str) -> str:
    low = (msg or "").casefold()
    for words, reason in _MSG_RULES:
        if any(w.casefold() in low for w in words):
            return reason
    return REASON_UNKNOWN


def _landed_in_cart(url: str, body: str) -> str:
    """判斷這發有沒有真的進購物車。ASP.NET postback 成功是 302 → curl 自動跟，
    落點會是 UTK0206；有些版本改成回一段 JS 叫瀏覽器跳，所以兩種都看。"""
    if "UTK0206" in (url or ""):
        return url
    return parsing.cart_from_js(body or "")


# ------------------------------------------------------------------ 電腦配位 / 不劃位

def buy_quantity(session, page_url: str, html: str, amount: int,
                 keyword: str = "", exclude: str = "", require_full: bool = False,
                 not_consecutive: bool = True, timeout: float = 20.0) -> tuple[str, str]:
    """張數頁（UTK0201_001 電腦配位 / UTK0202 不劃位）→ 購物車。

    做的事就是把整頁的 hidden 欄位原封不動送回去，加上：
      `__EVENTTARGET` = 「下一步」那顆的 postback 目標（頁面之間名字不同，見 parsing）
      選中票種的 `AMOUNT_DDL` = 張數
      `notConsecutive` = on（**預設勾**：不接受不連位的話，剩下的零散位子等於放棄，
                          搶票情境幾乎都寧可拿到不連號的票）

    `html` 是呼叫端剛 GET 回來的同一頁 —— `__VIEWSTATE` 有時效，不要拿舊的。
    """
    if parsing.needs_recaptcha(html):
        return "", REASON_RECAPTCHA
    page = parsing.parse_qty_page(html)
    if not page["submit"]:
        return "", REASON_UNKNOWN
    if page["avail"] is not None and page["avail"] <= 0:
        return "", REASON_SOLD_OUT
    if require_full and page["avail"] is not None and page["avail"] < amount:
        return "", REASON_NOT_ENOUGH

    row = parsing.select_qty_row(page["rows"], keyword=keyword, exclude=exclude,
                                 amount=amount, require_full=require_full)
    if row is None:
        return "", (REASON_NOT_ENOUGH if page["rows"] else REASON_NO_TYPE)
    take = min(amount, row["max"])
    if take <= 0:
        return "", REASON_SOLD_OUT
    if require_full and take < amount:
        return "", REASON_NOT_ENOUGH

    form = dict(page["fields"])
    form["__EVENTTARGET"] = page["submit"]
    form["__EVENTARGUMENT"] = ""
    for r in page["rows"]:                       # 其餘票種明確歸零，別讓它沿用頁面預設
        form[r["select"]] = "0"
    form[row["select"]] = str(take)
    if page["has_not_consecutive"] and not_consecutive:
        form["ctl00$ContentPlaceHolder1$notConsecutive"] = "on"

    print(f"[SEND] {row['name']} ${row['price']} × {take} 張"
          + (f"（該區剩 {page['avail']}）" if page["avail"] is not None else ""))
    t0 = time.perf_counter()
    try:
        res = session.post(page_url, data=form, headers=post_headers(page_url),
                           timeout=timeout, allow_redirects=True)
    except Exception as e:
        print(f"[SEND] 送出失敗: {e!r}")
        return "", REASON_BLOCKED
    body = res.content.decode("utf-8", "replace")
    print(f"[SEND] HTTP {res.status_code} {round((time.perf_counter() - t0) * 1000)}ms "
          f"→ {res.url}")
    if parsing.access_denied(body):
        return "", REASON_WAF
    if res.status_code >= 400:
        return "", REASON_BLOCKED

    cart = _landed_in_cart(str(res.url), body)
    if cart:
        return cart, REASON_OK
    msg = parsing.page_message(body)
    print(f"[SEND] 沒進購物車，伺服器說: {msg or '(沒有訊息)'}")
    return "", classify(msg)


# ------------------------------------------------------------------ 自行選位

def buy_seats(session, page_url: str, html: str, amount: int,
              keyword: str = "", exclude: str = "", require_full: bool = False,
              timeout: float = 20.0) -> tuple[str, str]:
    """UTK0205 自行選位 → 購物車。封包逐字對齊頁面 inline 的 `addShoppingCart()`。

    **欄位順序跟「不存在的欄位要送 `undefined`」都是照抄的**：這頁沒有
    `LOGIN_ID` / `LOGIN_PWD` / `CHK` / `MOVIE_TYPE` 這些 input，jQuery 的
    `$(...).val()` 對空集合回 `undefined`，字串相接之後真瀏覽器送出去的就是
    `LOGIN_ID=undefined`。伺服器是照瀏覽器的送法寫的，照做最安全。

    `GOOGLEV3_TOKEN` 一律送空的 —— 實測的活動都沒載 reCAPTCHA（真的有開的話
    `parsing.needs_recaptcha` 會先擋下來）。
    """
    if parsing.needs_recaptcha(html):
        return "", REASON_RECAPTCHA
    page = parsing.parse_seat_page(html)
    f = page["fields"]

    def fld(name: str) -> str:
        """hidden 欄位；頁面上沒有這個 input 時回 `undefined`（= 瀏覽器的行為）。"""
        return f.get(f"ctl00$ContentPlaceHolder1${name}", "undefined")

    if not page["price_types"]:
        return "", REASON_NO_TYPE
    ptype = page["price_types"][0]
    if len(page["price_types"]) > 1:
        pick = parsing.select_qty_row(
            [{"name": t["label"], "memo": "", "price": "", "select": t["id"], "max": 99}
             for t in page["price_types"]], keyword=keyword, exclude=exclude)
        if pick is None:
            return "", REASON_NO_TYPE
        ptype = next(t for t in page["price_types"] if t["id"] == pick["select"])

    seats = parsing.pick_seats(page["rows"], amount)
    if not seats:
        return "", REASON_SOLD_OUT
    if require_full and len(seats) < amount:
        return "", REASON_NOT_ENOUGH

    # 票種顯示字是「全票-NT$6,500」，官方就是這樣 split 出名稱跟價格的
    label = ptype["label"]
    body = (
        f"PERFORMANCE_ID={fld('PERFORMANCE_ID')}"
        f"&PRODUCT_ID={fld('PRODUCT_ID')}"
        f"&PRODUCT_CATEGORY_ID={fld('PRODUCT_CATEGORY_ID')}"
        f"&GROUP_ID={fld('GROUP_ID')}"
        f"&PLACE_ID={fld('PLACE_ID')}"
        f"&PRICE_AREA_ID={fld('PRICE_AREA_ID')}"
        f"&PRICE_TYPE_ID={ptype['id']}"
        f"&PRICE_TYPE_NAME={label.split('-')[0]}"
        f"&PRICE={label.split('$')[1] if '$' in label else ''}"
        f"&LOGIN_ID={fld('LOGIN_ID')}"
        f"&LOGIN_PWD={fld('LOGIN_PWD')}"
        f"&ACTIVITY_GROUP_ID={fld('ACTIVITY_GROUP_ID')}"
        f"&ACTIVITY_GROUP_ITEM_ID={fld('ACTIVITY_GROUP_ITEM_ID')}"
        f"&QUANTITY_LIMIT={fld('QUANTITY_LIMIT')}"
        f"&CHK_VERIFY={fld('CHK')}"
        f"&DOC_MEMO={fld('DOC_MEMO')}"
        f"&action=ADD_SHOPPING_CAR"
        f"&seats={parsing.seats_param(seats)}"
        f"&MOVIE_TYPE={fld('MOVIE_TYPE')}"
        f"&GOOGLEV3_TOKEN="
        f"&sender=jquery"
    )
    print(f"[SEND] {label} × {len(seats)} 位: {', '.join(seats)}")
    t0 = time.perf_counter()
    try:
        res = session.post(f"{UTK02}/UTK0205_.aspx", data=body.encode("utf-8"),
                           headers=post_headers(page_url), timeout=timeout)
    except Exception as e:
        print(f"[SEND] 送出失敗: {e!r}")
        return "", REASON_BLOCKED
    text = res.content.decode("utf-8", "replace")
    print(f"[SEND] HTTP {res.status_code} {round((time.perf_counter() - t0) * 1000)}ms")
    if parsing.access_denied(text):
        return "", REASON_WAF
    if res.status_code >= 400:
        return "", REASON_BLOCKED
    cart = parsing.cart_from_js(text)
    if cart:
        return cart, REASON_OK
    msg = parsing.page_message(text)
    print(f"[SEND] 沒進購物車，伺服器說: {msg or text.strip()[:150] or '(空回應)'}")
    return "", classify(msg)


# ------------------------------------------------------------------ Rush（Angular）

def build_rush_order(performance_id: str, activity_id: str, area_id: str,
                     picks: list[tuple[str, int]], verify: dict | None = None,
                     not_consecutive: bool = True) -> dict:
    """Rush 模式的訂單物件，欄位逐字對齊 EventBuy 的 `Send()`。

    `picks` = [(PerformancesPriceTypes_Id, 張數), …]（官方只送 `Buy > 0` 的票種）。
    `verify` 是 `/Vaildate` 過關後拿到的 `{EntranceVerifyID, MemberTypeId, MemberTypeItemId}`，
    沒有入場驗證的場次三個都是空字串（官方也照送空的）。
    `VerifyPKNO` 固定是 `"{PERFORMANCE_ID}#{MemberTypeItemId}"`。
    """
    v = verify or {}
    return {
        "Performance_Id": performance_id,
        "notConsecutive": "1" if not_consecutive else "0",
        "active_id": str(activity_id),
        "OrdersItems_Info": [{
            "PerformancesPriceAreas_Id": area_id,
            "PerformancesPriceTypes_Id": type_id,
            "Quantity": int(qty),
            "EntranceVerifyID": v.get("EntranceVerifyID", ""),
            "member_type_id": v.get("MemberTypeId", ""),
            "VerifyPKNO": f"{performance_id}#{v.get('MemberTypeItemId', '')}",
        } for type_id, qty in picks],
    }


def buy_rush(session, order: dict, timeout: float = 20.0) -> tuple[str, str]:
    """Rush 模式送單：`GetBuyData`（埋點）→ `GetIV` → AES → 直接 GET 購物車。

    **這條路沒有「送單 API」** —— 官方前端就是把整張訂單加密塞在網址裡丟給
    `UTK0206_0.aspx`，由購物車頁自己解密建單。所以「有沒有搶到」要看那一頁的內容。
    """
    send_buy_data(session, order)
    try:
        iv = get_iv(session)
    except Exception as e:
        print(f"[RUSH] GetIV 失敗: {e}")
        return "", REASON_BLOCKED
    if not iv.get("User_id"):
        return "", REASON_NOT_LOGGED
    if not iv.get("IV"):
        return "", REASON_UNKNOWN

    data = crypto.encrypt_order(order, iv["IV"])
    url = (f"{RUSH_CART_URL}?User_id={quote(str(iv['User_id']))}"
           f"&Buy_DateTime={quote(str(iv.get('Buy_DateTime', '')))}"
           f"&EncryptData={quote(data, safe='')}")
    print(f"[SEND] Rush 直送購物車（{len(order['OrdersItems_Info'])} 個票種）")
    t0 = time.perf_counter()
    try:
        res = session.get(url, headers=page_headers(f"{TICKET}/"), timeout=timeout)
    except Exception as e:
        print(f"[SEND] 送出失敗: {e!r}")
        return "", REASON_BLOCKED
    body = res.content.decode("utf-8", "replace")
    print(f"[SEND] HTTP {res.status_code} {round((time.perf_counter() - t0) * 1000)}ms "
          f"→ {res.url}")
    if parsing.access_denied(body):
        return "", REASON_WAF
    if res.status_code >= 400:
        return "", REASON_BLOCKED
    msg = parsing.page_message(body)
    if msg:
        print(f"[SEND] 伺服器說: {msg}")
        return "", classify(msg)
    if "UTK0206" in str(res.url):
        return CART_URL, REASON_OK
    return "", REASON_UNKNOWN


def cart_has_items(session, timeout: float = 20.0) -> bool:
    """搶到之後再確認一次購物車真的有東西（Rush 那條路靠落點判斷，保險一點）。"""
    try:
        res = session.get(CART_URL, headers=page_headers(), timeout=timeout)
    except Exception:
        return False
    body = res.content.decode("utf-8", "replace")
    return "PAY_METOD_ROOT" in body and "總計" in body
