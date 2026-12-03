# -*- coding: utf-8 -*-
"""拓元 detail 頁開賣時間補完（要一顆過了 eps 挑戰的 cookie，**不需要登入**）。

拓元 `/activity` 列表頁拿不到開賣時間（見 [tixcraft.py](scanner/tixcraft.py)），但
`/activity/detail/{slug}` 有 —— 只是被 eps 401 JS 挑戰擋。真瀏覽器跑完挑戰就會發
`eps_sid`，**跟有沒有登入無關**（2026-11-19 拿全新空白 profile 實測，4 個活動全過）。
拿到之後 curl_cffi 仿 chrome 指紋就能打**任意** detail 頁（跨活動通用）。

所以這支：
  1. 開一個**用完即刪的空白暫存 profile**，背景過挑戰抽 cookie，存進 `.eps_cookie.txt` 重用
     （不碰任何搶票帳號的 profile；存檔是為了少開新挑戰，見 `_COOKIE_FILE`）
  2. 用那顆 cookie curl detail 頁，解析主辦自由文字裡的售票時間
     （「正式開賣」= 公售、「Presale / 預購 / 優先購」= 會員購）
  3. cookie 過期（detail 全被擋）→ 自動重抓一次再試，不用人處理

**背景執行（2026-11-19 實測三種方式）**：
  - 純 `--headless=new`：**被 eps 認出來**，畫面是封鎖頁、eps_sid 不能用。
    破綻是 UA 帶 `HeadlessChrome`，而且封鎖頁夠大、`looks_eps()` 判不出來
  - headless + 把 UA 的 `HeadlessChrome` 改回 `Chrome`：**過**，全程看不到視窗 ← 預設
  - 視窗開在螢幕外 `--window-position=-32000,-32000`：也過，但工作列會出現 ← 備援
  ⇒ 抽完 cookie **一律拿 curl 實打一發驗證**，不信瀏覽器畫面；headless 不過才退備援。

**先天限制**：售票時間是主辦**自由打的文字**，格式規矩的抓得到（實測約 3/4），亂的 fallback 沒時間。
"""
import re
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from curl_cffi import requests as cf_requests

from scanner.cache import TTL_DETAIL, Cache
from tixcraftapi import BASE

# eps 挑戰頁特徵：很小（真頁面 70KB+）且帶這些字。用來判斷 cookie 有沒有過期。
_EPS_MARKERS = ("identity", "verify", "browsing activity", "challenge")

# 售票階段標籤 → 類型
_MEMBER = ("presale", "預購", "優先購", "會員", "搶先", "卡友", "信用卡", "早鳥")
_PUBLIC = ("正式開賣", "正式售票", "公開發售", "公開販售", "全面啟售")

# 「<含售票關鍵字的標籤>：<日期>(週) <時:分>」—— 主辦自由文字，只抓得住規矩格式的
_LABEL = (r"[^\s<>。，、|]{0,16}(?:正式開賣|正式售票|公開發售|公開販售|全面啟售|預購|"
          r"優先購|會員[^\s]{0,4}購|Presale|搶先[^\s]{0,4}購|售票|購票|開賣)[^：:0-9]{0,6}")
_DT = r"(20\d{2})/(\d{1,2})/(\d{1,2})\s*(?:\([^)]{0,3}\))?\s*(\d{1,2})[:：](\d{2})"
_SCHED_RE = re.compile(rf"({_LABEL})[：:]\s*{_DT}")

# cookie 記憶體快取（process 內共用；scan 有 _scan_lock 串行，不會競爭）
_cookie_lock = threading.Lock()
_cookie_cache = {"value": ""}


def _plain(html: str) -> str:
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))


def _classify(label: str) -> str:
    low = label.lower()
    if any(k in low for k in _MEMBER):
        return "會員購"
    return "公售"        # 正式開賣 / 泛「售票時間」都當公售


def parse_sale_schedule(html: str) -> list[tuple[str, datetime]]:
    """從 detail HTML 抽售票階段 [(類型, datetime), …]，依時間排序、去重。抓不到回 []。"""
    out: list[tuple[str, datetime]] = []
    seen = set()
    for m in _SCHED_RE.finditer(_plain(html)):
        label = m.group(1)
        y, mo, d, hh, mm = (int(x) for x in m.groups()[1:])
        try:
            dt = datetime(y, mo, d, hh, mm)
        except ValueError:
            continue
        stype = _classify(label)
        if (dt, stype) in seen:
            continue
        seen.add((dt, stype))
        out.append((stype, dt))
    out.sort(key=lambda x: x[1])
    return out


def looks_eps(html: str) -> bool:
    """這份回應是不是 eps 挑戰頁（= cookie 過期或沒帶）。"""
    return len(html) < 12000 and any(m in html.lower() for m in _EPS_MARKERS)


