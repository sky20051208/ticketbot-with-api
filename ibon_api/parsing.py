"""ibon 的 HTML / JS 解析（純函式，零 HTTP）。「ibon 頁面長什麼樣」的知識全集中這檔。

涵蓋：
  - 設定值      : `parse_activity_arg`（ACTIVITY_SLUG 可以填 id / 網址 / PRODUCT_ID）
  - 場次        : `parse_go_ticket_url`（把 GetGameInfoList 的 Href 拆成 ids + orders 網址）
  - 票區頁      : `parse_areas`（inline jsonData）/ `select_area` / `next_page_url`
  - 張數頁      : `parse_qty_page`（UTK0201_001 電腦配位、UTK0202 不劃位，兩頁同構）
  - 選位頁      : `parse_seat_page`（UTK0205 的 hidden + `var data` 座位）/ `pick_seats`
  - 回應        : `cart_from_js` / `page_message`
"""
import html as _html
import json
import re
from urllib.parse import parse_qs, unquote, urlparse

from ibon_api import UTK02

# 票區頁把「這個票區點下去要去哪一頁」寫在 inline 的 Send()（那段沒被混淆，逐字抄在這）：
#   chooseType == "2" → 自行選位(BUY_TYPE_1 勾著) 走 UTK0205_，否則走 UTK0201_001
#   chooseType == "1" → 一律 UTK0205_
#   其他              → 不劃位走 UTK0202_，否則 UTK0201_001
# 而「有沒有座位圖」由 SHOW_PLACE_MAP 含不含 `<PERFORMANCE_ID>*` 決定（changePerformance()）。
SEAT_PAGE = "UTK0205_"        # 自行選位（要自己點位子）
AUTO_PAGE = "UTK0201_001"     # 電腦配位（只填張數，快）
NOSEAT_PAGE = "UTK0202_"      # 不劃位（音樂節 / 展覽，直接填張數）


def _clean(x: str) -> str:
    """去 tag、解 HTML entity、壓空白。"""
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", x or ""))).strip()


def _keyword_groups(keyword: str) -> list[list[str]]:
    """跟拓元 / 寬宏同一套語法：`;` 分隔 = 優先順序（OR），`+` 分隔 = 同時要含（AND）。"""
    groups = []
    for kw in (keyword or "").split(";"):
        subs = [s.strip().casefold() for s in kw.split("+") if s.strip()]
        if subs:
            groups.append(subs)
    return groups


def _excludes(exclude: str) -> list[str]:
    return [e.strip().casefold() for e in (exclude or "").split(";") if e.strip()]


# ---------------------------------------------------------------- 設定值 / 網址

def parse_activity_arg(slug: str) -> dict:
    """ACTIVITY_SLUG 允許四種寫法，統一拆成 `{activity_id, product_id, performance_id}`：

      1. `39906`                                             → activity_id
      2. `https://ticket.ibon.com.tw/ActivityInfo/Details/39906`
      3. `https://orders.ibon.com.tw/…/UTK0201_000.aspx?PERFORMANCE_ID=..&PRODUCT_ID=..`
         （最快的一種：連場次都指定好了，開賣偵測可以直接打票區頁）
      4. `B0C7E5XX`（PRODUCT_ID / 活動頁的 ActivityCode）—— 沒有 activity_id 就沒辦法
         用 GetGameInfoList 偵測，只能靠使用者另外給場次

    認不出來的一律回空 dict，交呼叫端擋下來並印清楚的錯誤。
    """
    s = (slug or "").strip()
    out = {"activity_id": "", "product_id": "", "performance_id": ""}
    if not s:
        return out
    if s.isdigit():
        out["activity_id"] = s
        return out
    if re.fullmatch(r"[A-Za-z0-9]{6,12}", s):
        out["product_id"] = s.upper()
        return out
    if "://" in s or s.startswith("/"):
        q = parse_qs(urlparse(s).query)
        out["performance_id"] = (q.get("PERFORMANCE_ID") or [""])[0].upper()
        out["product_id"] = (q.get("PRODUCT_ID") or [""])[0].upper()
        m = re.search(r"/ActivityInfo/Details/(\d+)", s)
        if m:
            out["activity_id"] = m.group(1)
        return out
    return out


