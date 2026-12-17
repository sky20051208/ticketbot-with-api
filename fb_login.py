"""拓元 FB 自動登入：幫「建立 Profile」的那個一般 Chrome 填 FB 帳密，停在需要批准的畫面。

為什麼是「接管」而不是 Selenium 開瀏覽器：create_profile 用一般 Chrome 開（沒有自動化旗標，
Google / FB 才不會擋），這裡只是多開 --remote-debugging-port，讓 Selenium 用
debugger_address 接上去操作；`navigator.webdriver` 實測是 false。
做完只停 chromedriver（`service.stop()`），**不關 Chrome**，後面的批准 / 驗證碼 / 手動操作
都交給人。帳密只填一次、不重試（FB 連續失敗會鎖客人的帳號）。
"""
import random
import time

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

LOGIN_URL = "https://tixcraft.com/login"

OK, APPROVAL, WRONG, CONSENT, UNKNOWN = "ok", "approval", "wrong_password", "consent", "unknown"

_APPROVAL_URL = ("checkpoint", "two_step_verification", "two_factor", "login/device-based",
                 "login/approval", "approvals", "remember_browser", "authentication")
_WRONG_TEXT = ("密碼不正確", "輸入的密碼有誤", "你輸入的密碼", "password that you entered", "incorrect password")


def classify(url: str, text: str = "") -> str:
    """依目前網址 / 畫面文字判斷登入送出後停在哪（純函式）。"""
    u = (url or "").lower()
    if "tixcraft.com" in u and "/login" not in u:
        return OK
    if any(k in u for k in _APPROVAL_URL):
        return APPROVAL
    if "facebook.com" in u:
        t = text or ""
        if any(k in t for k in _WRONG_TEXT):
            return WRONG
        if "dialog/oauth" in u or "/privacy/consent" in u:
            return CONSENT
    return UNKNOWN


def _type(el, text: str):
    for ch in text:
        el.send_keys(ch)
        time.sleep(random.uniform(0.04, 0.14))


def run(port: int, account: str, password: str, log=print, timeout: float = 30.0,
        submit: bool = True) -> str:
    """接管 127.0.0.1:port 的 Chrome → 拓元登入頁 → FB → 填帳密送出 → 等到停下來。回 classify 的結果。"""
    opts = Options()
    opts.debugger_address = f"127.0.0.1:{port}"
    driver = webdriver.Chrome(options=opts)
    try:
        driver.get(LOGIN_URL)
        driver.find_element(By.ID, "loginFacebook").click()
        deadline = time.monotonic() + 20
        email = None
        while time.monotonic() < deadline and email is None:
            found = [e for e in driver.find_elements(By.CSS_SELECTOR, "input[name=email]") if e.is_displayed()]
            email = found[0] if found else None
            if not email:
                time.sleep(0.5)
        if email is None:
            log(f"[FB] 找不到 FB 帳號欄（目前 {driver.current_url[:80]}），請手動登入")
            return UNKNOWN
        time.sleep(random.uniform(0.6, 1.2))
        _type(email, account)
        pwd = driver.find_element(By.CSS_SELECTOR, "input[name=pass]")
        time.sleep(random.uniform(0.3, 0.8))
        _type(pwd, password)
        time.sleep(random.uniform(0.3, 0.8))
        if not submit:        # 測試用：只填不送
            log("[FB] (submit=False) 已填好，不送出")
            return UNKNOWN
        pwd.send_keys(Keys.ENTER)
        log("[FB] 已送出帳密，等結果…")

        state = UNKNOWN
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            time.sleep(1.0)
            try:
                url = driver.current_url
                text = driver.find_element(By.TAG_NAME, "body").text[:2000]
            except Exception:
                continue
            state = classify(url, text)
            if state != UNKNOWN:
                break
        return state
    finally:
        # 只停 chromedriver，Chrome 留給人接手
        try:
            driver.service.stop()
        except Exception:
            pass


MESSAGES = {
    OK: "✅ FB 登入完成，已回到拓元",
    APPROVAL: "⏸ 停在 FB 批准 / 驗證畫面 —— 請客人在手機批准，或自己完成驗證",
    WRONG: "❌ FB 說密碼不對，已停手（不重試，避免鎖帳號），請跟客人確認密碼",
    CONSENT: "⏸ 停在 FB 授權畫面，請手動按「繼續」",
    UNKNOWN: "⚠️ 沒辨識出停在哪，請看視窗手動處理",
}