# (名稱, 額外 Chrome 參數, 要不要把 UA 的 HeadlessChrome 改掉)，依序嘗試
_MODES = (
    ("背景", ("--headless=new",), True),
    ("螢幕外視窗", ("--window-position=-32000,-32000",), False),
)


def _browser_cookie(sample_slug: str, extra: tuple, fix_ua: bool) -> str:
    """開一個空白暫存 profile 跑完 eps 挑戰，回 cookie 字串（沒驗證過）。"""
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    import browser_login

    prof = tempfile.mkdtemp(prefix="scanner_eps_")
    drv = None
    try:
        opts = Options()
        opts.add_argument(f"--user-data-dir={prof}")
        for a in ("--no-first-run", "--no-default-browser-check", "--window-size=1280,900", *extra):
            opts.add_argument(a)
        browser_login.apply_stealth_to_options(opts)
        browser_login.apply_platform_options(opts)
        # 排程用 pythonw 跑時沒有主控台，chromedriver 會自己彈一個黑窗 —— Windows 上叫它別開
        from selenium.webdriver.chrome.service import Service
        # selenium 4.38 只認 popen_kw 裡的 creation_flags（直接傳 creation_flags= 會被默默吃掉）
        service = Service(popen_kw={"creation_flags": 0x08000000 if sys.platform == "win32" else 0})  # CREATE_NO_WINDOW
        drv = webdriver.Chrome(options=opts, service=service)
        if fix_ua:
            ua = drv.execute_script("return navigator.userAgent").replace("HeadlessChrome", "Chrome")
            drv.execute_cdp_cmd("Network.setUserAgentOverride",
                                {"userAgent": ua, "acceptLanguage": "zh-TW,zh,en-US,en"})
        drv.get(f"{BASE}/activity/detail/{sample_slug}")
        for _ in range(10):                     # 等 eps JS 自解
            time.sleep(1.0)
            if not looks_eps(drv.page_source):
                break
        return "; ".join(f"{c['name']}={c['value']}" for c in drv.get_cookies())
    finally:
        if drv is not None:
            try:
                drv.quit()
            except Exception:
                pass
        shutil.rmtree(prof, ignore_errors=True)


def _grab_cookie(sample_slug: str) -> str:
    """依 _MODES 順序抽 cookie，**拿 curl 實打一發驗證過才收**。全失敗回 ""。
    Selenium 走 lazy import —— 不做拓元補時的話完全不載瀏覽器那套。"""
    probe = cf_requests.Session(impersonate="chrome124")
    for name, extra, fix_ua in _MODES:
        t0 = time.time()
        try:
            cookie = _browser_cookie(sample_slug, extra, fix_ua)
        except Exception as e:
            print(f"[拓元] {name}開瀏覽器失敗：{type(e).__name__}: {e}")
            continue
        if cookie and _fetch_detail(probe, sample_slug, cookie) is not None:
            print(f"[拓元] {name}過 eps 挑戰（{time.time() - t0:.1f}s）")
            return cookie
        print(f"[拓元] {name}拿到的 cookie 被 eps 擋，換下一種")
    return ""


# eps cookie 存檔重用：**同一個 IP 短時間開太多次全新挑戰會被 eps 暫時擋**
# （2026-11-19 實測半小時約 8 次後兩種方式都失敗，停 5 分鐘恢復）。排程每 30 分鐘跑一次
# 或重開網頁伺服器都是新 process，不存檔就每次重過一次挑戰。這顆 cookie 跟帳號無關
# （空白 profile 拿的），存檔沒有帳號外洩風險；仍排除在 git 和朋友版 zip 外（綁你的 IP，給別人也沒用）。
_COOKIE_FILE = Path(__file__).with_name(".eps_cookie.txt")


def _load_saved() -> str:
    try:
        return _COOKIE_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _get_cookie(sample_slug: str, force: bool = False) -> str:
    """記憶體 → 存檔 → 重新過挑戰，依序取。force=True（已知被擋）直接重過挑戰。
    存檔那顆過期沒關係：enrich() 全被擋時會 force 重抓一次。"""
    with _cookie_lock:
        if not force:
            if not _cookie_cache["value"]:
                _cookie_cache["value"] = _load_saved()
            if _cookie_cache["value"]:
                return _cookie_cache["value"]
        _cookie_cache["value"] = _grab_cookie(sample_slug)
        if _cookie_cache["value"]:
            _COOKIE_FILE.write_text(_cookie_cache["value"], encoding="utf-8")
        return _cookie_cache["value"]