def parse_go_ticket_url(href: str) -> dict:
    """GetGameInfoList 的 `Href` → `{url, page, performance_id, product_id}`。

    `Href` 長這樣（注意 GoUrl 是整串 url-encode 過的）：
      `/ActivityInfo/GoTicketURL?GoUrl=https%3A%2F%2Forders.ibon.com.tw%2F…%3FPERFORMANCE_ID%3D…&strItem=…`
    也可能直接是外部網址（高鐵 / 旅遊商品走 tour.ibon.com.tw），那種 `page` 回空字串，
    呼叫端要擋掉 —— 不是 UTK02 就不是這支 bot 管得到的東西。
    """
    href = href or ""
    if "GoUrl=" in href:
        url = unquote(href.split("GoUrl=", 1)[1].split("&strItem")[0])
    else:
        url = href
    q = parse_qs(urlparse(url).query)
    m = re.search(r"/(UTK\d{4}[_0-9]*)\.aspx", url)
    return {
        "url": url,
        "page": m.group(1) if m and "orders.ibon.com.tw" in url else "",
        "performance_id": (q.get("PERFORMANCE_ID") or [""])[0].upper(),
        "product_id": (q.get("PRODUCT_ID") or [""])[0].upper(),
    }


def area_page_url(performance_id: str, product_id: str, page: str = "UTK0201_000") -> str:
    return f"{UTK02}/{page}.aspx?PERFORMANCE_ID={performance_id}&PRODUCT_ID={product_id}"


def next_page_url(performance_id: str, area: dict, page: str) -> str:
    """票區頁按下某一區 → 下一頁（UTK0205_ / UTK0201_001）。欄位順序照 Send() 原樣。"""
    return (f"{UTK02}/{page}.aspx?PERFORMANCE_ID={performance_id}"
            f"&GROUP_ID={area['group_id']}"
            f"&PERFORMANCE_PRICE_AREA_ID={area['area_id']}")


# ---------------------------------------------------------------- 票區頁 UTK0201_000

def parse_areas(html: str) -> list[dict]:
    """UTK0201_000 的票區清單。資料不是 server render 的表格，是 inline 的
    `const jsonData = '[…]'`（頁面自己拿去給 `UTK0201_000_init1` 畫表）。

    每筆原始欄位：`PERFORMANCE_PRICE_AREA_ID / GROUP_ID / NAME / PRICE / PRICE_STR /
    COLOR / SORT / AMOUNT / BACKGROUND_COLOR / SEAT_STR`。

    `AMOUNT` 是**字串**，三種值：
      - 純數字（例 `"15"`）= 精確剩餘張數（少於某門檻時才顯示數字）
      - `"熱賣中"`         = 還很多，伺服器不想講精確數字 → 這裡記成 avail=None
      - `"已售完"`         = 沒了
    `BACKGROUND_COLOR == "disabled"` 才是「不能點」的權威判斷（別只看 AMOUNT 的字）。

    回 `[{area_id, group_id, name, price, avail, sold_out, sort}]`，照 SORT 排。
    """
    m = re.search(r"const\s+jsonData\s*=\s*'(\[.*?\])'\s*;", html or "", re.S)
    if not m:
        return []
    try:
        raw = json.loads(m.group(1))
    except Exception:
        return []
    out = []
    for a in raw:
        amount = str(a.get("AMOUNT") or "").strip()
        avail = int(amount) if amount.isdigit() else None
        disabled = (a.get("BACKGROUND_COLOR") or "").strip() == "disabled"
        out.append({
            "area_id": a.get("PERFORMANCE_PRICE_AREA_ID", ""),
            "group_id": str(a.get("GROUP_ID", "")).lstrip("a"),
            "name": _clean(a.get("NAME", "")),
            "price": a.get("PRICE") or 0,
            "avail": avail,                      # None = 熱賣中（很多）或看不到數字
            "sold_out": disabled or avail == 0,
            "sort": a.get("SORT") or 0,
        })
    out.sort(key=lambda x: x["sort"])
    return out


def next_page_kind(html: str, performance_id: str) -> str:
    """這一場點票區之後會進哪一頁 —— 逐字照 inline `Send()` 的分支判斷。
    回 SEAT_PAGE / AUTO_PAGE / NOSEAT_PAGE。"""
    choose = re.search(r'id="ctl00_ContentPlaceHolder1_chooseType"[^>]*value="([^"]*)"', html or "")
    choose = choose.group(1) if choose else ""
    show_map = re.search(
        r'id="ctl00_ContentPlaceHolder1_SHOW_PLACE_MAP"[^>]*value="([^"]*)"', html or "")
    seated = f"{performance_id}*" in (show_map.group(1) if show_map else "")
    self_pick = bool(re.search(
        r'id="ctl00_ContentPlaceHolder1_BUY_TYPE_1"[^>]*\bchecked=', html or ""))
    if not seated:
        return NOSEAT_PAGE
    if choose == "1":
        return SEAT_PAGE
    if choose == "2":
        return SEAT_PAGE if self_pick else AUTO_PAGE
    return AUTO_PAGE


