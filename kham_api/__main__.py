"""寬宏 Kham API 模式 entry point — `python -m kham_api --config <path>` 啟動。

流程（非實名制、自行選位）：
  登入 → OCR 暖機 → 分頁停到活動頁 → 倒數（背景續命）
       → 頁內 fetch：選日期 → 輪詢票區直到有空位 → 選位頁挑空位 + 解碼 + 送單 → 分頁跳購物車。
沒搶到不會停，照三平台統一清票模型繼續等回流票（見 `_grab` 上面的常數）。
只做串接，搶票步驟在 kham_api 其他檔（parsing / browser_session / reserve / captcha）。
"""
import os
import sys
import time
import json
import asyncio
import argparse

import nodriver as uc

import config
import proxy_pool
from timeWatcher import TimeWatcher
from LineBot import line_push

from kham_api import parsing, captcha
import customer_form
from kham_api import credentials
from kham_api.browser_session import open_and_login, goto, page_fetch, relogin, enable_post_log
from kham_api import reserve as kham_reserve


def load_config_override():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=str, default=None)
    args, _ = parser.parse_known_args()
    if args.config:
        with open(args.config, "r", encoding="utf-8") as f:
            for key, val in json.load(f).items():
                if hasattr(config, key):
                    setattr(config, key, val)
        print(f"[CONFIG] 已載入: {args.config}")
    else:
        print("[CONFIG] 使用預設 config.py")


def _install_log_timestamp():
    import builtins
    _orig = builtins.print
    SKIP = ("[TIMER]",)

    def _stamped(*args, **kwargs):
        if args and isinstance(args[0], str):
            head = args[0].lstrip()
            if head.startswith("[") and not any(head.startswith(p) for p in SKIP):
                now = time.time()
                ts = time.strftime("%H:%M:%S", time.localtime(now)) + f".{int((now % 1) * 1000):03d}"
                args = (f"[{ts}] {args[0]}", *args[1:])
        _orig(*args, **kwargs)

    builtins.print = _stamped


async def _fetch_page(tab, url: str, log: bool = False) -> tuple[str, str]:
    """頁內 GET → (HTML, 轉址後的網址)。失敗回 ("", 網址)。"""
    res = await page_fetch(tab, url, log=log)
    if res.get("status") == 429:
        print("[BLOCKED] 寬宏回 429 請求頻率過高（頁面會顯示「請求頻率過高」），照退避時間再試")
    if not res.get("ok") or res.get("status") != 200:
        return "", res.get("url", "")
    return res.get("text") or "", res.get("url") or ""


RELOGIN_COOLDOWN = 60.0    # 兩次自動重登至少隔多久
RELOGIN_MAX_FAILS = 1      # 掉線重登只試一輪（一輪最多 2 次驗證碼），失敗就請人手動，避免鎖客人的帳號


async def _relogin(tab, state: dict) -> bool:
    """登入掉了就用存好的帳密重登，成功後導回活動頁。有冷卻、連續失敗會放棄。
    沒存帳密 / 放棄時回 False，由呼叫端提示使用者手動登入。"""
    if state.get("relogin_fails", 0) >= RELOGIN_MAX_FAILS:
        return False
    if time.monotonic() - state.get("relogin_at", -RELOGIN_COOLDOWN) < RELOGIN_COOLDOWN:
        return False
    state["relogin_at"] = time.monotonic()
    print("[LOGIN] 登入掉了，用存好的帳密自動重登...")
    if await relogin(tab, state.get("login")):
        state["relogin_fails"] = 0
        state["login_warned"] = False
        await goto(tab, state["date_url"])
        print("[LOGIN] 自動重登完成，繼續")
        return True
    state["relogin_fails"] = state.get("relogin_fails", 0) + 1
    if state["relogin_fails"] >= RELOGIN_MAX_FAILS:
        print(f"[LOGIN] 自動重登連續失敗 {RELOGIN_MAX_FAILS} 次，不再嘗試（避免帳號被鎖），請手動登入")
    return False


