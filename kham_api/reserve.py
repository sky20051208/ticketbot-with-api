"""寬宏送單：讀選位頁 → 挑票種/座位 + 解驗證碼 → POST ADD_SHOPPING_CAR（驗證碼錯自動重試）。

送單封包（逐字對齊 UTK0205.min.js 的 addShoppingCart，2026-09-17 重抓）：
  POST UTK0205_.aspx  (application/x-www-form-urlencoded; charset=UTF-8)
  - 欄位順序、編碼都照官方：**只有 LOGIN_PWD / SEATS / _INFO 有 encodeURIComponent**，
    其餘（包含 DOC_MEMO 那串 JSON，裡面有 `+`）是原樣串進去的。伺服器是照瀏覽器的送法
    寫的，逐字相同最安全，不要「好心」幫它全部 encode
  - LOGIN_PWD = encodeURIComponent("㎞" + base64(UTF-8 密碼))；已登入時密碼欄是空的 → 只剩 "㎞"
  - _INFO = {"loadtime": 頁面給的載入時間, "timestamp": 按下送出的 ms}，官方新加的欄位
  - 官方按下送出後會 setTimeout(maxWaitTime) 才真的 POST（目前是 0），這裡照做
  回應是一段 JS（官方 globalEval）。2026-12-13 實測成功是 `top.location.replace('UTK0206_.aspx')`
  （前面可能包一層 alert1「加入購物車完成，請於 10 分鐘內完成結帳」）；座位被搶是
  alert1「有部分座位已被訂走」+ `top.location.href = top.location.href`。
 **成功特徵只認一個：location 指向購物車 UTK0206**；
  其餘一律算失敗（含跳去別頁的 location），含「驗證碼」的換一張立刻重試，剩下的回清票迴圈。

驗證碼：/pic.aspx，選位頁 TYPE=UTK0205（登入頁 UTK1306、不劃位的張數頁 UTK0202），大小寫不敏感。
session 只認最後一張，所以要「抓圖 → 辨識 → 送單」一條龍，中間不能再抓別張 ——
這也是選位頁改成 fetch、不整頁導航的原因之一：真的打開選位頁，頁面自己的 jquery.captcha
會非同步抓一張，跟我們的搶先後，輸了就驗證碼錯。
"""
import time
import json
import base64
import asyncio
import re
import urllib.parse

from kham_api import BASE, parsing, captcha
from kham_api.browser_session import page_fetch, utk02_url


async def _get_captcha_bytes(tab, referrer: str, kind: str = "UTK0205"):
    """抓一張新驗證碼（成為 session 當前預期值）→ 回 image bytes。"""
    js = (
        "(async()=>{try{"
        f"const r=await fetch('/pic.aspx?TYPE={kind}&ts='+Date.now(),"
        f"{{credentials:'include',referrer:{json.dumps(utk02_url(referrer))}}});"
        "const b=await r.blob();"
        "return await new Promise(res=>{const f=new FileReader();f.onload=()=>res(f.result);f.readAsDataURL(b);});"
        "}catch(e){return 'ERR:'+e;}})()"
    )
    data = await read_js_await(tab, js)
    if data and str(data).startswith("data:image"):
        return base64.b64decode(str(data).split(",", 1)[1])
    return None


# add_to_cart 回傳的原因碼。除了 NO_TYPE（設定問題）以外都可以重試。
REASON_OK = "ok"                    # 搶到了
REASON_EMPTY = "empty_page"         # 選位頁沒座位資料（頁面還沒好 / 被導走）
REASON_NO_TYPE = "no_type"          # 沒有符合條件的票種 —— 重試無用
REASON_NO_SEAT = "no_seat"          # 這區空位剛好被買光
REASON_NOT_ENOUGH = "not_enough"    # 剩餘不足指定張數（REQUIRE_FULL_AMOUNT）
REASON_CAPTCHA = "captcha"          # 驗證碼一直錯 / POST 一直失敗
REASON_FAILED = "failed"            # 回應沒有成功特徵（原文會印出來）


async def read_js_await(tab, expr):
    try:
        return await tab.evaluate(expr, await_promise=True, return_by_value=True)
    except Exception as e:
        print(f"[JS] await 讀取失敗: {e!r}")
        return None


