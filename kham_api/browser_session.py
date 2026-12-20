"""寬宏瀏覽器層（nodriver）：登入 + 在頁面內用 fetch 打 kham。

跟 kktix_api.browser_session 同一套設計：保留登入好的瀏覽器，用 tab.evaluate(fetch(...)) 在
同源環境打 kham.com.tw（自動帶 cookie、TLS 指紋就是真 Chrome）。搶票主線全部走 fetch，
分頁只在開頭停到活動頁、結尾跳購物車 —— 不整頁導航，省掉圖片 / JS / 座位圖 .map 的載入，
也避免選位頁自己的 jquery.captcha 去抓一張驗證碼，把我們手上那張蓋掉。

對外提供：
  open_and_login(...) -> (browser, tab, ok)   開瀏覽器、等登入
  page_fetch(tab, url, ...) -> dict            在頁面內 fetch（含 RTT log）
  goto(tab, url)                               導航並等頁面載入
  read_js(tab, expr)                           evaluate 讀 JS 值
"""
import json
import time
import base64
import asyncio

import nodriver as uc
from nodriver import cdp

import browser_login as _tx  # 借用 setup_proxy_bridge（domain 無關）
import config
from kham_api import BASE, parsing, captcha

LOGIN_URL = f"{BASE}/application/utk13/utk1306_.aspx"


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


async def _logged_in(tab) -> bool:
    """頁內抓一次登入頁，用寬宏自己的登入旗標 `var _ul` 判斷（'0' = 未登入，
    選位頁的 addShoppingCart 就是拿它決定要不要逼你當場填帳密）。

    **兩個坑都踩過，所以才這樣寫**：
    1. nodriver 的 `tab.evaluate` 在值 falsy 時回原始 RemoteObject，`bool()` 恆真 ——
       舊寫法 `bool(await tab.evaluate("!!document.querySelector(...)"))` **永遠回 True**，
       沒登入也判定登入完成（2026-09-19 被騙過）。
    2. evaluate 跑在隔離環境，**讀不到頁面的 JS 全域**（`typeof _ul` 是 undefined），
       所以不能直接讀旗標，要抓 HTML 自己解。
    使用者跑去 Google / FB 登入時分頁不在 kham 網域，fetch 會被 CORS 擋 → 當成還沒登入。"""
    res = await page_fetch(tab, LOGIN_URL, log=False)
    return parsing.logged_in(res.get("text") or "") is True


# 把登入頁上「正在顯示的那張」驗證碼畫到 canvas 拿出來（另外抓一張會蓋掉 session 的預期值）
_CAPTCHA_JS = (
    "(()=>{const i=document.querySelector('#chk_pic');"
    "if(!i||!i.complete||i.naturalWidth<2)return '';"
    "const c=document.createElement('canvas');c.width=i.naturalWidth;c.height=i.naturalHeight;"
    "c.getContext('2d').drawImage(i,0,0);return c.toDataURL('image/png');})()"
)
# 寬宏的錯誤訊息是 jQuery UI 對話框（.ui-dialog，不是原生 alert），例如
# 「帳號密碼有錯誤」「驗證碼錯誤」「您的帳號已被鎖住」。抓可見那個的內文（去掉標題 / 按鈕）
_MODAL_JS = (
    "(()=>{for(const d of document.querySelectorAll('.ui-dialog')){"
    "if(!d.getClientRects().length)continue;"
    "const c=d.querySelector('.ui-dialog-content');return (c?c.innerText:d.innerText).trim();}return '';})()"
)
_MAX_CAPTCHA_TRIES = 2   # 寬宏連續登入失敗會鎖帳號（客人的真帳號），寧可少試、退回手動


async def _login_attempt(tab, account: str, password: str, dialogs: list) -> tuple[bool, str]:
    """開登入頁 → 填帳密 + 驗證碼 → 按登入。回 (成功, 失敗訊息)。"""
    await tab.get(LOGIN_URL)
    data = ""
    for _ in range(20):
        await asyncio.sleep(0.3)
        data = await read_js(tab, _CAPTCHA_JS)
        if isinstance(data, str) and data.startswith("data:image"):
            break
    else:
        return False, "登入頁的驗證碼圖沒載出來"
    code = captcha.recognize(base64.b64decode(data.split(",", 1)[1]))
    if len(code) != 4:
        return False, "驗證碼辨識長度不對"
    dialogs.clear()
    values = json.dumps({"ACCOUNT": account, "PASSWORD": password, "CHK": code})
    filled = await read_js(tab, (
        f"(()=>{{const v={values};"
        "for(const k in v){const e=document.getElementById(k);if(!e)return 'no';e.value=v[k];}"
        "const b=document.querySelector('button[onclick^=\"doLogin1\"]');if(!b)return 'no';"
        "setTimeout(()=>b.click(),0);return 'ok';})()"))
    if filled != "ok":
        return False, "登入頁欄位或按鈕找不到（改版了？）"
    for _ in range(8):
        await asyncio.sleep(1.0)
        if await _logged_in(tab):
            return True, ""
        modal = await read_js(tab, _MODAL_JS)
        if isinstance(modal, str) and modal:
            return False, modal
        if dialogs:
            break
    return False, dialogs[-1] if dialogs else ""


