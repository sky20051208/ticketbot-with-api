"""拓元 API 模式 entry point — `python -m tixcraftapi --config <path>` 啟動。

本檔只負責：
  - argparse + load_config_override (GUI 用 --config 蓋值)
  - log monkey-patch (所有 [XXX] print 加 ms 時間戳)
  - main() 主流程：cookie → 暖機 → 定時 → FSM run → 搶到後接管

實際搶票邏輯走 FSM (tixcraftapi.runner)；URL classify + state transition 在 state.py。
搶票各步驟模組：session / parsing / game / verify / area / captcha / submit / order / finalize，
共用例外在 errors.py（Blocked403）、音效在 alerts.py（只有 runner 呼叫）。
"""
import sys
import time
import json
import asyncio
import argparse
import threading
from datetime import datetime, timedelta

import config
import proxy_pool
import browser_login
from captchaAI.predict import warmup_ocr
from LineBot import line_push
from timeWatcher import TimeWatcher, taipei_now

from tixcraftapi import BASE, cache, perf
from tixcraftapi.session import (build_session, build_headers, warmup_session,
                                 keep_alive_loop, WarmPool)
from tixcraftapi.captcha import CaptchaPrefetch
from tixcraftapi.game import poll_until_open
from tixcraftapi.parsing import parse_game_keys, parse_game_area_url
from tixcraftapi.state import State
from tixcraftapi.runner import Context, run
from tixcraftapi.finalize import open_chrome_with_session


