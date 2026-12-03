"""curl_cffi session + cookie 處理（ibon 版）。

ibon 的登入態只有一顆 `ibonqware`（domain `.ibon.com.tw`，`ticket` 跟 `orders` 共用），
內容是 querystring：`mem_id=…&mem_email=…&huiwanTK=…&ibonqwareverify=…`。
`extract_ibonqware()` 吃得下整串瀏覽器 cookie、只有 ibonqware 的值、或直接貼
`mem_id=…` 那段，統一還原成一顆 cookie。**其餘 cookie（含 cf_clearance）一律不需要**
—— 實測 curl_cffi 的 chrome 指紋不會被 Cloudflare 攔（見套件 docstring）。
"""
import re
import threading
import time
from urllib.parse import parse_qsl, unquote

from curl_cffi import requests as cf_requests

import config
import proxy_pool
from ibon_api import TICKET, ORDERS

COOKIE_NAME = "ibonqware"

# UA 要跟 impersonate 的版本對得起來 —— TLS 說一套、header 說另一套本身就是可疑訊號。
#
# **為什麼不是最新版**：2026-09-21 對 orders.ibon.com.tw 做 A/B 時，`chrome142` 連 5 發
# 全部吃 403（自家 WAF 的「連線安全檢查」頁），同一時間 `chrome136` / `chrome131` /
# `chrome124` / `safari184` / `firefox135` 全過。後來確認那是**累積量**造成的（打到
# 七十幾發之後每一組指紋都開始被擋，見 `parsing.access_denied`），不是單一指紋被列黑，
# 但既然沒有理由挑那個最早被擋的，就用 136。真的被擋時換一組指紋**沒有用**，
# 要等 WAF 冷卻。
_IMPERSONATE = "chrome136"
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)


def _ua() -> str:
    """userdata 模式登入時會把真實瀏覽器 UA 存進 config.BROWSER_USER_AGENT，優先用它。"""
    return getattr(config, "BROWSER_USER_AGENT", "") or _DEFAULT_UA


def _chrome_major(ua: str) -> str:
    m = re.search(r"Chrome/(\d+)", ua)
    return m.group(1) if m else "136"