def _enc(s: str) -> str:
    """= JS encodeURIComponent（比 quote 多保留 !~*'()）。"""
    return urllib.parse.quote(s, safe="!~*'()")


def _login_pwd(pwd: str) -> str:
    return _enc("㎞" + base64.b64encode(pwd.encode("utf-8")).decode("ascii"))


def build_body(fields: dict, chk: str, seats_json: str, info_json: str) -> str:
    """bot 一定是已登入狀態，密碼欄是空的（頁內登入那條路不走）。"""
    f = fields.get
    return (
        f"PERFORMANCE_ID={f('PERFORMANCE_ID', '')}"
        f"&PRODUCT_ID={f('PRODUCT_ID', '')}"
        f"&PRODUCT_CATEGORY_ID={f('PRODUCT_CATEGORY_ID', '')}"
        f"&GROUP_ID={f('GROUP_ID', '')}"
        f"&PLACE_ID={f('PLACE_ID', '')}"
        f"&PERFORMANCE_PRICE_AREA_ID={f('PRICE_AREA_ID', '')}"
        f"&LOGIN_ID={f('LOGIN_ID', '')}"
        f"&LOGIN_PWD={_login_pwd('')}"
        f"&ACTIVITY_GROUP_ID={f('ACTIVITY_GROUP_ID', '')}"
        f"&ACTIVITY_GROUP_ITEM_ID={f('ACTIVITY_GROUP_ITEM_ID', '')}"
        f"&QUANTITY_LIMIT={f('QUANTITY_LIMIT', '')}"
        f"&NOT_MIX={f('NOT_MIX', '')}"
        f"&CLOSE_3D={f('CLOSE_3D', '')}"
        f"&isMarketAmerica={f('isMarketAmerica', '')}"
        f"&NO_SELL_ON_WEBSITE={f('NO_SELL_ON_WEBSITE', '')}"
        f"&IS_NAME_BASED={f('IS_NAME_BASED', '')}"
        f"&CHK_VERIFY={chk}"
        f"&DOC_MEMO={f('DOC_MEMO', '')}"
        f"&action=ADD_SHOPPING_CAR&SEATS={_enc(seats_json)}"
        f"&_INFO={_enc(info_json)}"
        f"&sender=jquery"
    )


def _redirect_target(js_text: str) -> str | None:
    m = re.search(r"location(?:\.replace\(|\.assign\(|(?:\.href)?\s*=)\s*['\"]([^'\"]+)['\"]", js_text)
    if not m:
        return None
    return urllib.parse.urljoin(f"{BASE}/application/UTK02/UTK0205_.aspx", m.group(1))


def cart_url(js_text: str) -> str | None:
    """成功特徵：回應要把頁面導向購物車 UTK0206。其他回應（含導向別頁）一律 None。"""
    url = _redirect_target(js_text)
    return url if url and "utk0206" in url.lower() else None


async def add_to_cart(tab, seat_url: str, seat_html: str, *, amount: int, keyword: str,
                      exclude: str, require_full: bool = False,
                      max_retry: int = 6) -> tuple[str | None, str]:
    """拿 fetch 回來的選位頁 HTML：挑票種 + 挑座位 + 解驗證碼 + POST。驗證碼錯換一張重試。

    回 (購物車 URL, 原因)。原因是給清票迴圈判斷要不要重來的，值見 REASON_*：
    `no_type` 是設定問題，重試無用；其他原因呼叫端一律繼續清票。"""
    state = parsing.parse_seat_page(seat_html)
    if not state["seats"]:
        print("[RESERVE] 選位頁沒有座位資料（頁面還沒好或被導走）")
        return None, REASON_EMPTY

    types = state["types"]
    ttype = parsing.select_ticket_type(types, keyword=keyword, exclude=exclude)
    if not ttype:
        print(f"[RESERVE] 沒有符合條件的票種（types={[t['name'] for t in types]}）")
        return None, REASON_NO_TYPE

    limit = int(state["fields"].get("QUANTITY_LIMIT") or 0)
    if limit and amount > limit:
        print(f"[RESERVE] 張數 {amount} 超過本場上限 {limit}，改買 {limit} 張")
        amount = limit

    picked, how = parsing.pick_seats(state["seats"], amount, exclude=exclude)
    if not picked:
        print("[RESERVE] 這區已經沒有空位了")
        return None, REASON_NO_SEAT
    if len(picked) < amount and require_full:
        print(f"[RESERVE] 只剩 {len(picked)} 個空位 < {amount} 張，REQUIRE_FULL_AMOUNT 開著所以不買")
        return None, REASON_NOT_ENOUGH
    print(f"[RESERVE] 票種={ttype['name']}({ttype['price']}) 選 {len(picked)} 位【{how}】: "
          + ", ".join(s["label"] for s in picked))

    seats_json = parsing.build_add_cart_seats(picked, ttype["type_id"], ttype["z"])
    return await _submit(tab, seat_url, state, kind="UTK0205", post_url="UTK0205_.aspx",
                         make_body=lambda chk, info: build_body(state["fields"], chk, seats_json, info),
                         max_retry=max_retry)


