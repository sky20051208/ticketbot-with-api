"""遠大帳密驗證（建立 Profile 用）：接管一般 Chrome，在首頁自動彈出的登入對話框填手機 + 密碼，
確認帳密有效。遠大的登入態靠 profile 撐得住（user cookie），這裡只負責「填 + 驗證」，
之後 Chrome 留給人關。只送一次、失敗不重試（避免鎖客人帳號）。
"""
import asyncio
import time

import nodriver as uc

from ticketplus_api.browser_session import read_token

HOME = "https://ticketplus.com.tw/"

# 失敗訊息（「帳號或密碼錯誤」）只是對話框裡多出來的一行純文字，沒有固定 class；
# 欄位旁還有常駐的說明文字。所以送出前先記整頁文字，送出後只看「新出現的行」
_BODY_JS = "document.body.innerText"

_OPEN_LOGIN_JS = (
    "(()=>{const b=[...document.querySelectorAll('button')].find(x=>(x.innerText||'').includes('會員登入'));"
    "if(b)b.click();return !!b;})()"
)


async def _js(tab, expr: str):
    raw = await tab.evaluate(expr, return_by_value=True)
    return raw if isinstance(raw, str) else ""


async def verify_account(port: int, account: str, password: str, timeout: float = 20.0) -> tuple[bool, str]:
    """回 (帳密有效, 失敗訊息)。"""
    browser = await uc.start(host="127.0.0.1", port=port)
    tab = browser.main_tab or browser.tabs[0]
    if await read_token(tab):
        return True, ""                      # 這個 profile 已經是登入狀態
    # 登入是全站共用的 dialog：按右上角「會員登入」才彈出（JS click，避開別的遮罩擋點擊）
    await tab.evaluate(_OPEN_LOGIN_JS, return_by_value=True)
    phone = await tab.select("input[type=tel]", timeout=15)
    if phone is None:
        return False, "找不到登入對話框的手機欄位（改版了？請手動登入）"
    await asyncio.sleep(0.8)
    await phone.send_keys(account)
    pwd = await tab.select("input[type=password]", timeout=5)
    await asyncio.sleep(0.5)
    await pwd.send_keys(password)
    await asyncio.sleep(0.5)
    baseline = set((await _js(tab, _BODY_JS)).splitlines())
    submit = await tab.select("button[type=submit]", timeout=5)
    await submit.click()

    deadline = time.monotonic() + timeout
    errors: list[str] = []
    while time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        if await read_token(tab):
            return True, ""
        try:
            errors = [ln.strip() for ln in (await _js(tab, _BODY_JS)).splitlines()
                      if ln.strip() and ln not in baseline][:3]
        except ValueError:
            errors = []
        if errors:
            await asyncio.sleep(0.5)         # 等訊息跳完整
            break
    return False, "；".join(errors)
