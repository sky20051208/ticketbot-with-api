"""送單：enqueue（排隊拿 uuid）→ reserve（換 orderId）。**這兩支是唯一需要 token 的地方**。

前端流程（app.js 模組 8a8f + 活動頁 chunk-3225fb1b）照抄：
    payload = {products:[{productId, count}]}
    有劃位（session.ticketArea 且票種 seatAssignment）再加：
        reserveSeats=True, consecutiveSeats=False, finalizedSeats=True(系統配位)
    有序號（presale code）再加 serialNumber

    POST queue/enqueue  → errCode "00" 拿 uuid；waitSecond = 叫你等幾秒再排
    POST ticket/reserve → 帶 uuid，拿到 orderId 就是**票已保留**（15 分鐘內結帳）

finalizedSeats=True 是「系統配位」（前端 seatReserve 預設值），拿到 orderId 後座位就
定了，直接進結帳；設 False 會多一頁自己點位子，搶票時沒有意義還多花時間。
"""
import time

from curl_cffi import requests as cf_requests

from ticketplus_api import QUEUE_API, TICKET_API
from ticketplus_api.session import build_headers


def build_payload(product_id: str, count: int, seat_assignment: bool = False,
                  serial_number: str = "") -> dict:
    payload = {"products": [{"productId": product_id, "count": count}]}
    if seat_assignment:
        payload["reserveSeats"] = True
        payload["consecutiveSeats"] = False
        payload["finalizedSeats"] = True      # 系統配位
    if serial_number:
        payload["serialNumber"] = serial_number
    return payload


# errCode 對照表：從前端 `errorHandler` 的分支 × /assets/lang/tw.json 的訊息湊出來的
# （官方沒有公開文件）。TicketPlus 一律回 HTTP 200，成敗全看 errCode，別看 status code。
ERR_MESSAGES = {
    "00": "成功",
    "101": "操作異常，官方會強制登出重登",
    "102": "查無資料（S3 靜態檔不存在，通常是 id 打錯）",
    "103": "token 無效／已過期，要重新登入",
    "110": "流量管制，重試即可",
    "111": "票種已售完或超過本活動購票上限",
    "112": "票種已售完或超過本活動購票上限",
    "113": "該票區已無座位",
    "114": "購票逾時",
    "115": "票種已售完或超過購票上限（官方會踢回活動頁）",
    "116": "座位已售完／無連續座位",
    "121": "票況已變（排隊那 10 秒內這個票種被買走了）",
    "124": "專屬代碼錯誤／問答題答錯（PRESALE_CODE 填錯）",
    "125": "專屬代碼已被使用過，要換一組新的",
    "135": "圖形驗證碼驗證失敗",
    "136": "圖形驗證碼已過期",
    "137": "排隊中／處理中，照 waitSecond 等",
    "999": "請求本身失敗（前端 axios catch 用的碼，代表網路或 HTTP 層掛了）",
}

# token 死掉時官方回 HTTP 200 + errCode 103，重試再多次也不會活過來 —— 直接中止，
# 讓使用者去重登；不標成致命的話 poll 迴圈會對每個票區一直空打。
AUTH_ERR_CODES = {"101", "103"}

# 這些是「這個票種沒了」，換下一個票區馬上重試，不用等
SOLDOUT_ERR_CODES = {"111", "112", "113", "115", "116", "121"}

# 專屬代碼／驗證碼問題：重試一百次也不會過，直接中止叫人處理
#   124/125 = PRESALE_CODE 填錯或已被用掉
#   135/136 = 這場有圖形驗證碼（本 bot 未實作，見 CLAUDE.md）
CODE_ERR_CODES = {"124", "125", "135", "136"}

# 排隊中 —— 不是錯誤，log 要顯示成「排隊中」而不是一串 errCode
QUEUE_WAIT_CODES = {"137"}