async def login_result(tab, account: str, password: str) -> tuple[bool, str]:
    """用帳密登入，回 (成功, 失敗訊息)。**只有驗證碼錯才重試**：密碼錯或看不懂的失敗反覆送，帳號可能被鎖。"""
    captcha.warmup()
    dialogs: list[str] = []

    async def _on_dialog(event):
        dialogs.append(event.message)
        await tab.send(cdp.page.handle_java_script_dialog(accept=True))

    tab.add_handler(cdp.page.JavascriptDialogOpening, _on_dialog)
    message = ""
    try:
        for attempt in range(1, _MAX_CAPTCHA_TRIES + 1):
            ok, message = await _login_attempt(tab, account, password, dialogs)
            if ok:
                return True, ""
            print(f"[LOGIN] 自動登入 #{attempt} 失敗: {message or '(沒有訊息)'}")
            if "驗證碼" not in message:
                break
        return False, message
    finally:
        # 一定要拆掉，不然之後手動操作時的確認框（例如刪購物車）會被自動按掉
        tab.handlers[cdp.page.JavascriptDialogOpening].remove(_on_dialog)


async def auto_login(tab, account: str, password: str) -> bool:
    ok, _ = await login_result(tab, account, password)
    if not ok:
        print("[LOGIN] 改為手動登入")
    return ok


async def verify_account(port: int, account: str, password: str) -> tuple[bool, str]:
    """建立 Profile 用：接管 127.0.0.1:port 那個一般 Chrome，登入一次確認帳密有效。
    寬宏的登入態存不住，所以這裡的目的是「驗證帳密」，不是存登入。Chrome 留給人關。"""
    browser = await uc.start(host="127.0.0.1", port=port)
    tab = browser.main_tab or browser.tabs[0]
    return await login_result(tab, account, password)


async def open_and_login(user_data_dir: str, proxy_url: str = "", timeout: int = 600,
                         login: tuple[str, str] | None = None):
    """開 nodriver → 有帳密（客人表單抓的）就自動登入，否則等使用者手動登入。回 (browser, tab, ok)。"""
    browser = await uc.start(headless=False, user_data_dir=user_data_dir or None,
                             browser_args=_browser_args(proxy_url))
    print(f"[LOGIN] nodriver Chrome 已開: {user_data_dir or '(臨時 profile)'}")
    tab = await browser.get(LOGIN_URL)
    if login and await auto_login(tab, *login):
        print("[LOGIN] 自動登入完成")
        return browser, tab, True
    if not login:
        print("[LOGIN] 沒有客人帳密（卡片要選「客人」，且客人表單有填帳號密碼）")
    print(f"[LOGIN] 請在視窗完成登入（帳號=身分證字號 + 密碼 + 驗證碼，最多 {timeout}s）...")

    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            url = await tab.evaluate("window.location.href", return_by_value=True)
        except Exception:
            await asyncio.sleep(1.0)
            continue
        # 不看停在哪一頁（寬宏登入後可能就留在登入頁），只看登入旗標
        if url and "kham" in url and await _logged_in(tab):
            print(f"[LOGIN] 登入完成: {url}")
            return browser, tab, True
        if url != last:
            print(f"[LOGIN] 等待中... 目前: {url}")
            last = url
        await asyncio.sleep(2.0)  # 每輪要打一發登入頁，別問太密

    print(f"[LOGIN] 超時 {timeout}s 未偵測到登入")
    return browser, tab, False


async def relogin(tab, login: tuple[str, str] | None) -> bool:
    """跑到一半 session 掉了：用客人的帳密重登。沒帳密 / 登入失敗回 False。
    登入後分頁停在登入頁（kham 網域），呼叫端自己導回要用的頁面。"""
    return bool(login) and await auto_login(tab, *login)


def utk02_url(url: str) -> str:
    """UTK02 底下的相對網址（parsing 產的都是）→ 絕對網址。已是絕對就原樣回。
    fetch 的相對網址是相對「分頁目前所在頁」解析的，分頁不一定停在 UTK02，所以一律轉絕對。"""
    return url if url.startswith("http") else f"{BASE}/application/UTK02/{url.lstrip('/')}"


async def goto(tab, url: str, settle: float = 0.6):
    """導航到 url 並等頁面穩定。url 可相對（相對 UTK02）或絕對。"""
    full = utk02_url(url)
    await tab.get(full)
    await asyncio.sleep(settle)
    return full