async def _submit(tab, page_url: str, state: dict, *, kind: str, post_url: str, make_body,
                  max_retry: int) -> tuple[str | None, str]:
    """抓驗證碼 → POST，驗證碼錯換一張重試。三種送單頁共用。"""
    t_enter = time.monotonic()
    wait_ms = state["max_wait_ms"]
    if wait_ms:
        print(f"[RESERVE] 頁面設了 maxWaitTime={wait_ms}ms，送單前會照官方等這麼久")
    if not state["loadtime"]:
        print("[RESERVE] ⚠️ 頁面沒有 _info.loadtime，_INFO 只能送空字串（官方格式可能又改了）")

    for attempt in range(1, max_retry + 1):
        cap = await _get_captcha_bytes(tab, page_url, kind)
        chk = captcha.recognize(cap) if cap else ""
        if len(chk) != 4:
            # 長度不對一定是錯的，換一張就好，不值得浪費一發 POST
            print(f"[RESERVE] #{attempt} 驗證碼抓取/辨識失敗（{chk!r}），換一張")
            continue
        info_json = parsing.build_info(state["loadtime"], int(time.time() * 1000))
        if wait_ms:
            await asyncio.sleep(wait_ms / 1000)
        body = make_body(chk, info_json)
        res = await page_fetch(tab, post_url, method="POST", body=body, referrer=page_url,
                               headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                                        "X-Requested-With": "XMLHttpRequest"})
        if not res.get("ok"):
            print(f"[RESERVE] #{attempt} POST 失敗: {res.get('error')}")
            continue
        text = res.get("text") or ""
        cart = cart_url(text)
        if cart:
            print(f"[RESERVE] ✅ 加入購物車成功（驗證碼={chk}，第 {attempt} 次）→ {cart}")
            return cart, REASON_OK
        if "驗證碼" in text:
            print(f"[RESERVE] #{attempt} 驗證碼錯（{chk}），換一張重試")
            continue
        if res.get("status") == 408:
            # 408 原因還不明（格式跟官方一致、且偶爾會成功）：留證據，看是哪一層回的、跟時間差有沒有關
            print(f"[RESERVE] 408 證據: 距進頁 {time.monotonic() - t_enter:.2f}s、body {len(body)}B、"
                  f"headers={json.dumps(res.get('headers') or {}, ensure_ascii=False)}")
        # 沒有成功特徵 = 失敗。座位被搶走 / 尚未開賣等格式還沒實測過，原文印出來留證據
        print(f"[RESERVE] #{attempt} 未成功，回應: {json.dumps(text[:300], ensure_ascii=False)}")
        return None, REASON_FAILED

    print("[RESERVE] 重試用盡仍未加入購物車")
    return None, REASON_CAPTCHA