async def _keepalive(tab, url: str, interval: float = 30.0, login=None):
    """倒數期間背景跑：定期打活動頁，保住 ASP.NET session 跟 Chrome 到 Google 邊緣的連線，
    順便檢查登入有沒有掉（掉了要到 T-0 送單才會發現，那時已經來不及）。T-0 被 cancel。"""
    state = {"date_url": url, "login": login}
    warned = False
    try:
        while True:
            await asyncio.sleep(interval)
            html, _ = await _fetch_page(tab, url)
            if not html:
                print("[KEEPALIVE] ⚠️ 活動頁打不到")
            elif parsing.logged_in(html) is False:
                if await _relogin(tab, state):
                    warned = False
                elif not warned:
                    print("[KEEPALIVE] ⚠️ 登入已失效！請在瀏覽器視窗重新登入，不然開賣時送不了單")
                    warned = True
    except asyncio.CancelledError:
        pass


class _Throttle:
    """輪詢 log 節流：前 3 筆照印，之後每 N 筆印一筆。"""

    def __init__(self, every: int = 20):
        self.n, self.every = 0, every

    def __call__(self, msg: str):
        self.n += 1
        if self.n <= 3 or self.n % self.every == 0:
            print(f"{msg}（第 {self.n} 次）")


# 清票節奏（對齊拓元 FSM / KKTIX / 遠大，見三平台統一清票模型）：
#   有票 → 立刻送單，永不冷卻
#   剛開跑（含剛過 T-0）→ 全速輪詢抓開賣瞬間
#   開賣後目標售完 / 被搶走 → 5s 等回流
#   請求失敗 / 被擋（429 / 403）→ 30s 退避（寬宏會依 IP 頻率擋，越打越久）
#   無總時間上限，跑到搶到 / 致命錯誤 / 使用者 GUI STOP
POLL_INTERVAL = 1.0
CLEAR_COOLDOWN = 5.0
BLOCKED_COOLDOWN = 30.0
LIST_REFRESH = 60.0        # 場次清單多久重抓一次
FULL_SPEED_WINDOW = 60.0   # 開跑後這段時間一律全速（沒有 T-0 也可能是人工掐點開跑）


async def _grab(tab, date_url: str, amount: int, perfs: list[dict] | None = None,
                login: tuple[str, str] | None = None) -> dict:
    """全程頁內 fetch：列場次 → 依序輪詢 → 送單，沒搶到就無限清票等回流。
    回 {cart, seat_url, perf}；cart 為 None 代表停下來了（致命錯誤），seat_url 有值就開給人接手。

    perfs：倒數前就抓到的場次清單。場次網址開賣前後不會變，先給就等於 T-0 少打一發選日期頁
    （實測 ~200ms）。開賣前還沒出現「立即訂購」的話給空的，這裡會自己輪詢等它出現。"""
    started = time.monotonic()
    listed = time.monotonic()
    wait_perf, wait_area = _Throttle(), _Throttle()
    state = {"accept_split": False, "date_url": date_url, "login": login}   # 電腦配位：先只要連號，沒拿到下一輪才接受不連位，兩者交替
    clearing_announced = login_warned = False

    def _idle_wait() -> float:
        """沒票時要等多久：剛開跑全速搶開賣瞬間，之後轉 5s 清票（一直全速只是狂打對方）。"""
        nonlocal clearing_announced
        if time.monotonic() - started < FULL_SPEED_WINDOW:
            return POLL_INTERVAL
        if not clearing_announced:
            print(f"[GRAB] 轉入清票模式：每 {CLEAR_COOLDOWN:.0f}s 看一次有沒有回流票，"
                  "要停請按 GUI 的 STOP")
            clearing_announced = True
        return CLEAR_COOLDOWN

    while True:
        if not perfs or time.monotonic() - listed > LIST_REFRESH:
            html, _ = await _fetch_page(tab, date_url)
            listed = time.monotonic()
            perfs = parsing.parse_performance_links(html) or perfs
        ranked = parsing.rank_performances(
            perfs or [], date_keyword=config.DATE_KEYWORD, keyword=config.AREA_KEYWORD,
            exclude=config.EXCLUDE_AREA_KEYWORD, mode=config.AREA_AUTO_SELECT_MODE,
            strict=config.CLEAR_MODE == "嚴格")
        if not ranked:
            perfs = None
            wait_perf("[NAV] 還沒有可訂購的場次")
            await asyncio.sleep(_idle_wait())
            continue

        reason, delay = None, None
        for perf in ranked:
            status, result = await _try_perf(tab, perf, amount, state, only=len(ranked) == 1)
            if status == "done":
                return result
            if status == "retry":       # 剛自動重登完，馬上從頭再來
                delay = 1.0
                break
            if status == "error":       # 頁面讀不到 / 被導走：多半被擋了，整輪先退避
                delay = BLOCKED_COOLDOWN
                break
            if status == "failed":      # 送了單沒成功，下一輪重新排序
                reason = result
                break

        if delay:
            await asyncio.sleep(delay)
        elif reason:
            # 沒拿到就回頭重來（剛開跑全速，之後 5s），不因為看不懂回應而停
            delay = _idle_wait()
            print(f"[GRAB] 這輪沒拿到（{reason}），{delay:g}s 後繼續清票")
            await asyncio.sleep(delay)
        else:
            wait_area(f"[NAV] 尚無可選票區（看了 {len(ranked)} 個場次，多為售完/未開）")
            await asyncio.sleep(_idle_wait())