async def read_js(tab, expr: str):
    """evaluate 讀一個 JS 運算式的值（return_by_value）。失敗回 None。"""
    try:
        return await tab.evaluate(expr, return_by_value=True)
    except Exception as e:
        print(f"[JS] 讀取失敗 ({expr[:40]}...): {e!r}")
        return None


async def page_fetch(tab, url: str, method: str = "GET",
                     body: str | None = None, headers: dict | None = None,
                     timeout: float = 20.0, referrer: str = "", log: bool = True) -> dict:
    """在頁面同源環境 fetch。回 {ok,status,url(轉址後),text} 或 {ok:False,error}。

    分頁必須停在 kham.com.tw 上（同源才帶得到 cookie）。
    referrer：要假裝從哪一頁發的（官方的 ajax 都是從選位頁發，Referer 就是選位頁）。
    log=False 給高頻輪詢用，失敗照樣會印。"""
    url = utk02_url(url)
    opts = {"method": method, "headers": headers or {}, "credentials": "include"}
    if referrer:
        opts["referrer"] = utk02_url(referrer)
    if body is not None:
        opts["body"] = body
    js = (
        "(async()=>{try{"
        "const _a=performance.now();"
        f"const r=await fetch({json.dumps(url)},{json.dumps(opts)});"
        "const _b=performance.now();"
        "const t=await r.text();"
        "const h={};r.headers.forEach((v,k)=>{h[k]=v});"
        "return JSON.stringify({ok:true,status:r.status,url:r.url,text:t,headers:h,"
        "_ttfb_ms:Math.round(_b-_a),_net_ms:Math.round(performance.now()-_a)});"
        "}catch(e){return JSON.stringify({ok:false,error:String(e)});}})()"
    )
    label = url.split("/application/", 1)[-1][:55]
    t0 = time.perf_counter()
    try:
        raw = await asyncio.wait_for(
            tab.evaluate(js, await_promise=True, return_by_value=True), timeout=timeout)
    except Exception as e:
        print(f"[RTT] {method} {label}  wall={round((time.perf_counter()-t0)*1000)}ms FAILED")
        return {"ok": False, "error": f"evaluate 失敗: {e!r}"}
    wall = round((time.perf_counter() - t0) * 1000)
    try:
        res = json.loads(raw)
    except Exception:
        return {"ok": False, "error": "回傳非 JSON", "raw": str(raw)[:200]}
    res["wall_ms"] = wall
    if log or not res.get("ok"):
        print(f"[RTT] {method} {label}  net={res.get('_ttfb_ms','?')}ms "
              f"body={res.get('_net_ms','?')}ms wall={wall}ms  HTTP {res.get('status','-')}")
    return res


async def enable_post_log(tab):
    """除錯用（環境變數 KHAM_NETLOG=1）：把送單 POST 的實際 header / 回應印出來。
    bot 的 fetch 跟人手動按的 POST 會並排出現，用來找出 408 到底差在哪。cookie 只印名字不印值。"""
    posts = {}

    def _show(tag, rid, headers):
        h = {k: (("[" + ",".join(c.split("=")[0].strip() for c in v.split(";")) + "]") if k.lower() == "cookie" else v)
             for k, v in (headers or {}).items()}
        print(f"[NETLOG] {tag} {rid[:6]} {json.dumps(h, ensure_ascii=False)}")

    async def on_req(ev: cdp.network.RequestWillBeSent):
        r = ev.request
        if r.method == "POST" and "UTK02" in r.url:
            posts[ev.request_id] = True
            init = getattr(ev.initiator, "type_", None)
            print(f"[NETLOG] POST {r.url.split('/')[-1][:40]} id={ev.request_id[:6]} "
                  f"發起者={getattr(init, 'value', init)} 頁面={ev.document_url.split('/')[-1][:50]} "
                  f"body={len(r.post_data or '')}B")
            _show("req ", str(ev.request_id), r.headers)

    async def on_extra(ev: cdp.network.RequestWillBeSentExtraInfo):
        if ev.request_id in posts:
            _show("wire", str(ev.request_id), ev.headers)

    async def on_resp(ev: cdp.network.ResponseReceivedExtraInfo):
        if ev.request_id in posts:
            print(f"[NETLOG] resp {str(ev.request_id)[:6]} HTTP {ev.status_code} "
                  f"protocol/headers={json.dumps({k: v for k, v in ev.headers.items() if k.lower() in ('content-length','connection','set-cookie')}, ensure_ascii=False)[:200]}")

    await tab.send(cdp.network.enable())
    tab.add_handler(cdp.network.RequestWillBeSent, on_req)
    tab.add_handler(cdp.network.RequestWillBeSentExtraInfo, on_extra)
    tab.add_handler(cdp.network.ResponseReceivedExtraInfo, on_resp)
    print("[NETLOG] 送單 POST 網路紀錄已開（人手動按送出的那發也會印）")
