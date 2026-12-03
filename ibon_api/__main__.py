"""ibon API 模式 entry point — `python -m ibon_api --config <path>`。

流程（一般模式 Rush=0，實測 99.8% 的場次都是這種）：
  取 cookie → 查活動/場次 → 倒數（背景續命）
  → 開賣偵測：poll `GetGameInfoList` 等 `Href` 冒出來（已知 PERFORMANCE_ID 就跳過這步）
  → 票區頁 UTK0201_000 挑區 → 張數頁 UTK0201_001 / UTK0202 或 選位頁 UTK0205
  → 送單 → 購物車 → LINE 推播
沒搶到不會停，照三平台統一清票模型繼續等回流票（有票秒搶 / 售完 5s / 被擋 8s，無時間上限），
停止條件只有：搶到、重試也沒用的錯誤、使用者按 GUI STOP。

只做串接，搶票步驟在 catalog / parsing / reserve。
"""
import argparse
import asyncio
import json

import sys
import threading
import time

import nodriver as uc

import config
import proxy_pool
from timeWatcher import TimeWatcher
from LineBot import line_push

from ibon_api import CART_URL, TICKET, catalog, cache, parsing
from ibon_api import reserve as ibon_reserve
from ibon_api.parsing import NOSEAT_PAGE, SEAT_PAGE
from ibon_api.session import (build_session, check_login, describe, extract_ibonqware,
                              keep_alive_loop, page_headers, warmup)

# 清票節奏（對齊拓元 FSM / KKTIX / 遠大 / 寬宏，見「三平台統一清票模型」）。
#
# **ibon 特有的一條：兩個網域要用不同的節奏。**
#   `ticket.ibon.com.tw` 的 JSON API 很耐打（0.3s 一發、連續幾百發都 200），
#   `orders.ibon.com.tw` 有自家 WAF（`parsing.access_denied`）。2026-09-21 實測到的行為：
#     - 一開始（IP 乾淨）連打 25 發 / 1.5 req/s 全部 200
#     - 累積打到七十幾發之後，**拒絕率變成機率性的 ~40~50%**，而且 30 秒一發也一樣，
#       至少持續 10 分鐘不會回復 —— 是「IP 近期流量」在算帳，不是單純的瞬時速率
#     - 換 impersonate 指紋、重用 / 重建 session（`__cf_bm` 有沒有帶）都**沒有差別**
#   所以策略是：偵測一律打 API、orders 只在要買時才碰、403 立刻重試（下一發約一半機率
#   會過），而且**絕對不要拿 orders 當輪詢目標**。
DETECT_INTERVAL = 0.3      # ticket API 的開賣偵測間隔（這支很輕，500B）
AREA_POLL_INTERVAL = 1.0   # orders 票區頁的輪詢間隔（161KB + 有 WAF，不能像 API 那樣打）
CLEAR_COOLDOWN = 5.0       # 目標售完 / 被搶走 → 等回流
BLOCKED_COOLDOWN = 8.0     # 請求失敗 / HTTP 錯誤 → 退避
WAF_COOLDOWN = 1.5         # 撞到「連線安全檢查」→ 稍等再試（機率性的，下一發常常就過）
WAF_FAST_RETRY = 2         # T-0 分秒必爭，先原地快速重試幾次再走退避
WAF_FAST_WAIT = 0.4        # 快速重試的間隔
FULL_SPEED_WINDOW = 60.0   # 開跑後這段時間一律全速（沒開定時也可能是人工掐點）
MAX_UNKNOWN_ROUNDS = 5     # 連續幾次看不懂的回應就放棄（別對著同一句話鬼打牆）
MAX_WAF_ROUNDS = 40        # 連續撞 WAF 這麼多次就停（這時已經不是間歇，是真的被盯上）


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