# 網路層（timeout / 連線被重置）一律當 errCode 999 重試，**絕不讓例外炸掉整支 bot**
# （2026-09 準點直送第一發 enqueue 逾時 20s，CurlError 一路炸到 main 直接掛掉）。
#   ENQUEUE_TIMEOUT：**不能短**。曾設 5s（假設「平常 ~100ms，5s 沒回就是連線掛了」），
#     2026-12-09 熱門場實測推翻：T-0 後第 3 發（該拿 uuid 那發）伺服器尖峰要 5s 以上才回，
#     連續 5 次整整 5000ms 被我們自己砍掉重送，每次重送都等於重排，拖了 25s 等到回應時
#     已經 121 售完 —— 三輪送單都同一個模式。伺服器是慢、不是斷。
#     **10s 是遠大排隊系統撈一批處理的週期**（就是 137 回的 waitSecond 10），該發 uuid 那發
#     可能要等到下一批才回 —— timeout 必須大於一個週期，5s 等於一定在處理完成前就砍掉。
#     官網前端（bundle f00f 模組）enqueue timeout = 1e4（10s）就是配合這個週期，逾時當成
#     {errCode:137, localCheck:true, waitSecond:15} 繼續排。我們設 20s = 一個週期 + 餘裕
#     （也是改 5s 之前沒出事的值）。**不要再改到 10s 以下。**
#   reserve 相反：伺服器端配位寫訂單實測要 2s+，維持 _post 預設的長 timeout（官網 reserve 不設 timeout）。
#   NETWORK_RETRY_WAIT：網路失敗後等一下再重排（讓 curl 丟掉壞連線、重建一條新的）。
ENQUEUE_TIMEOUT = 20.0
NETWORK_RETRY_WAIT = 0.5

# 這些碼呼叫端會自己印一行看得懂的訊息（含 RTT），_post 就不要再印技術行洗版
_QUIET_CODES = QUEUE_WAIT_CODES | {"00"}


def describe(code) -> str:
    """errCode → 人看得懂的說明，未知碼原樣回。"""
    return ERR_MESSAGES.get(str(code), "未知錯誤碼")


def is_auth_error(status: int, data: dict) -> bool:
    return status in (401, 403) or str(data.get("errCode")) in AUTH_ERR_CODES


def is_fatal(status: int, data: dict) -> bool:
    """重試也不會好的錯：token 死了、專屬代碼錯、需要圖形驗證碼。"""
    return is_auth_error(status, data) or str(data.get("errCode")) in CODE_ERR_CODES


def _post(session: cf_requests.Session, url: str, payload: dict, token: str,
          label: str, timeout: float = 20.0):
    """回 (status, data, rtt_ms)。errCode 137（排隊中）不在這裡印 —— 那不是錯誤，
    交給呼叫端印一行看得懂的「排隊中」，不要用技術性錯誤訊息嚇人。"""
    t0 = time.perf_counter()
    try:
        res = session.post(url, json=payload, headers=build_headers(token), timeout=timeout)
    except Exception as e:
        # 網路/連線層掛了（timeout、連線被重置…）→ 當成前端 axios catch 的 errCode 999
        # 交給呼叫端重試。**這裡一定要接住** —— 讓 CurlError 往上傳會炸穿整支 bot。
        rtt = (time.perf_counter() - t0) * 1000
        exc = type(e).__name__
        print(f"[{label}] ⚠ 網路層失敗（{exc}），當 errCode 999 重試 — {rtt:.0f}ms")
        return 0, {"errCode": "999", "errMsg": f"{exc}: {e}"[:120]}, rtt
    rtt = (time.perf_counter() - t0) * 1000
    try:
        data = res.json()
    except Exception:
        data = {"errCode": "999", "errMsg": res.text[:120]}
    code = str(data.get("errCode"))
    if code not in _QUIET_CODES:
        print(f"[{label}] HTTP {res.status_code} errCode={code} — {describe(code)} "
              f"RTT {rtt:.0f}ms")
    return res.status_code, data, rtt