def score_area(area: dict, rank: int, amount: int,
               rank_decay: float = 0.85, supply_half: float = 4.0) -> float:
    """寬鬆模式的排序分數，沿用遠大那套（想要程度 × 搶到機率）：

        分數 = rank_decay^名次 × count/(count + supply_half)

    `avail=None`（熱賣中）代表庫存很多，機率分直接給 1.0 —— 不能當成 0，
    不然「熱賣中」的區會輸給「剩 3 張」的區，剛好相反。
    """
    count = area["avail"] if area["avail"] is not None else 999
    if amount > 1:
        count = max(0, count - amount + 1)      # 要 N 張，剩 N-1 張等於買不到
    return (rank_decay ** rank) * (count / (count + supply_half))


def select_area(areas: list[dict], keyword: str = "", exclude: str = "",
                mode: str = "關鍵字優先", amount: int = 1,
                strict: bool = False, require_full: bool = False) -> dict | None:
    """挑票區。回 None = 這輪沒有可買的（呼叫端去睡一下再來）。

    - 先砍掉 `sold_out` 跟 `exclude` 命中的
    - `require_full=True` 時把「看得到數字且小於 amount」的也砍掉（不買少一點）。
      **`avail=None`（熱賣中）不能砍** —— 那是「多到不顯示」不是「不知道有沒有」
    - `keyword` 命中的排前面（`;` 分優先序、`+` 要同時含），沒命中的排後面
    - `strict=True`（嚴格清票）= 沒命中關鍵字的直接丟掉，不當備胎；
      沒填關鍵字卻要嚴格等於全部排除，所以自動退回寬鬆
    - `mode`：關鍵字優先（= 命中優先，同階用分數）/ 由上而下 / 由下而上 / 隨機
    """
    pool = [a for a in areas if not a["sold_out"]]
    for ex in _excludes(exclude):
        pool = [a for a in pool if ex not in a["name"].casefold()]
    if require_full:
        pool = [a for a in pool if a["avail"] is None or a["avail"] >= amount]
    if not pool:
        return None

    groups = _keyword_groups(keyword)
    if strict and not groups:
        strict = False   # 沒關鍵字的「嚴格」＝全部排除，只會空轉

    def rank_of(a: dict) -> int:
        name = a["name"].casefold()
        for i, subs in enumerate(groups):
            if all(s in name for s in subs):
                return i
        return len(groups)      # 沒命中的全部同一階，排在命中的後面

    if strict:
        pool = [a for a in pool if rank_of(a) < len(groups)]
        if not pool:
            return None

    if mode == "由上而下":
        return sorted(pool, key=lambda a: (rank_of(a), a["sort"]))[0]
    if mode == "由下而上":
        return sorted(pool, key=lambda a: (rank_of(a), -a["sort"]))[0]
    if mode == "隨機":
        import random
        best = min(rank_of(a) for a in pool)
        return random.choice([a for a in pool if rank_of(a) == best])
    return max(pool, key=lambda a: score_area(a, rank_of(a), amount))


# ---------------------------------------------------------------- ASP.NET 表單

_INPUT_RE = re.compile(r"<input\b[^>]*>", re.I)


def parse_form_fields(html: str) -> dict:
    """抓整頁 `<input>` 的 name→value（hidden / text / 已 checked 的 checkbox）。
    ASP.NET postback 要把 `__VIEWSTATE` / `__EVENTVALIDATION` 原封不動送回去，
    少一個就被打回「回傳的資料無效」。**沒 checked 的 checkbox 不能送**（瀏覽器也不送）。"""
    fields = {}
    for tag in _INPUT_RE.findall(html or ""):
        name = re.search(r'\bname="([^"]*)"', tag)
        if not name:
            continue
        typ_m = re.search(r'\btype="([^"]*)"', tag)
        typ = (typ_m.group(1) if typ_m else "text").lower()
        if typ in ("submit", "button", "image", "search"):
            continue
        if typ in ("checkbox", "radio") and not re.search(r"\bchecked\b", tag):
            continue
        val = re.search(r'\bvalue="([^"]*)"', tag)
        fields[name.group(1)] = _html.unescape(val.group(1)) if val else ""
    return fields