class _Throttle:
    """輪詢 log 節流：前 3 筆照印，之後每 N 筆印一筆。"""

    def __init__(self, every: int = 20):
        self.n, self.every = 0, every

    def __call__(self, msg: str):
        self.n += 1
        if self.n <= 3 or self.n % self.every == 0:
            print(f"{msg}（第 {self.n} 次）")


# ------------------------------------------------------------------ 取 cookie

async def _resolve_cookie():
    """回 `(cookie值, browser, tab)`。string 模式的 browser/tab 是 None。"""
    if config.COOKIE_SOURCE == "userdata":
        from ibon_api import browser_session as ib_browser
        browser, tab, value = await ib_browser.open_and_login(
            config.CHROME_USER_DATA_DIR, proxy_url=config.CURRENT_PROXY)
        return value, browser, tab
    value = extract_ibonqware(config.COOKIE)
    if not value:
        print("[ERROR] COOKIE 欄位裡找不到 ibonqware。請在瀏覽器 DevTools → Application →"
              " Cookies → ibon.com.tw 複製 `ibonqware` 那一顆（整串 cookie 貼上來也行）")
    return value, None, None


# ------------------------------------------------------------------ 場次解析

def _pick_game(games: list[dict], date_keyword: str, exclude: str) -> dict | None:
    """依 DATE_KEYWORD 選場次。比對的是 `ShowSaleDate`（顯示的演出日期）+ 場次名稱。
    `exclude` 也套在場次上 —— 同一天常另開「【輪椅席】」之類的平行場次。"""
    def label(g):
        return f"{g.get('ShowSaleDate', '')} {g.get('GameInfoName', '')} {g.get('VenueRegion', '')}"

    pool = list(games)
    for ex in (e.strip() for e in (exclude or "").split(";") if e.strip()):
        pool = [g for g in pool if ex not in label(g)]
    if not pool:
        return None
    kw = (date_keyword or "").strip()
    if kw:
        hit = [g for g in pool if kw in label(g)]
        if hit:
            return hit[0]
    return pool[0]


def _describe_game(g: dict) -> str:
    return (f"{(g.get('ShowSaleDate') or '').strip()} | {g.get('GameInfoName', '')} "
            f"| {g.get('VenueRegion', '')} | 售票 {g.get('StartDT')}~{g.get('EndDT')} "
            f"| Rush={g.get('Rush')} PreQueue={g.get('PreQueue')} "
            f"| {'可買' if g.get('Href') else ('售完' if g.get('SoldOut') else '未開賣')}")


def _detect_open(session, activity_id: str, date_keyword: str, exclude: str,
                 deadline: float | None = None) -> dict | None:
    """開賣偵測：poll `GetGameInfoList` 等目標場次的 `Href` 冒出來。
    回 `parse_go_ticket_url` 的結果（含 performance_id / product_id / page），
    外加 `rush` 旗標。`deadline` 到了回 None。"""
    poller = catalog.GamePoller(session, activity_id, DETECT_INTERVAL)
    while deadline is None or time.monotonic() < deadline:
        games = poller.poll_once()
        if games:
            poller.report(games)
            g = _pick_game(games, date_keyword, exclude)
            if g and g.get("Href"):
                info = parsing.parse_go_ticket_url(g["Href"])
                info["rush"] = int(g.get("Rush") or 0)
                info["game"] = g
                return info
        time.sleep(DETECT_INTERVAL)
    return None


# ------------------------------------------------------------------ 一般模式送單