def extract_ibonqware(raw: str) -> str:
    """從使用者貼的東西裡撈出 `ibonqware` 的**值**（不含 `ibonqware=` 前綴）。

    吃得下三種寫法：
      1. 整串瀏覽器 cookie：`_ga=…; ibonqware=mem_id=…&…; __cf_bm=…`
      2. 只有這一顆：`ibonqware=mem_id=…&…`
      3. 只貼值：`mem_id=…&mem_email=…&huiwanTK=…&ibonqwareverify=…`

    **不能用 `split("; ")` 之後再 `split("=")` 硬拆** —— 值本身就含 `=` 跟 `&`，
    切太細會把 `huiwanTK` 的 base64（結尾常有 `=`）砍掉，送出去就變成沒登入。
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    m = re.search(rf"(?:^|;\s*){COOKIE_NAME}=([^;]*)", raw)
    if m:
        return m.group(1).strip()
    if "mem_id=" in raw:                      # 直接貼值（可能整串被 url-encode 過）
        return unquote(raw) if "%3D" in raw or "%26" in raw else raw
    return ""


def cookie_fields(value: str) -> dict:
    """把 ibonqware 的值解成 dict（`mem_id` / `mem_email` / `huiwanTK` / …）。"""
    return dict(parse_qsl(unquote(value or ""), keep_blank_values=True))


def member_id(value: str) -> str:
    """會員編號（Rush 模式的 `User_id`，也是「有沒有登入」最快的判斷）。"""
    return cookie_fields(value).get("mem_id", "")


def describe(value: str) -> str:
    f = cookie_fields(value)
    mid, mail = f.get("mem_id", ""), f.get("mem_email", "")
    if not mid:
        return "(沒有 mem_id — 這串不是登入後的 ibonqware)"
    return f"mem_id={mid} {mail}"


def build_session(cookie_value: str) -> cf_requests.Session:
    """建 session 並把 ibonqware 掛到 `.ibon.com.tw`（兩個網域都吃得到）。"""
    session = cf_requests.Session(impersonate=_IMPERSONATE)
    if cookie_value:
        session.cookies.set(COOKIE_NAME, cookie_value, domain=".ibon.com.tw", path="/")
    proxies = proxy_pool.as_dict(config.CURRENT_PROXY)
    if proxies:
        session.proxies = proxies
        print(f"[SESSION] 走代理: {proxy_pool.redact(config.CURRENT_PROXY)}")
    print(f"[SESSION] impersonate={_IMPERSONATE} 登入={describe(cookie_value)}")
    return session


def _ch_ua(ua: str) -> dict:
    major = _chrome_major(ua)
    return {
        "Sec-Ch-Ua": f'"Chromium";v="{major}", "Google Chrome";v="{major}", '
                     f'"Not-A.Brand";v="99"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
    }


def page_headers(referer: str = "") -> dict:
    """orders.ibon.com.tw 的頁面導覽 header（GET aspx 用）。"""
    ua = _ua()
    return {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                  "image/webp,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Upgrade-Insecure-Requests": "1",
        "Referer": referer or f"{TICKET}/",
        **_ch_ua(ua),
        "Sec-Fetch-Site": "same-site" if not referer or TICKET in referer else "same-origin",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-User": "?1",
        "Sec-Fetch-Dest": "document",
    }


def post_headers(referer: str) -> dict:
    """ASP.NET postback / UTK0205 的 ajax（都是 x-www-form-urlencoded）。"""
    ua = _ua()
    return {
        "User-Agent": ua,
        "Accept": "*/*",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": ORDERS,
        "Referer": referer,
        **_ch_ua(ua),
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "X-Requested-With": "XMLHttpRequest",
    }


def api_headers() -> dict:
    """ticket.ibon.com.tw 的 JSON API（Angular 的 XHR）。"""
    ua = _ua()
    return {
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Origin": TICKET,
        "Referer": f"{TICKET}/",
        **_ch_ua(ua),
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }


def warmup(session: cf_requests.Session, urls: list[str] | None = None):
    """開賣前把兩個網域的 TLS/H2 連線都建好 —— 冷連線那發要多付一次握手。

    **每個網域只打一發**：orders 那邊有自家 WAF 會算量（見 `parsing.access_denied`），
    暖機不值得為了省一次握手去冒被擋的風險。
    """
    for url in urls or [f"{TICKET}/api/Event/GetIV"]:
        headers = page_headers() if url.startswith(ORDERS) else api_headers()
        try:
            t0 = time.perf_counter()
            res = session.get(url, headers=headers, timeout=8)
            print(f"[WARMUP] {url.split('?')[0]} HTTP {res.status_code} "
                  f"{round((time.perf_counter() - t0) * 1000)}ms")
        except Exception as e:
            print(f"[WARMUP] {url} 失敗（不致命）: {e}")


def check_login(session: cf_requests.Session) -> str:
    """打一發 GetIV 問伺服器「你認得我嗎」，回 mem_id（空字串 = 沒登入）。
    貼過期 cookie 時 HTTP 還是 200，只是 `User_id` 變空 —— 所以要看內容不是看狀態碼。"""
    try:
        res = session.get(f"{TICKET}/api/Event/GetIV", headers=api_headers(), timeout=10)
        item = (res.json() or {}).get("Item") or {}
        return str(item.get("User_id") or "")
    except Exception as e:
        print(f"[LOGIN] 檢查失敗: {e!r}")
        return ""


def keep_alive_loop(session: cf_requests.Session, stop_event: threading.Event,
                    url: str, interval: float = 30.0):
    """背景 thread：倒數期間定期打一發，維持 TLS 連線 + 順便檢查登入還在不在。
    T-0 前要 `stop_event.set()`，不然會跟主線搶同一條 session。"""
    warned = False
    headers = page_headers() if url.startswith(ORDERS) else api_headers()
    while not stop_event.wait(interval):
        try:
            res = session.get(url, headers=headers, timeout=8)
            alive = res.status_code == 200
            if alive and not warned and not check_login(session):
                print("[KEEPALIVE] ⚠️ 登入已失效（ibonqware 過期）！請重貼 cookie，"
                      "不然開賣時送不出單")
                warned = True
            elif not alive:
                print(f"[KEEPALIVE] ⚠️ HTTP {res.status_code}")
        except Exception:
            pass
