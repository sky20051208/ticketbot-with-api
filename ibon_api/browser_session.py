"""ibon 的瀏覽器層（nodriver）：只做兩件事 —— 登入抓 cookie、搶到後把購物車開給客人。

**搶票主線完全不用瀏覽器**：ibon 只認一顆 `ibonqware`，curl_cffi 帶著它就能偵測 + 送單
（見套件 docstring）。所以這支是選配：
  - `COOKIE_SOURCE="userdata"` 時開 profile 讓使用者登入，抓 cookie 回來給 curl_cffi
  - 搶到票後把同一個視窗導到購物車，客人直接接手付款

登入流程本身是 OPENPOINT SSO（`huiwan.ibon.com.tw`），中間會跳好幾個網域，所以
**不看網址、只看 cookie 有沒有出現 `mem_id`** —— 這是唯一可靠的登入判準。
"""
import asyncio
import time

import nodriver as uc

import browser_login as _tx      # 借 setup_proxy_bridge（跟網域無關）
import config
from ibon_api import TICKET, CART_URL
from ibon_api.session import COOKIE_NAME, extract_ibonqware, member_id, describe

READ_COOKIE_JS = (
    "(function(){var m=document.cookie.match(/(?:^|;\\s*)ibonqware=([^;]*)/);"
    "return m?decodeURIComponent(m[1]):'';})()"
)


def _browser_args(proxy_url):
    args = ["--no-first-run", "--no-default-browser-check", "--disable-notifications"]
    if config.WINDOW_W > 0 and config.WINDOW_H > 0:
        args.append(f"--window-size={config.WINDOW_W},{config.WINDOW_H}")
    if config.WINDOW_X >= 0 and config.WINDOW_Y >= 0:
        args.append(f"--window-position={config.WINDOW_X},{config.WINDOW_Y}")
    if proxy_url:
        port = _tx.setup_proxy_bridge(proxy_url)
        if port:
            args.append(f"--proxy-server=http://127.0.0.1:{port}")
            args.append("--webrtc-ip-handling-policy=disable_non_proxied_udp")
    return args


async def read_cookie(tab) -> str:
    """讀頁面上的 `ibonqware` 值。讀不到回空字串。

    `ibonqware` **不是 httpOnly**（前端自己在讀 mem_id），所以 `document.cookie` 拿得到。
    nodriver 在值 falsy 時會回原始 RemoteObject，所以要先確認型別是 str 才用。
    """
    try:
        raw = await asyncio.wait_for(tab.evaluate(READ_COOKIE_JS, return_by_value=True),
                                     timeout=8.0)
    except Exception:
        return ""
    return raw if isinstance(raw, str) else ""


async def open_and_login(user_data_dir: str, proxy_url: str = "", timeout: int = 600):
    """開瀏覽器等使用者登入，回 `(browser, tab, ibonqware值)`。

    profile 裡已經有登入態的話通常一秒內就回來（ibonqware 是持久 cookie，不像寬宏
    那種關掉就沒的 session cookie）。**但那也代表它可能是上次留下的舊的** ——
    真正能不能用要由 `session.check_login()` 打伺服器確認，這裡只負責取值。
    """
    browser = await uc.start(headless=False, user_data_dir=user_data_dir or None,
                             browser_args=_browser_args(proxy_url))
    print(f"[LOGIN] nodriver Chrome 已開: {user_data_dir or '(臨時 profile)'}")
    tab = await browser.get(f"{TICKET}/")
    print(f"[LOGIN] 請在視窗右上角用 OPENPOINT 登入（最多 {timeout}s）...")

    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        value = extract_ibonqware(await read_cookie(tab))
        if member_id(value):
            print(f"[LOGIN] 登入完成: {describe(value)}")
            return browser, tab, value
        try:
            url = await tab.evaluate("window.location.href", return_by_value=True)
        except Exception:
            url = ""
        if isinstance(url, str) and url and url != last:
            print(f"[LOGIN] 等待中... 目前: {url}")
            last = url
        await asyncio.sleep(1.0)

    print(f"[LOGIN] 超時 {timeout}s 未取得 {COOKIE_NAME}")
    return browser, tab, ""


async def goto_cart(tab, url: str = ""):
    """把分頁導到購物車（搶到之後叫客人接手的地方）。"""
    target = url or CART_URL
    try:
        await tab.get(target)
        await asyncio.sleep(1.5)
        print(f"[DONE] 瀏覽器已開到 {target}")
    except Exception as e:
        print(f"[WARN] 導航購物車失敗: {e!r}")