def _get_page(session, url: str, referer: str = "") -> tuple[str, str]:
    """GET orders 的一頁 → `(html, 狀態)`。

    狀態：`"ok"` / `"waf"`（撞到連線安全檢查）/ `"blocked"`（連不上或其他 HTTP 錯誤）。
    WAF 要跟一般錯誤分開 —— 它是間歇性的，退避時間不一樣。
    """
    for attempt in range(WAF_FAST_RETRY + 1):
        try:
            res = session.get(url, headers=page_headers(referer), timeout=20)
        except Exception as e:
            print(f"[NAV] {url.split('?')[0]} 失敗: {e!r}")
            return "", "blocked"
        body = res.content.decode("utf-8", "replace")
        if parsing.access_denied(body):
            # WAF 是機率性的，原地快速再試往往就過了 —— 比丟回主迴圈等一輪划算
            if attempt < WAF_FAST_RETRY:
                time.sleep(WAF_FAST_WAIT)
                continue
            return "", "waf"
        if res.status_code != 200:
            print(f"[NAV] {url.split('?')[0]} HTTP {res.status_code}")
            return "", "blocked"
        return body, "ok"
    return "", "waf"


def _after_fetch_fail(state: str, waf_rounds: int, log) -> int:
    """GET 失敗後的退避，回更新過的連續 WAF 次數。

    WAF 的 403 是間歇性的（實測 30s 一發也會偶發），所以只等 `WAF_COOLDOWN` 就再試，
    但連續撞太多次代表已經不是偶發 —— 由呼叫端用 `MAX_WAF_ROUNDS` 收掉。
    """
    if state == "waf":
        waf_rounds += 1
        log(f"[NAV] 撞到 ibon 的「連線安全檢查」，{WAF_COOLDOWN:.0f}s 後重試")
        time.sleep(WAF_COOLDOWN)
        return waf_rounds
    time.sleep(BLOCKED_COOLDOWN)
    return 0