def enqueue(session: cf_requests.Session, payload: dict, token: str,
            default_wait: float = 15.0) -> dict:
    """排隊直到拿到 uuid。回 {"uuid": …} / {"currentReservedOrderId": …} / {"error": …}。

    **沒有排隊逾時**：只在「拿到 uuid / 致命錯誤 / 使用者 STOP」才停 —— 對齊清票原則
    （見 __main__ 清票節奏），中途放棄等於把排到一半的位置整個讓掉。

    errCode 不是 "00" 時：
      waitSecond → 官方叫我們等 N 秒再排（照做，硬打只會被推更後面）
      localCheck → 叫前端重新確認票況（我們當作「再排一次」）
      137 但沒給 waitSecond → 等 `default_wait` 再排，**不能放棄**

    最後那條是照官方 `errorHandler` 補的：`enquene()` 自己只認 `n.waitSecond`，
    給不出秒數就轉進 errorHandler，而那裡的 137 分支是
    `setTimeout(…, 1e3 * (e.waitSecond || this.defaultWaitSec))`、`defaultWaitSec: 15`。
    也就是說**官方前端在這種情況會繼續排，我們原本卻直接收工**——尖峰時真的發生就是
    白白讓掉一張票。
    """
    started = time.monotonic()
    attempt = 0
    while True:
        attempt += 1
        status, data, rtt = _post(session, f"{QUEUE_API}/enqueue", payload, token,
                                   "ENQUEUE", timeout=ENQUEUE_TIMEOUT)
        waited = time.monotonic() - started
        if data.get("errCode") == "00":
            if data.get("currentReservedOrderId"):
                print(f"[ENQUEUE] 已有保留中的訂單: {data['currentReservedOrderId']}")
                return {"currentReservedOrderId": data["currentReservedOrderId"]}
            print(f"[ENQUEUE] ✅ 排到了！（第 {attempt} 次，共排 {waited:.1f}s，"
                  f"RTT {rtt:.0f}ms） uuid={data.get('uuid')}")
            return {"uuid": data.get("uuid"), "queue_s": waited}
        if is_fatal(status, data):
            return {"error": f"errCode={data.get('errCode')} {describe(data.get('errCode'))}",
                    "fatal": True}
        wait = data.get("waitSecond")
        if wait:
            print(f"[ENQUEUE] ⏳ 排隊中… 官方要求 {wait}s 後再排"
                  f"（第 {attempt} 次，已排 {waited:.1f}s，RTT {rtt:.0f}ms）")
            time.sleep(float(wait))
        elif data.get("localCheck"):
            print(f"[ENQUEUE] ⏳ 排隊中… 官方要求重新確認票況（第 {attempt} 次）")
            time.sleep(0.5)
        elif str(data.get("errCode")) in QUEUE_WAIT_CODES:
            print(f"[ENQUEUE] ⏳ 排隊中… 官方沒給秒數，比照前端 defaultWaitSec 等 "
                  f"{default_wait:.0f}s（第 {attempt} 次，已排 {waited:.1f}s）")
            time.sleep(default_wait)
        elif str(data.get("errCode")) == "999":
            # 網路層失敗（_post 逾時 / 連線掛了）→ 短暫等一下重排（讓 curl 換一條新連線），
            # 別當沒票放棄（沒有時間上限，靠 STOP 停）。
            print(f"[ENQUEUE] ⚠ 網路層失敗，{NETWORK_RETRY_WAIT}s 後重排"
                  f"（第 {attempt} 次，已排 {waited:.1f}s）")
            time.sleep(NETWORK_RETRY_WAIT)
        else:
            return {"error": f"errCode={data.get('errCode')} {describe(data.get('errCode'))}"}


def reserve(session: cf_requests.Session, payload: dict, uuid: str, token: str,
            default_wait: float = 15.0) -> dict:
    """用 uuid 換 orderId。回 {"orderId": …, "raw": data} / {"requeue": True} / {"error": …}。

    **沒有換單逾時**：只在「拿到 orderId / 致命錯誤 / 要重新排隊(requeue) / 使用者 STOP」
    才停。網路/暫時性錯誤一律重試，不因時間到而放棄手上的 uuid。"""
    body = {**payload, "uuid": uuid}
    started = time.monotonic()
    attempt = 0
    while True:
        attempt += 1
        status, data, rtt = _post(session, f"{TICKET_API}/reserve", body, token, "RESERVE")
        if data.get("orderId"):
            spent = time.monotonic() - started
            print(f"[RESERVE] 🎉 訂單已保留 orderId={data['orderId']}"
                  f"（第 {attempt} 次，耗時 {spent:.1f}s，RTT {rtt:.0f}ms）")
            return {"orderId": data["orderId"], "raw": data, "reserve_s": spent}
        code = str(data.get("errCode"))
        if is_fatal(status, data):
            return {"error": f"errCode={code} {describe(code)}", "fatal": True}
        if code == "999":
            # 前端 axios catch 用的碼 → 網路/HTTP 層問題，不是票的問題，值得重試
            print(f"[RESERVE] {describe(code)}，{default_wait}s 後重試（第 {attempt} 次）")
            time.sleep(default_wait)
            continue
        if code in QUEUE_WAIT_CODES:
            # 官方前端在這裡是「回頭重新 enqueue」而不是拿舊 uuid 重打（errorHandler
            # 的 137 分支：`"reserve"===t ? enquene() : nextStep(s)`）。uuid 是排隊憑證，
            # 過期的憑證再打幾次都不會變成訂單，得重新排一次拿新的。
            wait = float(data.get("waitSecond") or default_wait)
            print(f"[RESERVE] ⏳ 還在排隊中… {wait}s 後重新排隊（第 {attempt} 次，"
                  f"RTT {rtt:.0f}ms）")
            time.sleep(wait)
            return {"requeue": True}
        if status != 200:
            wait = float(data.get("waitSecond") or default_wait)
            print(f"[RESERVE] HTTP {status}，{wait}s 後重試（第 {attempt} 次）")
            time.sleep(wait)
            continue
        return {"error": f"errCode={code} {describe(code)}",
                "soldout": code in SOLDOUT_ERR_CODES}