def parse_submit_target(html: str) -> str:
    """「下一步」那顆按鈕的 `__EVENTTARGET`。UTK0201_001 是
    `ctl00$ContentPlaceHolder1$A2`、UTK0202 是 `…$AddShopingCart2` —— 名字不一樣，
    所以用「btn-block 的那顆 __doPostBack」去抓，不要硬寫。"""
    for m in re.finditer(r'<a\b[^>]*btn-block[^>]*href="javascript:__doPostBack\(&#39;'
                         r'([^&]+)&#39;', html or ""):
        return _html.unescape(m.group(1))
    m = re.search(r"__doPostBack\(&#39;(ctl00\$ContentPlaceHolder1\$[^&]+)&#39;", html or "")
    return _html.unescape(m.group(1)) if m else ""


def parse_qty_page(html: str) -> dict:
    """張數頁（UTK0201_001 電腦配位 / UTK0202 不劃位，兩頁同一個結構）。

    回 `{fields, submit, avail, rows:[{name, memo, price, select, max}], has_not_consecutive}`
      - `avail`  = hidden `H_AMOUNT`，這頁才看得到**精確剩餘張數**（票區頁只給「熱賣中」）
      - `rows`   = DataGrid 每一列票種，`select` 是它的 `AMOUNT_DDL` 欄位名、
                   `max` 是下拉最大值（= 這列實際買得到的上限）
      - `has_not_consecutive` = 有沒有「接受不連位座位」勾選框（電腦配位才有）
    """
    fields = parse_form_fields(html)
    avail = fields.get("ctl00$ContentPlaceHolder1$H_AMOUNT", "")
    rows = []
    for m in re.finditer(r"<tr>(?:(?!</tr>).)*?AMOUNT_DDL(?:(?!</tr>).)*?</tr>", html or "", re.S):
        block = m.group(0)
        sel = re.search(r'<select[^>]*name="([^"]*AMOUNT_DDL)"', block)
        if not sel:
            continue
        tds = re.findall(r'<td[^>]*data-title="([^"]*)"[^>]*>(.*?)</td>', block, re.S)
        cells = {k: _clean(v) for k, v in tds}
        opts = [int(o) for o in re.findall(r'<option value="(\d+)"', block)]
        price = re.search(r'PRICE_STR[^>]*>([^<]*)<', block)
        rows.append({
            "name": cells.get("內容", ""),
            "memo": cells.get("說明", ""),
            "price": (price.group(1).strip().replace(",", "") if price else ""),
            "select": sel.group(1),
            "max": max(opts) if opts else 0,
        })
    return {
        "fields": fields,
        "submit": parse_submit_target(html),
        "avail": int(avail) if str(avail).isdigit() else None,
        "rows": rows,
        "has_not_consecutive": "ContentPlaceHolder1$notConsecutive" in (html or ""),
    }


def select_qty_row(rows: list[dict], keyword: str = "", exclude: str = "",
                   amount: int = 1, require_full: bool = False) -> dict | None:
    """在張數頁的票種列裡挑一列（全票 / 身障票 / 各日期票…）。

    關鍵字比對的是**票種名**（`AREA_KEYWORD` 在票區已經用過一次，這裡再用一次無害：
    不劃位的 UTK0202 沒有票區頁，關鍵字只有在這裡才有地方套）。
    """
    pool = [r for r in rows if r["max"] > 0]
    for ex in _excludes(exclude):
        pool = [r for r in pool if ex not in f"{r['name']} {r['memo']}".casefold()]
    if require_full:
        pool = [r for r in pool if r["max"] >= amount]
    if not pool:
        return None
    for subs in _keyword_groups(keyword):
        hit = [r for r in pool
               if all(s in f"{r['name']} {r['memo']} {r['price']}".casefold() for s in subs)]
        if hit:
            return hit[0]
    return pool[0]


# ---------------------------------------------------------------- 選位頁 UTK0205