async def _try_perf(tab, perf: dict, amount: int, state: dict, *, only: bool) -> tuple[str, object]:
    """看一個場次，有票就送單。回 (狀態, 內容)：
    empty 沒票 / retry 剛自動重登完 / error 頁面讀不到 / failed 送單沒成功(原因) / done 停下來(_grab 的回傳值)。"""
    strict = config.CLEAR_MODE == "嚴格"
    pick = dict(keyword=config.AREA_KEYWORD, exclude=config.EXCLUDE_AREA_KEYWORD, amount=amount,
                strict=strict, mode=config.AREA_AUTO_SELECT_MODE,
                context=parsing.label_tag(perf["label"]))
    quantity = perf["kind"] == "quantity"      # 不劃位：沒有票區頁，直接在張數頁送單
    html, final = await _fetch_page(tab, perf["url"])
    if not html or (quantity and "UTK0202" not in final):
        print(f"[NAV] 頁面讀取失敗 {final}，{BLOCKED_COOLDOWN:.0f}s 後重試")
        return "error", None
    if parsing.logged_in(html) is False:
        if await _relogin(tab, state):
            return "retry", None
    if parsing.logged_in(html) is False and not state.get("login_warned"):
        # 沒存帳密 / 自動重登失敗：掛著清票好幾小時 session 中途掉了要馬上講。
        # 分頁就停在寬宏上，使用者直接在視窗重登，我們的 fetch 立刻就跟著有效
        print("[GRAB] ⚠️ 登入已失效！請在瀏覽器視窗重新登入（清票繼續跑，但有票也送不出去）")
        state["login_warned"] = True

    if quantity:
        url = perf["url"]
        page_state = parsing.parse_quantity_page(html)
        area = parsing.select_area(page_state["areas"], **pick)
        if not area:
            return "empty", None
        if area["area_id"] != page_state["selected"]:   # 票種跟著票區走，要帶 ID 重抓
            url = f"{url}&PERFORMANCE_PRICE_AREA_ID={area['area_id']}"
            html, _ = await _fetch_page(tab, url, log=True)
            page_state = parsing.parse_quantity_page(html)
            if page_state["selected"] != area["area_id"]:
                print("[NAV] 換票區失敗，重試")
                return "error", None
        seat_html, allocate = html, False
    else:
        area = parsing.select_area(parsing.parse_areas(html), **pick)
        if not area:
            return "empty", None
        # 直接組下一頁網址、頁內 fetch：不用等座位圖 .map 載完去點，也不會讓頁面自己抓驗證碼。
        # 有「電腦配位」分頁的走配位（只填張數），其餘自行選位
        allocate = 'id="BUY_TYPE_2"' in html
        url = parsing.seat_page_url(perf["performance_id"], area)
        page = "UTK0205"
        if allocate:
            url, page = url.replace("UTK0205_.aspx", "UTK0201_001.aspx"), "UTK0201_001"
        print(f"[NAV] 票區開放: {pick['context']} {area['area_id']} {area['name']} 空位{area['avail']}")
        seat_html, final = await _fetch_page(tab, url, log=True)
        if page not in final:
            print(f"[NAV] 選位頁被導去 {final or '(請求失敗)'}")
            return "error", None

    if parsing.logged_in(seat_html) is False:
        if await _relogin(tab, state):
            return "retry", None
        print("[NAV] ❌ 送單頁顯示未登入，送不了單。請在瀏覽器視窗重新登入")
        return "done", {"cart": None, "seat_url": url, "perf": perf}

    common = dict(amount=amount, keyword=config.AREA_KEYWORD, exclude=config.EXCLUDE_AREA_KEYWORD,
                  require_full=config.REQUIRE_FULL_AMOUNT)
    if quantity or allocate:
        cart, reason = await kham_reserve.add_quantity(
            tab, url, parsing.parse_quantity_page(seat_html), allocate=allocate, area=area,
            accept_split=state["accept_split"], **common)
        if allocate:
            state["accept_split"] = not state["accept_split"] and amount > 1
    else:
        cart, reason = await kham_reserve.add_to_cart(tab, url, seat_html, **common)
    # 沒有符合的票種：只有這一場可看時重試無用，多場的話換下一場
    if cart or (reason == kham_reserve.REASON_NO_TYPE and only):
        return "done", {"cart": cart, "seat_url": url, "perf": perf}
    if reason == kham_reserve.REASON_NO_TYPE:
        return "empty", None
    return "failed", reason