def _grab_normal(session, target: dict, amount: int) -> dict:
    """一般模式（orders UTK02）的清票迴圈。回 `{cart, reason, last_url}`。"""
    perf, prod = target["performance_id"], target["product_id"]
    page = target.get("page") or "UTK0201_000"
    started = time.monotonic()
    wait_area = _Throttle()
    wait_waf = _Throttle(every=10)
    clearing = False
    unknown_rounds = 0
    waf_rounds = 0
    last_url = ""

    def idle() -> float:
        nonlocal clearing
        if time.monotonic() - started < FULL_SPEED_WINDOW:
            return AREA_POLL_INTERVAL
        if not clearing:
            print(f"[GRAB] 轉入清票模式：每 {CLEAR_COOLDOWN:.0f}s 看一次有沒有回流票，"
                  "要停請按 GUI 的 STOP")
            clearing = True
        return CLEAR_COOLDOWN

    while True:
        # --- 不劃位（UTK0202）：沒有票區頁，網址本身就是張數頁 ---
        if page == NOSEAT_PAGE:
            url = parsing.area_page_url(perf, prod, NOSEAT_PAGE)
            html, state = _get_page(session, url)
            if not html:
                waf_rounds = _after_fetch_fail(state, waf_rounds, wait_waf)
                if waf_rounds > MAX_WAF_ROUNDS:
                    return {"cart": "", "reason": ibon_reserve.REASON_WAF, "last_url": url}
                continue
            waf_rounds = 0
            last_url = url
            cart, reason = ibon_reserve.buy_quantity(
                session, url, html, amount, keyword=config.AREA_KEYWORD,
                exclude=config.EXCLUDE_AREA_KEYWORD,
                require_full=config.REQUIRE_FULL_AMOUNT)
        else:
            # --- 有劃位：票區頁 → 張數頁 / 選位頁 ---
            area_url = parsing.area_page_url(perf, prod)
            html, state = _get_page(session, area_url)
            if not html:
                waf_rounds = _after_fetch_fail(state, waf_rounds, wait_waf)
                if waf_rounds > MAX_WAF_ROUNDS:
                    return {"cart": "", "reason": ibon_reserve.REASON_WAF,
                            "last_url": area_url}
                continue
            waf_rounds = 0
            areas = parsing.parse_areas(html)
            if not areas:
                wait_area("[NAV] 票區頁還沒有票區資料（開賣前正常）")
                time.sleep(idle())
                continue
            area = parsing.select_area(
                areas, keyword=config.AREA_KEYWORD, exclude=config.EXCLUDE_AREA_KEYWORD,
                mode=config.AREA_AUTO_SELECT_MODE, amount=amount,
                strict=config.CLEAR_MODE == "嚴格", require_full=config.REQUIRE_FULL_AMOUNT)
            if not area:
                open_n = sum(1 for a in areas if not a["sold_out"])
                wait_area(f"[NAV] 尚無可買票區（{len(areas)} 區，{open_n} 區開放但不符條件）")
                time.sleep(idle())
                continue

            kind = parsing.next_page_kind(html, perf)
            next_url = parsing.next_page_url(perf, area, kind)
            avail = "熱賣中" if area["avail"] is None else f"剩 {area['avail']}"
            print(f"[NAV] 票區開放: {area['name']} ${area['price']} {avail} → {kind}")
            sub_html, state = _get_page(session, next_url, referer=area_url)
            if not sub_html:
                waf_rounds = _after_fetch_fail(state, waf_rounds, wait_waf)
                if waf_rounds > MAX_WAF_ROUNDS:
                    return {"cart": "", "reason": ibon_reserve.REASON_WAF,
                            "last_url": next_url}
                continue
            waf_rounds = 0
            last_url = next_url
            if kind == SEAT_PAGE:
                cart, reason = ibon_reserve.buy_seats(
                    session, next_url, sub_html, amount, keyword=config.AREA_KEYWORD,
                    exclude=config.EXCLUDE_AREA_KEYWORD,
                    require_full=config.REQUIRE_FULL_AMOUNT)
            else:
                cart, reason = ibon_reserve.buy_quantity(
                    session, next_url, sub_html, amount, keyword=config.AREA_KEYWORD,
                    exclude=config.EXCLUDE_AREA_KEYWORD,
                    require_full=config.REQUIRE_FULL_AMOUNT)

        if cart:
            return {"cart": cart, "reason": ibon_reserve.REASON_OK, "last_url": last_url}
        if reason in ibon_reserve.FATAL:
            return {"cart": "", "reason": reason, "last_url": last_url}
        if reason == ibon_reserve.REASON_UNKNOWN:
            unknown_rounds += 1
            if unknown_rounds >= MAX_UNKNOWN_ROUNDS:
                print(f"[GRAB] ❌ 連續 {unknown_rounds} 次看不懂的回應（內容看上面），停止清票")
                return {"cart": "", "reason": reason, "last_url": last_url}
        else:
            unknown_rounds = 0
        wait = {ibon_reserve.REASON_BLOCKED: BLOCKED_COOLDOWN,
                ibon_reserve.REASON_WAF: WAF_COOLDOWN}.get(reason, CLEAR_COOLDOWN)
        print(f"[GRAB] 這輪沒拿到（{reason}），{wait:.0f}s 後繼續清票")
        time.sleep(wait)


# ------------------------------------------------------------------ Rush 模式送單