def _fetch_detail(session, slug: str, cookie: str) -> str | None:
    """curl detail 頁。回 HTML；被 eps 擋（cookie 過期）回 None。"""
    r = session.get(f"{BASE}/activity/detail/{slug}",
                    headers={"Cookie": cookie, "Referer": f"{BASE}/"})
    if r.status_code != 200 or looks_eps(r.text):
        return None
    return r.text


# ── 打 detail 頁的節奏（2026-11-19 實測，都是從家用 IP）──
# - **不能並行**：4 條線並行打 62 頁，打完那顆 eps_sid 連同 IP 被擋好幾分鐘
# - 改成一秒一發後，**單輪打到第 20~24 頁一樣被擋**，而且當場重過挑戰換的新 cookie 也被擋
#   ⇒ eps 擋的是「這個 IP 短時間內打了多少 detail」，不是 cookie。冷卻約 5~8 分鐘恢復
# 所以每輪最多打 _PER_RUN 頁、剩下的靠快取接力（排程每 30 分鐘一輪，40 場約 1.5 小時補齊，
# 之後每輪只補新上架的幾場）。這個 IP 通常也是搶票用的，寧可慢。
_GAP = 1.0
_PER_RUN = 15      # 實測 20~24 頁開始擋，留餘裕
_BAIL = 3          # 連續幾發被擋就停

# 開賣時間自己一份快取，**不吃 refresh**：網頁「重新整理」/ --refresh 會整個停用主快取，
# 拓元這邊每輪又只能補 15 頁，不留著的話每次都只剩前 15 場有時間。開賣時間主辦排定了
# 幾乎不會變，6 小時內不重查很合理。
_SCHED = Cache(path=str(Path(__file__).with_name(".tixcraft_sched.json")))


def enrich(events: list) -> str:
    """把每個拓元 event 補上開賣時間（sale_start / sale_type / 其餘階段進 flags）。
    回狀態字串給前端：'ok' / 'expired'（被 eps 擋）/ 'no_cookie'（抽不到 cookie）/ 'skip'。"""
    if not events:
        return "skip"

    todo = []
    for ev in events:
        cached = _SCHED.get(f"tixcraft:sched:{ev.event_id}", TTL_DETAIL)
        if cached is None:
            todo.append(ev)
        else:
            _apply(ev, [(t, datetime.fromisoformat(x)) for t, x in cached])
    if not todo:
        return "ok"                               # 全命中就不用開瀏覽器、也不用打拓元

    cookie = _get_cookie(todo[0].event_id)
    if not cookie:
        return "no_cookie"
    session = cf_requests.Session(impersonate="chrome124")

    # 依序打，最多 _PER_RUN 頁。連續 _BAIL 發被擋：
    #   一頁都還沒成功 → 多半是存檔那顆 cookie 過期，重過挑戰換一顆再試（只換一次）
    #   已經成功過幾頁 → 是 IP 被盯上（換 cookie 也沒用，實測過），直接停
    ok, i, streak, regrabbed, blocked = 0, 0, 0, False, False
    while i < len(todo) and ok < _PER_RUN:
        html = _fetch_detail(session, todo[i].event_id, cookie)
        time.sleep(_GAP)
        if html is None:
            streak += 1
            i += 1
            if streak < _BAIL:
                continue
            if ok == 0 and not regrabbed:
                print("[拓元] cookie 被擋，重新過 eps 挑戰")
                regrabbed = True
                cookie = _get_cookie(todo[0].event_id, force=True)
                if not cookie:
                    break
                i, streak = 0, 0
                continue
            blocked = True
            break
        ok += 1
        streak = 0
        sched = parse_sale_schedule(html)
        _SCHED.set(f"tixcraft:sched:{todo[i].event_id}", [(t, dt.isoformat()) for t, dt in sched])
        _apply(todo[i], sched)
        i += 1
    _SCHED.save()

    left = len(todo) - ok
    why = "被 eps 擋（這個 IP 打太多了，等幾分鐘）" if blocked else f"每輪上限 {_PER_RUN} 頁"
    print(f"[拓元] detail 補了 {ok} 頁" + (f"，剩 {left} 頁下一輪再補（{why}）" if left else ""))

    if ok == 0:
        with _cookie_lock:
            _cookie_cache["value"] = ""
        return "expired" if cookie else "no_cookie"
    return "ok"


def _apply(ev, sched: list[tuple[str, datetime]]) -> None:
    """把售票階段套到 event：最早一階當 sale_start（那是最先能買的時刻），其餘進 flags。"""
    if not sched:
        return
    stype, dt = sched[0]
    ev.sale_start = dt
    ev.sale_type = stype
    for t, d in sched[1:]:
        tag = f"{t} {d:%m/%d %H:%M}"
        if tag not in ev.flags:
            ev.flags.append(tag)