def load_config_override():
    """如果有 --config 參數，從 JSON 覆蓋 config 模組的值"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=str, default=None,
                        help="JSON config 檔路徑（GUI War-Room 用）")
    args = parser.parse_args()

    if args.config:
        with open(args.config, "r", encoding="utf-8") as f:
            overrides = json.load(f)
        for key, val in overrides.items():
            if hasattr(config, key):
                setattr(config, key, val)
        print(f"[CONFIG] 已載入: {args.config}")
    else:
        print("[CONFIG] 使用預設 config.py")


def wait_until_start(target_time_str: str, lead_seconds: float = 0.7, on_tick=None):
    """精準計時器（網路對時）— TimeWatcher 內部處理 NTP / 拓元 server time。
    on_tick 每輪倒數在**主執行緒**呼叫一次（用來 ping 主執行緒自己的連線）。
    lead_seconds：提早幾秒觸發（一般模式 0.7 給 poll 抓開賣邊緣的餘裕；準點直送給 0）。"""
    watcher = TimeWatcher(target_time_str, config.TIME_WATCH_URL, lead_seconds=lead_seconds)
    asyncio.run(watcher.wait_for_open_async(on_tick=on_tick))


def prefetch_area_urls(session, slug: str, date_keyword: str = "") -> list[str]:
    """開賣前先打一次 game 頁，用 `data-key` 組出各場次的 area URL。

    拓元在**開賣前**就會把場次列印出來（有 data-key、還沒有 data-href），所以倒數階段
    就能算出 `/ticket/area/{slug}/{key}`，T-0 直接拿去 poll —— 一旦命中，那份 HTML 就是
    AREA 步驟要的東西，整個 AREA GET 省掉。抓不到就回空 list，polling 退回只看 game 頁。

    **已開賣時直接用頁面給的 `data-href`**，不要再用 data-key 猜：猜出來的清單會含
    已截止的購票專區（打過去一律 301，白白吃掉 eps 配額）。

    這一發同時兼任 `warmup_session` 的「第 2 發」（純 RTT 基準）—— 啟動序列對同一個
    game URL 打太多發會撞限流，能合併的就合併。
    """
    url = f"{BASE}/activity/game/{slug}"
    try:
        t0 = time.monotonic()
        res = session.get(url, headers=build_headers(
            referer=f"{BASE}/activity/detail/{slug}"), timeout=10)
        rtt_ms = (time.monotonic() - t0) * 1000
        if res.status_code != 200:
            print(f"[PREOPEN] game 頁 HTTP {res.status_code}，跳過 area URL 預測")
            return []
        print(f"[PREOPEN] game 頁 {rtt_ms:.0f}ms（純 RTT 基準，兼 warmup 第2發）")
        opened = parse_game_area_url(res.text, date_keyword)
        if opened:
            print(f"[PREOPEN] 已開賣，直接用頁面給的 area URL: {opened}")
            return [opened]
        keys = parse_game_keys(res.text, date_keyword)
    except Exception as e:
        print(f"[PREOPEN] 抓 data-key 失敗（不致命）: {type(e).__name__}: {e}")
        return []
    if not keys:
        print("[PREOPEN] 頁面沒有可買場次的 data-key，T-0 只 poll game 頁")
        return []
    hints = [f"{BASE}/ticket/area/{slug}/{k}" for k in keys[:2]]   # 最多 2 個，控制請求量
    print(f"[PREOPEN] 預測 area URL: {hints}")
    return hints


def make_main_thread_keepalive(session, slug: str, interval: float = 15.0,
                               stop_before: float = 20.0):
    """回傳給 TimeWatcher 每輪呼叫的 callback：在**主執行緒**上定期 ping。

    為什麼非要主執行緒自己打：curl_cffi 的連線池是 thread-local，背景 keep-alive
    thread 暖的是它自己那條，暖不到主執行緒 —— 而 T-0 第一發 POLL 正是主執行緒打的。
    不補這一刀，開賣瞬間第一發永遠在付重新握手的錢（實測走 proxy 貴 0.5~3 秒）。

    最後 stop_before 秒停手，不讓網路 IO 影響倒數精度。"""
    target = f"{BASE}/activity/game/{slug}" if slug else f"{BASE}/"
    headers = build_headers()
    state = {"last": 0.0}

    def _tick(remaining: float):
        if remaining <= stop_before:
            return
        now = time.monotonic()
        if now - state["last"] < interval:
            return
        state["last"] = now
        t0 = time.monotonic()
        try:
            session.get(target, headers=headers, timeout=5)
            print(f"[KEEPALIVE] 主執行緒連線續命 RTT {(time.monotonic() - t0) * 1000:.0f}ms")
        except Exception as e:
            print(f"[KEEPALIVE] 主執行緒 ping 失敗: {type(e).__name__}: {e}")

    return _tick


def wait_until_t_minus(target_time_str: str, t_minus_seconds: float = 300.0):
    """粗略等到 T-(t_minus_seconds)秒（誤差幾秒內可接受）。
    主用途：proxy 啟用時延遲到搶票前 5 分鐘才連線，避開 sticky session 過期。
    後續 wait_until_start 會做精準對時。

    時間一律用 `taipei_now()` 而不是 `datetime.now()` —— VPS 的時區是 Etc/UTC，
    後者會讓整段等待偏移 8 小時（見 timeWatcher.taipei_now 說明）。"""
    today = taipei_now().date()
    t = datetime.strptime(target_time_str, "%H:%M:%S").time()
    target = datetime.combine(today, t)
    if target < taipei_now():
        target += timedelta(days=1)

    print(f"[STAGE] 階段一：等到 T-{int(t_minus_seconds)}s 才連 proxy（避開 sticky session 過期）")
    last_print = 0
    while True:
        remaining = (target - datetime.now()).total_seconds()
        if remaining <= t_minus_seconds:
            print(f"[STAGE] T-{remaining:.1f}s 抵達，準備啟動 proxy")
            return
        now_int = int(datetime.now().timestamp())
        if now_int - last_print >= 60:
            extra = remaining - t_minus_seconds
            mins = int(extra // 60)
            secs = int(extra % 60)
            print(f"[STAGE] 距離 proxy 啟動還有 {mins}分 {secs}秒", flush=True)
            last_print = now_int
        time.sleep(min(remaining - t_minus_seconds, 30))


def _install_log_timestamp():
    """所有 [XXX] 開頭的 print 自動加 ms 級時間戳。
    例外：[TIMER] 由 GUI 端偵測前綴覆蓋同一行，不能改。
    monkey-patch builtins.print 後所有 import 的模組 (tixcraftapi/*) 都會跟著生效。"""
    import builtins
    _orig = builtins.print
    SKIP_PREFIXES = ("[TIMER]",)

    def _stamped(*args, **kwargs):
        if args and isinstance(args[0], str):
            head = args[0].lstrip()
            if head.startswith("[") and not any(head.startswith(p) for p in SKIP_PREFIXES):
                now = time.time()
                ts = time.strftime("%H:%M:%S", time.localtime(now)) + f".{int((now % 1) * 1000):03d}"
                args = (f"[{ts}] {args[0]}", *args[1:])
        _orig(*args, **kwargs)

    builtins.print = _stamped


def main():
    sys.stdout.reconfigure(line_buffering=True)
    _install_log_timestamp()
    load_config_override()
    perf.install()      # 只有 TIX_PERF=1 才會掛，正式搶票不受影響

    # --- userdata / tixuisid 模式：proxy 必須先 acquire 才能讓 Chrome login 走 proxy IP ---
    # （否則登入 cookie 綁到你家 IP，多帳號一比對就破功）
    proxy_acquired_early = False
    if config.ENABLE_PROXY_POOL and config.COOKIE_SOURCE in ("userdata", "tixuisid"):
        proxy_pool.acquire()
        proxy_acquired_early = True

    # --- tixuisid 模式：客人只給 TIXUISID 值，bot 自己開一次性 profile 換成完整 cookie ---
    # 換完直接變成 string 模式繼續跑，下面的流程不用再特判
    if config.COOKIE_SOURCE == "tixuisid":
        if not config.COOKIE:
            print("[ERROR] COOKIE_SOURCE=tixuisid 但沒填 TIXUISID 值")
            return
        config.COOKIE = browser_login.resolve_tixuisid_cookie(
            config.COOKIE, proxy_url=config.CURRENT_PROXY, bind_ip=config.LOCAL_BIND_IP)
        if not config.COOKIE:
            print("[ERROR] TIXUISID 換取登入 cookie 失敗，請重新用教學影片的步驟複製最新的值")
            return

    # --- cookie 來源：userdata 模式用 Chrome profile 自己抓；string/tixuisid 模式用 config.COOKIE ---
    login_driver = None
    if config.COOKIE_SOURCE == "userdata":
        if not config.CHROME_USER_DATA_DIR:
            print("[ERROR] COOKIE_SOURCE=userdata 但沒設 CHROME_USER_DATA_DIR")
            return
        login_driver = browser_login.launch_browser(
            config.CHROME_USER_DATA_DIR,
            window_w=config.WINDOW_W, window_h=config.WINDOW_H,
            window_x=config.WINDOW_X, window_y=config.WINDOW_Y,
            proxy_url=config.CURRENT_PROXY,  # "" 時 Chrome 直連，不影響本機網路
            bind_ip=config.LOCAL_BIND_IP,    # 要跟 build_session 綁同一顆，否則 eps_sid 作廢
        )
        if not browser_login.wait_for_login(login_driver, start_url=config.LIVENATION_START_URL):
            print("[ERROR] 登入未完成或超時")
            login_driver.quit()
            return
        config.COOKIE = browser_login.extract_cookies(login_driver)

    if not config.COOKIE:
        print("[ERROR] 沒有 COOKIE（檢查 config.py 或 user-data-dir 登入狀態）")
        if login_driver is not None:
            login_driver.quit()
        return

    # OCR 暖機不需要 session，可以最早做
    warmup_ocr()

    # --- string 模式才需要延遲 acquire（原邏輯：等 T-5 才連 proxy 避開 sticky session 過期）---
    # userdata 模式因為要給 Chrome 登入用，proxy 已提早 acquire，這段跳過
    if config.ENABLE_PROXY_POOL and not proxy_acquired_early:
        if config.ENABLE_TIME_WATCHER:
            wait_until_t_minus(config.TARGET_START_TIME, 300)
        proxy_pool.acquire()

    session = build_session(config.COOKIE, local_ip=config.LOCAL_BIND_IP)
    # 只打一發建連線；純 RTT 基準交給下面 prefetch_area_urls 那發兼任
    # （同一個 game URL 在啟動瞬間打太多發會撞 eps 限流，見該函式說明）
    warmup_session(session, slug=config.ACTIVITY_SLUG, shots=1)

    # 並行請求專用的常駐熱連線（captcha prefetch / submit 並行抓圖都走它）。
    # 現在就建起來，倒數期間跟主執行緒一起被 ping，T-0 時每條連線都是熱的。
    pool = WarmPool(session, slug=config.ACTIVITY_SLUG, size=2)
    pool.warm()

    # 開賣前先撈場次 id（data-key，開賣前就看得到）→ 預先組出 area URL，
    # T-0 就能直接 poll 選區頁；命中的話那份 HTML 直接拿來選區，省掉 AREA 一整發 GET。
    area_hints = prefetch_area_urls(session, config.ACTIVITY_SLUG, config.DATE_KEYWORD)

    # 上次跑學到的東西（場次 URL、各票區的表單結構）；活動對不上會自動回空的。
    # **先載入** —— 「準點直送」要靠它判斷 T-0 能不能直接 blind-POST（有快取票區表單就能）。
    cache_file = cache.cache_path(config.BASE_DIR, config.ACC_ID)
    cached = cache.load(cache_file, config.ACTIVITY_SLUG, config.DATE_KEYWORD,
                        config.AREA_KEYWORD)

    # 準點直送（FIRE_ON_TIME）：拓元送單那發 POST 要 _csrf（cookie 自算）＋票區代碼＋驗證碼。
    # 只有**快取裡有這個票區的表單結構**時，代碼才在手上、可以完全跳過偵測 blind-POST。
    # 冷啟動沒代碼 → 物理上盲送不了，仍要先 AREA→TICKET（那發 AREA GET 本身兼偵測）。
    can_blind_fire = bool(cached["ticket_url"]
                          and cached["forms"].get(cached["ticket_url"]))
    fire_on_time = config.FIRE_ON_TIME and can_blind_fire

    # 定時等待（可由 config 關閉，關閉後直接開搶）
    poll_result = None
    if config.ENABLE_TIME_WATCHER:
        ka_stop = threading.Event()
        ka_thread = threading.Thread(
            target=keep_alive_loop,
            args=(session, ka_stop, config.ACTIVITY_SLUG, 15.0, pool),
            daemon=True,
        )
        ka_thread.start()
        print("[KEEPALIVE] 背景 ping 已啟動（含 pool 連線續命）")
        # 準點直送：lead=0 準點觸發（不再提早 0.7s 空發、少吃 eps 限流）。
        # 一般模式維持 0.7s 提前量，讓 poll 有餘裕抓開賣邊緣。
        lead = 0.0 if config.FIRE_ON_TIME else 0.7
        try:
            wait_until_start(
                config.TARGET_START_TIME, lead_seconds=lead,
                on_tick=make_main_thread_keepalive(session, config.ACTIVITY_SLUG),
            )
        finally:
            ka_stop.set()

        if fire_on_time:
            # T-0 直接送單：跳過偵測那一輪，poll_result 留 None → 下面直接從 TICKET blind-POST 起跑
            print("[TIMER] 準點直送：有快取票區表單 → 跳過開賣偵測，T-0 直接送單")
        else:
            if config.FIRE_ON_TIME:
                # 想準點直送但沒快取（冷啟動、沒票區代碼）→ 退回偵測，但 AREA GET 已準點發出
                print("[TIMER] 準點直送已開，但無快取票區表單（冷啟動）→ 準點發 AREA GET 兼偵測")
            # T-0 後高頻 polling 抓開賣瞬間（GAME 頁 + 預測的 area 頁同時偵測）
            poll_result = poll_until_open(
                session, config.ACTIVITY_SLUG,
                build_headers(referer=f"{BASE}/activity/detail/{config.ACTIVITY_SLUG}"),
                date_keyword=config.DATE_KEYWORD,
                area_url_hints=area_hints,
                pool=pool,
            )
    else:
        print("[TIMER] 定時啟動已關閉，直接開搶")

    # --- 進 FSM ---
    # 若 polling 階段已拿到 area_url，把它塞進 ctx 並從 AREA state 開始；否則從 GAME 開始
    ctx = Context(session=session, slug=config.ACTIVITY_SLUG, pool=pool,
                  form_cache=cached["forms"])
    if cached["forms"]:
        print(f"[CACHE] 載入 {len(cached['forms'])} 個票區的表單結構（送單可跳過 form GET）")
    if poll_result:
        ctx.area_url = poll_result.area_url
        ctx.area_html = poll_result.area_html   # 有值 → AREA 步驟直接用，不再 GET
        initial_state = State.AREA
        hint = "（含頁面，省一發 GET）" if poll_result.area_html else ""
        print(f"[GAME] 沿用 polling 拿到的場次{hint}: {poll_result.area_url}")
    elif cached["ticket_url"] and cached["forms"].get(cached["ticket_url"]):
        # **T-0 直接送單**：GAME 和 AREA 兩發全省，開場第一發就是 POST。
        # 敢這樣做是因為 T-0 那一刻所有票區都還有票 —— AREA 那發只是去確認一件
        # 當下必然成立的事。沒中（票區滿了 / 表單過期）的話 submit 回 None，
        # FSM 會退回 AREA（ctx.area_url 也在快取裡）照正常流程重來，只虧一發。
        ctx.area_url = cached["area_url"]
        ctx.ticket_url = cached["ticket_url"]
        initial_state = State.TICKET
        # 驗證碼平常是 AREA handler 順手起的 —— 跳過 AREA 就沒人幫忙抓了，這裡自己補。
        # 不補的話 submit 會 fallback 成「現場抓圖 + OCR」，等於把省下來的 RTT 又還回去。
        ctx.captcha_prefetch = CaptchaPrefetch(
            session, build_headers(referer=cached["ticket_url"]), pool=pool)
        print(f"[CACHE] T-0 直接送單，跳過 GAME + AREA: {cached['ticket_url']}")
    elif cached["area_url"]:
        # 冷啟動也能跳過 GAME。這個 URL 過期的話 AREA 會失敗 → FSM 自己 fallback 回
        # GAME 重拿，不用在這裡判斷有效性。
        ctx.area_url = cached["area_url"]
        initial_state = State.AREA
        print(f"[CACHE] 沿用上次的場次 URL，跳過 GAME: {cached['area_url']}")
    else:
        initial_state = State.GAME

    grabbed = False
    try:
        result_url = run(ctx, initial=initial_state, max_iter=None)
        if result_url:
            print(f"[SUCCESS] 搶到了! {result_url}")
            if login_driver is not None:
                # userdata 模式：cookie 灌回原本登入用的瀏覽器
                browser_login.inject_cookies_and_go(
                    login_driver, session, result_url, acc_id=config.ACC_ID)
                grabbed = True
                if config.ENABLE_LINE_NOTIFY and config.LINE_USER_ID:
                    time.sleep(1.5)  # 等結帳頁渲染完再截圖
                    line_push.notify_checkout_from_driver(config.LINE_USER_ID, login_driver)
                # 截圖已經拍完，不會再對這個視窗做 resize/捲動/截圖，這時候縮到工具列是安全的
                # （之前踩的坑是「截圖當下視窗已經最小化」，不是「截圖後才最小化」）
                try:
                    login_driver.minimize_window()
                except Exception:
                    pass
            else:
                # string 模式：開新的乾淨 Chrome 注入 session
                open_chrome_with_session(session, result_url)
        else:
            print("[FAIL] FSM 結束未搶到")

    except KeyboardInterrupt:
        print("\n[EXIT] 手動中斷")
    finally:
        # 先存快取 —— 下面 grabbed 那條會停在無限迴圈等使用者付款，擺後面永遠寫不到
        cache.save(cache_file, config.ACTIVITY_SLUG, config.DATE_KEYWORD,
                   config.AREA_KEYWORD, ctx.area_url, ctx.ticket_url, ctx.form_cache)
        # 總表要印在下面那個「保持開啟」的無限迴圈**之前**，否則永遠印不出來
        perf.summary()
        if login_driver is not None:
            if grabbed:
                # 搶到了：瀏覽器停在結帳頁，保持開啟讓使用者付款
                print("[SUCCESS] 結帳頁已開，瀏覽器保持開啟 — 付款完成後關閉本程式（GUI: STOP）")
                try:
                    while True:
                        time.sleep(3600)
                except KeyboardInterrupt:
                    pass
            try:
                login_driver.quit()
            except Exception:
                pass


if __name__ == "__main__":
    main()