def _grab_rush(session, target: dict, amount: int) -> dict:
    """Rush（Angular 搶票模式）清票迴圈。票況只有 `Sold_Out` 旗標，沒有剩餘張數。"""
    perf, prod = target["performance_id"], target["product_id"]
    activity_id = target.get("activity_id", "")
    verify = target.get("verify") or {}
    started = time.monotonic()
    wait_area = _Throttle()
    unknown_rounds = 0

    while True:
        try:
            areas = catalog.get_areas(session, perf)
        except Exception as e:
            print(f"[NAV] GetAreasInfo 失敗: {e}")
            time.sleep(BLOCKED_COOLDOWN)
            continue
        # 攤平成跟一般模式同一個形狀，才能共用 select_area 的關鍵字/排除/排序
        flat = [{"area_id": a.get("PerformancesPriceAreas_Id", ""),
                 "group_id": "", "name": a.get("PerformancesPriceAreas_Name", ""),
                 "price": a.get("Price") or 0,
                 "avail": None,                       # Rush 沒有剩餘張數，只有售完旗標
                 "sold_out": bool(a.get("Sold_Out")),
                 "sort": a.get("Area_Sort_No") or 0,
                 "types": a.get("PriceTypes_Info") or []} for a in areas]
        area = parsing.select_area(
            flat, keyword=config.AREA_KEYWORD, exclude=config.EXCLUDE_AREA_KEYWORD,
            mode=config.AREA_AUTO_SELECT_MODE, amount=amount,
            strict=config.CLEAR_MODE == "嚴格")
        if not area or not area["types"]:
            wait_area(f"[NAV] Rush：尚無可買票區（{len(flat)} 區）")
            time.sleep(DETECT_INTERVAL if time.monotonic() - started < FULL_SPEED_WINDOW
                       else CLEAR_COOLDOWN)
            continue

        pick = parsing.select_qty_row(
            [{"name": t.get("PerformancesPriceTypes_Name", ""), "memo": "",
              "price": str(t.get("PerformancesPriceTypes_Price", "")),
              "select": t.get("PerformancesPriceTypes_Id", ""), "max": 99}
             for t in area["types"]],
            keyword=config.AREA_KEYWORD, exclude=config.EXCLUDE_AREA_KEYWORD)
        if pick is None:
            return {"cart": "", "reason": ibon_reserve.REASON_NO_TYPE, "last_url": ""}

        print(f"[NAV] Rush 票區: {area['name']} ${area['price']} / {pick['name']} × {amount}")
        order = ibon_reserve.build_rush_order(perf, activity_id, area["area_id"],
                                              [(pick["select"], amount)], verify)
        cart, reason = ibon_reserve.buy_rush(session, order)
        if cart:
            return {"cart": cart, "reason": ibon_reserve.REASON_OK, "last_url": cart}
        if reason in ibon_reserve.FATAL:
            return {"cart": "", "reason": reason, "last_url": ""}
        if reason == ibon_reserve.REASON_UNKNOWN:
            unknown_rounds += 1
            if unknown_rounds >= MAX_UNKNOWN_ROUNDS:
                return {"cart": "", "reason": reason, "last_url": ""}
        else:
            unknown_rounds = 0
        print(f"[GRAB] Rush 這輪沒拿到（{reason}），{CLEAR_COOLDOWN:.0f}s 後重試")
        time.sleep(CLEAR_COOLDOWN)


# ------------------------------------------------------------------ 主流程