def grab(session: cf_requests.Session, payload: dict, token: str,
         max_requeue: int = 5) -> dict:
    """enqueue → reserve 一條龍。回 {"orderId": …, "queue_s", "reserve_s"} 或 {"error": …}。
    reserve 回「還在排隊」時整個循環重來（重新 enqueue 拿新 uuid），最多 max_requeue 次。"""
    queue_s = 0.0
    for round_no in range(1, max_requeue + 1):
        queued = enqueue(session, payload, token)
        if queued.get("error"):
            return queued
        if queued.get("currentReservedOrderId"):
            return {"orderId": queued["currentReservedOrderId"], "resumed": True,
                    "queue_s": queue_s + queued.get("queue_s", 0.0), "reserve_s": 0.0}
        queue_s += queued.get("queue_s", 0.0)
        result = reserve(session, payload, queued["uuid"], token)
        if not result.get("requeue"):
            result["queue_s"] = queue_s
            return result
        print(f"[GRAB] 重新排隊（第 {round_no}/{max_requeue} 輪）")
    return {"error": f"重新排隊 {max_requeue} 輪仍未拿到訂單"}


def _to_epoch(value) -> float | None:
    """expiryTimestamp 可能是 epoch 毫秒或 ISO 字串（前端一律丟給 new Date()）。"""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 1e11 else float(value)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def summarize(raw: dict) -> list[str]:
    """從 reserve 回應擠出對人有用的資訊（金額、結帳期限、座位）。抓不到就略過該行，
    **不要因為欄位名猜錯就炸掉** —— 票已經到手了，摘要只是加分。

    欄位名是 2026-08-08 拿真實 reserve 回應對過的：
      頂層     errCode/errMsg/errDetail, orderId, total, remainSecond, welfareFee,
               finalizedSeats, hash, products[]
      products count, productId, ticketAreaName, singleTicketPrice, status,
               expiryTimestamp, createdAt, orderId, idx, hash, userId, userType, seats[]
      seats    ticketAreaId, ticketAreaName, area, row, column, seatId, index, nextIndex
    """
    lines = []
    products = raw.get("products") or []

    if raw.get("total") is not None:
        lines.append(f"金額 ${raw['total']}")

    # remainSecond 是伺服器直接給的剩餘秒數，比自己拿 expiryTimestamp 減本機時鐘準
    left = raw.get("remainSecond")
    expiry = _to_epoch(products[0].get("expiryTimestamp")) if products else None
    if left is None and expiry:
        left = expiry - time.time()
    if left is not None:
        at = time.strftime("%H:%M:%S", time.localtime(expiry)) if expiry else "?"
        lines.append(f"結帳期限 {at}（剩 {int(left // 60)} 分 {int(left % 60)} 秒）")

    seats = [s for p in products for s in (p.get("seats") or [])]
    if seats:
        lines.append(f"座位 {' / '.join(_seat_label(s) for s in seats)}")
    return lines


def _seat_label(seat: dict) -> str:
    """座位 dict → 「GA 17排25號」。

    欄位名是實測對過的：`ticketAreaName`(票區) / `row`(排) / `column`(座位號)。
    刻意不用 `area` —— 那是主辦匯座位圖時留下的內部名稱，實測看過整個票區叫「工作表1」
    （Excel 分頁名），印給客人看只會造成困惑。
    """
    area = seat.get("ticketAreaName") or seat.get("area") or ""
    row, col = seat.get("row"), seat.get("column")
    if row is not None and col is not None:
        return f"{area} {row}排{col}號".strip()
    usable = [str(v) for k, v in seat.items()
              if isinstance(v, (str, int)) and not k.lower().endswith("id")]
    return " ".join(usable) or str(seat)