def build_quantity_body(fields: dict, chk: str, seats_json: str, info_json: str, *,
                        area_id: str, area_name: str, last_amount: int,
                        accept_split: bool | None) -> str:
    """UTK0202 / UTK0201_001 的送單 body（欄位順序、編碼照官方 addShoppingCart）。
    accept_split：只有電腦配位有（「接受不連位座位」勾選框），不劃位傳 None。"""
    f = fields.get
    atype = "" if accept_split is None else f"&ATYPE_CHECKED={'Y' if accept_split else 'N'}"
    return (
        f"PERFORMANCE_ID={f('PERFORMANCE_ID', '')}"
        f"&PRODUCT_ID={f('PRODUCT_ID', '')}"
        f"&PRODUCT_CATEGORY_ID={f('PRODUCT_CATEGORY_ID', '')}"
        f"&PLACE_ID={f('PLACE_ID', '')}"
        f"&PERFORMANCE_PRICE_AREA_ID={area_id}"
        f"&PRICE_AREA_NAME={_enc(area_name)}"
        f"&ACTIVITY_GROUP_ID={f('ACTIVITY_GROUP_ID', '')}"
        f"&ACTIVITY_GROUP_ITEM_ID={f('ACTIVITY_GROUP_ITEM_ID', '')}"
        f"&QUANTITY_LIMIT={f('QUANTITY_LIMIT') or 0}"
        f"&LAST_AMOUNT={last_amount}"
        f"&IS_NONSEAT_USE_SERIALNO={f('IS_NONSEAT_USE_SERIALNO', '')}"
        f"&NOT_MIX={f('NOT_MIX', '')}"
        f"&CLOSE_3D={f('CLOSE_3D', '')}"
        f"&isMarketAmerica={f('isMarketAmerica', '')}"
        f"&NO_SELL_ON_WEBSITE={f('NO_SELL_ON_WEBSITE', '')}"
        f"&IS_NAME_BASED={f('IS_NAME_BASED', '')}"
        f"&DOC_MEMO={f('DOC_MEMO', '')}"
        f"&LOGIN_ID={f('LOGIN_ID', '')}"
        f"&LOGIN_PWD={_login_pwd('')}"
        f"&CHK_VERIFY={chk}{atype}"
        f"&action=ADD_SHOPPING_CAR&SEATS={_enc(seats_json)}"
        f"&_INFO={_enc(info_json)}"
        f"&sender=jquery"
    )


async def add_quantity(tab, page_url: str, state: dict, *, allocate: bool, amount: int,
                       keyword: str, exclude: str, require_full: bool = False,
                       accept_split: bool = False, area: dict | None = None,
                       max_retry: int = 6) -> tuple[str | None, str]:
    """張數頁送單。state = parsing.parse_quantity_page()；allocate=True 是電腦配位。
    area：不劃位頁選中的票區（parse_quantity_page 的 areas 元素）；電腦配位用頁面的 hidden 欄位。"""
    fields = state["fields"]
    if allocate:
        area_id = fields.get("PERFORMANCE_PRICE_AREA_ID", "")
        area_name = fields.get("AREA_NAME", "")
        remain = int(fields.get("LAST_AMOUNT") or 0)
    else:
        area_id, area_name, remain = (area["area_id"], area["name"], area["avail"]) if area else ("", "", 0)
    if not area_id or remain <= 0 or not state["types"]:
        print("[RESERVE] 張數頁沒有可買的票")
        return None, REASON_NO_SEAT

    ttype = parsing.select_ticket_type(state["types"], keyword=keyword, exclude=exclude)
    if not ttype:
        print(f"[RESERVE] 沒有符合條件的票種（types={[t['name'] for t in state['types']]}）")
        return None, REASON_NO_TYPE

    limit = int(fields.get("QUANTITY_LIMIT") or 0)
    if limit and amount > limit:
        print(f"[RESERVE] 張數 {amount} 超過本場上限 {limit}，改買 {limit} 張")
        amount = limit
    if remain < amount:
        if require_full:
            print(f"[RESERVE] 只剩 {remain} 張 < {amount} 張，REQUIRE_FULL_AMOUNT 開著所以不買")
            return None, REASON_NOT_ENOUGH
        amount = remain
    how = "" if not allocate else "【接受不連位】" if accept_split else "【只要連號】"
    print(f"[RESERVE] 票種={ttype['name']}({ttype['price_text']}) {area_name} x{amount}{how}")

    seats_json = parsing.build_quantity_seats(ttype, amount)
    kind = "UTK0201_001" if allocate else "UTK0202"
    return await _submit(
        tab, page_url, state, kind=kind,
        post_url="UTK0201_001.aspx" if allocate else "UTK0202_.aspx",
        make_body=lambda chk, info: build_quantity_body(
            fields, chk, seats_json, info, area_id=area_id, area_name=area_name,
            last_amount=remain, accept_split=accept_split if allocate else None),
        max_retry=max_retry)