async def main_async():
    product_id = parsing.product_id_from(config.ACTIVITY_SLUG)
    if not product_id:
        print("[ERROR] ACTIVITY SLUG 要填寬宏的 PRODUCT_ID（活動代碼，例 P1D3G65D），"
              "或整串活動頁網址 …/UTK0201_.aspx?PRODUCT_ID=xxx。"
              "套票頁（UTK0201_040.aspx?AGID=…）沒有 PRODUCT_ID，不支援")
        return
    if config.COOKIE_SOURCE != "userdata":
        print("[WARN] 寬宏只支援 chrome profile 登入，COOKIE 欄位不會用到；"
              "沒選 profile 會開臨時瀏覽器，請在視窗裡登入")
    udd = config.CHROME_USER_DATA_DIR

    # 要登入哪位客人：看選的 profile 屬於誰（建立 Profile 時記下的），不是卡片的 LINE 通知對象
    owner = customer_form.read_owner(udd) if udd else ""
    login = await asyncio.to_thread(credentials.from_customer, owner, product_id) if owner else None
    if not udd:
        print("[LOGIN] 沒選 profile → 手動登入")
    elif not owner:
        print("[LOGIN] 這個 profile 沒記錄屬於哪位客人（要從「建立 Profile」的客人卡片建）→ 手動登入")
    else:
        print(f"[LOGIN] profile 客人的寬宏帳密: {'有，自動登入' if login else '沒有（客人表單沒填寬宏帳密）→ 手動登入'}")
    browser, tab, ok = await open_and_login(udd, proxy_url=config.CURRENT_PROXY, login=login)
    if not ok:
        print("[ERROR] 登入未完成或超時")
        return

    captcha.warmup()  # 開賣前把 OCR 模型載入
    if os.environ.get("KHAM_NETLOG"):
        await enable_post_log(tab)

    # 分頁先停到活動的選日期頁：之後全走頁內 fetch，分頁必須在 kham.com.tw 同源上。
    # 順便把場次列出來，PRODUCT_ID / DATE_KEYWORD 填錯可以在倒數時就發現
    date_url = f"UTK0201_00.aspx?PRODUCT_ID={product_id}"
    await goto(tab, date_url)
    html, _ = await _fetch_page(tab, date_url)
    perfs = parsing.parse_performance_links(html)
    if perfs:
        for p in perfs:
            print(f"[NAV] 場次 {p['performance_id']}（{p['kind']}）{p['label']}")
        ranked = parsing.rank_performances(
            perfs, date_keyword=config.DATE_KEYWORD, keyword=config.AREA_KEYWORD,
            exclude=config.EXCLUDE_AREA_KEYWORD, mode=config.AREA_AUTO_SELECT_MODE,
            strict=config.CLEAR_MODE == "嚴格")
        print(f"[NAV] 搶票範圍: {len(ranked)} 個場次（{config.CLEAR_MODE} / {config.AREA_AUTO_SELECT_MODE}"
              f" / 關鍵字 {config.AREA_KEYWORD or '無'}）")
    else:
        print("[NAV] 活動頁目前沒有可訂購的場次（開賣前正常；已開賣就檢查 PRODUCT_ID）")

    if config.ENABLE_TIME_WATCHER:
        watcher = TimeWatcher(config.TARGET_START_TIME, config.TIME_WATCH_URL, lead_seconds=0.3)
        print(f"[TIMER] 目標時間: {config.TARGET_START_TIME}")
        keepalive = asyncio.create_task(_keepalive(tab, date_url, login=login))
        try:
            await watcher.wait_for_open_async()
        finally:
            keepalive.cancel()
            try:
                await keepalive
            except asyncio.CancelledError:
                pass
    else:
        print("[TIMER] 定時啟動已關閉，直接開搶")

    amount = int(config.TICKET_AMOUNT or 1)
    result = await _grab(tab, date_url, amount, perfs=perfs, login=login)
    cart, seat_url, perf = result["cart"], result["seat_url"], result["perf"]
    if cart:
        print(f"[SUCCESS] 🎉 已加入購物車！導航去結帳: {cart}")
        if config.ENABLE_LINE_NOTIFY and config.LINE_USER_ID:
            line_push.notify_grabbed(config.LINE_USER_ID,
                                     slug=perf["label"] if perf else product_id,
                                     amount=str(amount), fee=config.TICKET_FEE, platform="KHAM")
        try:
            await goto(tab, cart, settle=1.5)
            if config.ENABLE_LINE_NOTIFY and config.LINE_USER_ID:
                await line_push.notify_checkout_from_tab(config.LINE_USER_ID, tab)
        except Exception as e:
            print(f"[WARN] 導航購物車失敗: {e!r}")
    else:
        # 清票沒有時間上限，所以走到這裡一定是「重試也沒用」才停的（未登入 / 不支援的場次 /
        # 伺服器回了沒見過的訊息），不是單純搶輸
        print("[FAIL] 停止清票（重試也沒用的狀況，原因看上一行）")
        if seat_url:
            # 分頁一直停在活動頁，把它開到最後那一頁讓人直接手動接手
            await goto(tab, seat_url)
            print(f"[FAIL] 已把瀏覽器開到 {seat_url}，可以手動接手")

    print("[DONE] 瀏覽器保持開啟 — 完成後關閉本程式（GUI: STOP）")
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


def main():
    sys.stdout.reconfigure(line_buffering=True)
    _install_log_timestamp()
    load_config_override()
    if config.ENABLE_PROXY_POOL:
        proxy_pool.acquire()
    uc.loop().run_until_complete(main_async())


if __name__ == "__main__":
    main()