async def main_async():
    arg = parsing.parse_activity_arg(config.ACTIVITY_SLUG)
    if not any(arg.values()):
        print("[ERROR] ACTIVITY SLUG 認不出來。請填活動網址"
              "（https://ticket.ibon.com.tw/ActivityInfo/Details/39906）、活動 id（39906）、"
              "或整串 orders 的購票網址（…UTK0201_000.aspx?PERFORMANCE_ID=…&PRODUCT_ID=…）")
        return
    print(f"[INIT] 活動: {arg}")

    cookie, browser, tab = await _resolve_cookie()
    if not cookie:
        print("[ERROR] 沒有 ibonqware，無法送單")
        return
    session = build_session(cookie)
    if not check_login(session):
        print("[ERROR] 伺服器不認這顆 cookie（GetIV 回不出 User_id）—— 已過期或貼錯，"
              "請重新登入 ibon 後再複製一次")
        return
    print(f"[LOGIN] 伺服器已確認登入: {describe(cookie)}")

    # --- 查活動 / 場次。開賣前也能做，填錯代碼在倒數時就會發現 ---
    activity_id = arg["activity_id"]
    product_id = arg["product_id"]
    performance_id = arg["performance_id"]
    page = "UTK0201_000" if performance_id else ""
    rush = 0
    if activity_id:
        try:
            act = catalog.get_activity(session, activity_id)
            product_id = product_id or act.get("ActivityCode", "")
            print(f"[INIT] {act.get('ActivityName', '')}｜售票 "
                  f"{act.get('ActivityTicketSDate')} ~ {act.get('ActivityTicketEDate')}"
                  f"｜PRODUCT_ID={product_id}")
        except Exception as e:
            print(f"[INIT] 查活動失敗（不致命）: {e}")
        try:
            games = catalog.get_games(session, activity_id)
            for g in games:
                print(f"[INIT] 場次 {_describe_game(g)}")
            print(f"[INIT] 伺服器時間 {catalog.server_now(games)}")
            chosen = _pick_game(games, config.DATE_KEYWORD, config.EXCLUDE_AREA_KEYWORD)
            if chosen and chosen.get("Href"):
                info = parsing.parse_go_ticket_url(chosen["Href"])
                performance_id = performance_id or info["performance_id"]
                product_id = product_id or info["product_id"]
                page = page or info["page"]
                rush = int(chosen.get("Rush") or 0)
                print(f"[INIT] 已開賣，直接鎖定場次 {performance_id}（{page}）")
            elif chosen:
                rush = int(chosen.get("Rush") or 0)
                print("[INIT] 尚未開賣 —— ibon 開賣前不給 PERFORMANCE_ID，"
                      "T-0 會 poll GetGameInfoList 等它出現")
        except Exception as e:
            print(f"[INIT] 查場次失敗（不致命）: {e}")

    # --- 快取：上次跑同一個活動學到的場次代碼，可以省掉 T-0 那一發偵測 ---
    cache_file = cache.cache_path(config.BASE_DIR, int(config.ACC_ID or 0))
    if performance_id and activity_id:
        # 這次是「已開賣、啟動時就查到」的情形，也一併存起來 —— 下次（加場 / 重啟清票）
        # 就算又回到未開賣狀態，冷啟動也能直接打票區頁
        cache.save(cache_file, activity_id, config.DATE_KEYWORD,
                   performance_id, product_id, page or "UTK0201_000")
    if not performance_id and activity_id:
        hit = cache.load(cache_file, activity_id, config.DATE_KEYWORD)
        if hit["performance_id"]:
            performance_id, page = hit["performance_id"], hit["page"] or "UTK0201_000"
            product_id = product_id or hit["product_id"]
            print(f"[CACHE] 沿用上次的場次 {performance_id}（{page}），T-0 直接打票區頁")

    if not performance_id and not activity_id:
        print("[ERROR] 只填 PRODUCT_ID 的話，開賣前沒有任何 API 給得出 PERFORMANCE_ID。"
              "請改填活動 id / 活動網址，或直接貼開賣後的 orders 購票網址")
        return

    amount = int(config.TICKET_AMOUNT or 1)
    # 暖機兩個網域各一發（orders 那發只做一次 —— 它有 WAF 會算量，見 AREA_POLL_INTERVAL 註解）
    warm = [f"{TICKET}/api/Event/GetIV"]
    if performance_id:
        warm.append(parsing.area_page_url(performance_id, product_id, page or "UTK0201_000"))
    warmup(session, warm)
    # 倒數期間的續命打**API 不打 orders**：要維持的是「連線還活著 + 登入還在」，
    # 而 orders 每發 161KB 又會累積 WAF 的帳，兩邊都不划算
    watch_url = f"{TICKET}/api/Event/GetIV"

    # --- 倒數 ---
    fire_on_time = bool(getattr(config, "FIRE_ON_TIME", False))
    if config.ENABLE_TIME_WATCHER:
        lead = 0.0 if fire_on_time else 0.3
        watcher = TimeWatcher(config.TARGET_START_TIME, config.TIME_WATCH_URL,
                              lead_seconds=lead)
        print(f"[TIMER] 目標時間: {config.TARGET_START_TIME}（lead {lead}s）")
        stop = threading.Event()
        ka = threading.Thread(target=keep_alive_loop, args=(session, stop, watch_url),
                              daemon=True)
        ka.start()
        try:
            await watcher.wait_for_open_async()
        finally:
            stop.set()
    else:
        print("[TIMER] 定時啟動已關閉，直接開搶")

    grab_delay = float(getattr(config, "GRAB_DELAY_AFTER_OPEN", 0.0) or 0.0)
    if grab_delay > 0:
        print(f"[TIMER] 開賣後刻意延遲 {grab_delay:.1f}s 才送單（GRAB_DELAY_AFTER_OPEN）")
        await asyncio.sleep(grab_delay)

    opened_at = time.monotonic()

    # --- 開賣偵測（場次代碼還不知道時才需要）---
    if not performance_id:
        print("[POLL] 開賣偵測中：等 GetGameInfoList 的 Href 出現...")
        found = _detect_open(session, activity_id, config.DATE_KEYWORD,
                             config.EXCLUDE_AREA_KEYWORD)
        if not found:
            print("[FAIL] 偵測中止")
            return
        performance_id, product_id = found["performance_id"], found["product_id"]
        page, rush = found["page"], found.get("rush", 0)
        print(f"[POLL] 開賣！場次 {performance_id} / {product_id}（{page}）"
              f" 花了 {time.monotonic() - opened_at:.2f}s")
        if not page:
            print(f"[FAIL] 這個活動的購票連結不在 orders.ibon.com.tw（{found['url']}），"
                  "不是這支 bot 管得到的東西（高鐵 / 旅遊商品之類）")
            return
        cache.save(cache_file, activity_id, config.DATE_KEYWORD,
                   performance_id, product_id, page)

    target = {"performance_id": performance_id, "product_id": product_id,
              "page": page or "UTK0201_000", "activity_id": activity_id}

    # --- 搶 ---
    if rush:
        print("[GRAB] 這場是 Rush（Angular 搶票模式），走 AES 直送購物車那條路")
        try:
            verify_need = catalog.get_entrance_verify(session, performance_id, product_id)
        except Exception:
            verify_need = []
        if verify_need:
            print(f"[GRAB] ⚠️ 這場有入場驗證（{len(verify_need)} 項，"
                  f"{[v.get('EntranceVerifyID') for v in verify_need]}），"
                  "bot 沒有實作 /Vaildate 的填答，送單很可能被擋 —— 照樣試一次")
        result = _grab_rush(session, target, amount)
    else:
        result = _grab_normal(session, target, amount)

    cart = result["cart"]
    if cart:
        took = time.monotonic() - opened_at
        print(f"[SUCCESS] 🎉 已加入購物車（開搶 → 到手 {took:.1f}s）: {cart}")
        print("[SUCCESS] ⚠️ 購物車有保留時限，請盡快完成付款")
        if config.ENABLE_LINE_NOTIFY and config.LINE_USER_ID:
            line_push.notify_grabbed(config.LINE_USER_ID,
                                     slug=activity_id or product_id,
                                     amount=str(amount), fee=config.TICKET_FEE,
                                     platform="IBON")
        if tab is not None:
            from ibon_api import browser_session as ib_browser
            await ib_browser.goto_cart(tab, cart or CART_URL)
            if config.ENABLE_LINE_NOTIFY and config.LINE_USER_ID:
                await line_push.notify_checkout_from_tab(config.LINE_USER_ID, tab)
        else:
            print(f"[SUCCESS] 請在已登入的瀏覽器開啟 {CART_URL} 完成結帳")
    else:
        print(f"[FAIL] 停止清票（原因: {result['reason']}，細節看上面）")
        if result["last_url"]:
            print(f"[FAIL] 最後停在 {result['last_url']}，可以手動接手")
        if tab is not None and result["last_url"]:
            from ibon_api import browser_session as ib_browser
            await ib_browser.goto_cart(tab, result["last_url"])

    if browser is not None:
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