def parse_seat_page(html: str) -> dict:
    """UTK0205 自行選位頁 → `{fields, price_types, rows}`。

    座位在 inline 的 `var data = [{row:'…', seats:[[idname, 狀態, 完整名稱, 顯示字], …]}, …]`
    （沒被混淆，跟寬宏的 `seatStr` 同一個角色但格式不同）。
    狀態：**0=沒有位子(走道) / 1=空位 / 2=已售出 / 3=已被選擇 / 4=已加入訂單**，
    只有 1 買得到（Vue 樣板也是 `v-if="item[1] == 1"` 才給點）。

    `idname`（item[0]）就是送單 `seats=` 要帶的字串，例：`A6區-14排-37號`。
    """
    fields = parse_form_fields(html)
    types = []
    sel = re.search(r'<select[^>]*id="ctl00_ContentPlaceHolder1_PRICE_TYPE"[^>]*>(.*?)</select>',
                    html or "", re.S)
    if sel:
        for val, label in re.findall(r'<option value="([^"]*)"[^>]*>(.*?)</option>',
                                     sel.group(1), re.S):
            if val and val != "-1":      # -1 = 官方的「請選擇票別」佔位選項
                types.append({"id": val, "label": _clean(label)})

    rows = []
    m = re.search(r"var\s+data\s*=\s*(\[.*?\]);", html or "", re.S)
    if m:
        for blk in re.split(r"\{\s*row:", m.group(1))[1:]:
            label = re.match(r"\s*'([^']*)'", blk)
            seats = [(i, s, t, lbl) for i, s, t, lbl in re.findall(
                r"\['([^']*)',(\d+),'([^']*)','([^']*)'\]", blk)]
            rows.append({"row": label.group(1) if label else "",
                         "seats": [{"id": i, "status": int(s), "title": t, "label": lbl}
                                   for i, s, t, lbl in seats]})
    return {"fields": fields, "price_types": types, "rows": rows}


def pick_seats(rows: list[dict], amount: int, allow_split: bool = True) -> list[str]:
    """挑 `amount` 個空位，優先**同一排連續**的。回 idname 清單（不足回已挑到的）。

    相鄰只能看陣列位置：`data` 每一列就是座位圖的一橫排，走道是 status=0 的空格子。
    座位號不能拿來判斷相鄰（台灣場館是中間 1/2 號往兩側單雙各自遞增）。
    """
    for row in rows:
        seats = row["seats"]
        run = []
        for s in seats:
            if s["status"] == 1:
                run.append(s["id"])
                if len(run) == amount:
                    return run
            else:
                run = []
    if not allow_split:
        return []
    flat = [s["id"] for row in rows for s in row["seats"] if s["status"] == 1]
    return flat[:amount]


def seats_param(seat_ids: list[str]) -> str:
    """送單的 `seats=` 值。官方是 `seatData.push(',' + id)` 再 `join("")`，
    所以**每個座位前面都有一個逗號、開頭那個也在**（不是用逗號串接）。"""
    return "".join("," + s for s in seat_ids)


# ---------------------------------------------------------------- 回應判讀

def cart_from_js(text: str) -> str:
    """UTK0205 的 ajax 回的是一段 JS（官方 `jQuery.globalEval` 執行它）。
    成功會含 `location.href='…UTK0206_.aspx'` / `top.location=…`，抓出來就是購物車網址。"""
    m = re.search(r"location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]", text or "")
    if not m:
        return ""
    url = _html.unescape(m.group(1))
    return url if url.startswith("http") else f"{UTK02}/{url.lstrip('/')}"


def page_message(text: str) -> str:
    """從回應裡撈伺服器想講的話（`alert('…')` 或頁面上的紅字 `<font id="action">`）。
    撈不到回空字串 —— 呼叫端就當成「沒見過的回應」處理。"""
    for pat in (r"alert\(\s*['\"](.*?)['\"]\s*\)",
                r'<font[^>]*id="action"[^>]*>(.*?)</font>',
                r'id="ctl00_ContentPlaceHolder1_SHOW_MSG"[^>]*>(.*?)<'):
        m = re.search(pat, text or "", re.S)
        if m and _clean(m.group(1)):
            return _clean(m.group(1))[:200]
    return ""


def access_denied(html: str) -> bool:
    """orders.ibon.com.tw 自家 WAF 的封鎖頁（HTTP 403 + 6.3KB 的「連線安全檢查」）。

    2026-09-21 實測撞出來的：短時間內對 `orders` 打太多發就會吃這頁，頁面自己寫
    「請勿在短時間內大量點擊或重新整理」「請確認關閉 VPN 或 Proxy」。
    **`ticket.ibon.com.tw` 的 JSON API 不受影響**（同一時間照樣 200），
    所以開賣偵測要打 API、不要打 orders 的票區頁。
    """
    t = html or ""
    return "連線安全檢查" in t or "Access Temporarily Restricted" in t


def needs_recaptcha(html: str) -> bool:
    """這一場有沒有開 reCAPTCHA v3（欄位一直都在，差別是有沒有載 google 的腳本）。
    開了就送不出去 —— bot 沒有 sitekey 也沒有瀏覽器環境可以跑 `grecaptcha.execute`。"""
    return "grecaptcha" in (html or "") or "recaptcha/api.js" in (html or "")
