"""ticket.ibon.com.tw 的 JSON API（唯讀目錄 + 開賣偵測）。

全部是 `POST /api/<服務>/<方法>`，body 是 FormData（urlencoded 也吃）或 JSON，
回應統一包一層 `{StatusCode, Message, Item, Total}` —— 真正的資料在 `Item`。
**回應沒有宣告 charset，curl_cffi 會猜錯編碼**，所以一律自己 `content.decode("utf-8")`。

一支都不需要登入（`GetIV` 除外，它要 cookie 才給得出 `User_id`）。
"""
import json
import time

from curl_cffi import requests as cf_requests

from ibon_api import TICKET
from ibon_api.session import api_headers


class ApiError(RuntimeError):
    pass


def _unwrap(res, label: str):
    """回應 → `Item`。ibon 一律 HTTP 200，錯誤看 `StatusCode`。"""
    if res.status_code != 200:
        raise ApiError(f"{label} HTTP {res.status_code}")
    try:
        body = json.loads(res.content.decode("utf-8"))
    except Exception as e:
        raise ApiError(f"{label} 回應不是 JSON: {e}") from e
    if body.get("StatusCode") not in (0, None):
        raise ApiError(f"{label} StatusCode={body.get('StatusCode')} {body.get('Message')}")
    return body.get("Item")


def _post(session, path: str, data=None, js=None, label: str = "", timeout: float = 15.0):
    kw = {"json": js} if js is not None else {"data": data or {}}
    res = session.post(f"{TICKET}{path}", headers=api_headers(), timeout=timeout, **kw)
    return _unwrap(res, label or path)


def get_activity(session, activity_id: str) -> dict:
    """活動詳情。**`ActivityCode` 就是 orders 那邊的 `PRODUCT_ID`**（實測三個活動都對得上），
    開賣前也拿得到 —— 這是開賣前唯一能先確認「活動代碼填對了」的欄位。
    回應 200KB~570KB（塞滿注意事項 HTML），只在啟動時打一次。"""
    return _post(session, "/api/ActivityInfo/GetDetailData",
                 data={"id": str(activity_id)}, label="GetDetailData") or {}


def get_games(session, activity_id: str, browse_type: int = 0) -> list[dict]:
    """場次列表（開賣偵測的主力，500B / ~70ms）。

    **`hasDeadline` 一定要帶 True**，不帶的話 `Href` / `StartDT` / `EndDT` 全是 null
    （踩過：以為活動沒開賣，其實是 payload 少一個欄位）。

    每筆有：
      `Href`        開賣後才有值 → `/ActivityInfo/GoTicketURL?GoUrl=<urlencode 的 orders 網址>`
                    **`Href` 從 null 變有值就是「開賣了」**（`CanBuy` 同步翻 true）
      `StartDT`/`EndDT`  售票起訖
      `NowDT`       伺服器時間（精度到 0.1µs，對時比 HTTP Date header 準）
      `Rush`        1 = Angular 搶票模式，0 = 走 orders UTK02
      `PreQueue`/`PreQueueTime`  Queue-it 前置排隊（實測沒擋，但值得記著）
      `SoldOut` / `CanBuy` / `GameLoginRequired`
    """
    item = _post(session, "/api/ActivityInfo/GetGameInfoList",
                 js={"id": int(activity_id), "hasDeadline": True,
                     "SystemBrowseType": int(browse_type)},
                 label="GetGameInfoList") or {}
    return item.get("GIHtmls") or []


def server_now(games: list[dict]) -> str:
    for g in games:
        if g.get("NowDT"):
            return g["NowDT"]
    return ""


# ---- 以下三支只有 Rush=1 的活動有資料，Rush=0 一律回 None / [] ----

def get_performance_data(session, product_id: str) -> dict | None:
    """Rush 模式的場次資訊（`Quantity_Limit` 每單上限 / `Show_Limit` 每人上限 /
    `Sell_Start_DateTime` / `PreQueue`）。一般模式回 None。"""
    return _post(session, "/api/Event/GetPerformanceInfoData",
                 data={"productId": product_id}, label="GetPerformanceInfoData")


def get_areas(session, performance_id: str) -> list[dict]:
    """Rush 模式的即時票區。每區 `{PerformancesPriceAreas_Id, PerformancesPriceAreas_Name,
    Price, Area_Sort_No, Total_Amount(總量不是剩餘), Sold_Out(1=售完),
    PriceTypes_Info:[{PerformancesPriceTypes_Id, …_Name, …_Price}]}`。

    **沒有剩餘張數**，只有 `Sold_Out` —— 所以 Rush 模式的清票只能看「售完旗標翻回 0」。"""
    item = _post(session, "/api/Event/GetAreasInfo",
                 data={"performanceId": performance_id}, label="GetAreasInfo")
    return (item or {}).get("Areas_Info") or []


def get_entrance_verify(session, performance_id: str, product_id: str) -> list[dict]:
    """Rush 模式的入場驗證需求（空 list = 不用驗證，直接進 /Event）。
    有東西代表這場要先過 `/Vaildate`（身分證 / 會員碼 / 密碼），
    每筆有 `EntranceVerifyID` / `authentication_type`（"1" = 還要密碼）/ `member_type_id`。"""
    return _post(session, "/api/Vaildate/GetVaildateData",
                 data={"performanceId": performance_id, "productId": product_id},
                 label="GetVaildateData") or []


def get_iv(session) -> dict:
    """Rush 模式送單前要的一次性資料：`{IV, User_id, Buy_DateTime}`。
    **沒登入時 `User_id` 會是空字串**（HTTP 還是 200），可以拿來當登入檢查。"""
    return _post(session, "/api/Event/GetIV", label="GetIV") or {}


def send_buy_data(session, payload: dict):
    """官方前端在加密前會先 fire-and-forget 打這一發（`subscribe(en=>{})`，回應根本沒用）。
    推測是後端埋點／預熱。照著送一份，行為跟真瀏覽器一致；失敗不影響送單。"""
    try:
        session.post(f"{TICKET}/api/Event/GetBuyData", headers=api_headers(),
                     json=payload, timeout=8)
    except Exception as e:
        print(f"[RUSH] GetBuyData 失敗（不致命）: {e!r}")


class GamePoller:
    """開賣偵測：反覆打 `GetGameInfoList`，等某一場的 `Href` 冒出來。

    只送一發就拿到**整個活動所有場次**的狀態，所以多場次不需要多打 —— 直接在回應裡挑。
    log 有節流（開賣瞬間每秒 10 幾筆印不完，反而拖慢迴圈）：狀態一變立刻印，
    沒變則每 0.5s 一筆摘要。
    """

    def __init__(self, session, activity_id: str, interval: float = 0.3):
        self.session = session
        self.activity_id = str(activity_id)
        self.interval = max(0.05, float(interval))
        self.n = 0
        self._last_sig = None
        self._last_log = 0.0

    def poll_once(self) -> list[dict]:
        self.n += 1
        try:
            return get_games(self.session, self.activity_id)
        except Exception as e:
            self._log(f"[POLL] 第 {self.n} 次失敗: {e}", force=True)
            return []

    def _log(self, msg: str, force: bool = False):
        now = time.monotonic()
        if force or now - self._last_log >= 0.5:
            print(msg)
            self._last_log = now

    def report(self, games: list[dict]):
        """狀態有變就立刻印（開賣那一瞬間一定看得到），否則節流。"""
        sig = tuple((g.get("GameInfoName"), bool(g.get("Href")), g.get("CanBuy"),
                     g.get("SoldOut")) for g in games)
        changed = sig != self._last_sig
        self._last_sig = sig
        state = " / ".join(
            f"{(g.get('ShowSaleDate') or g.get('GameInfoName') or '')[:18].strip()}"
            f"={'可買' if g.get('Href') else ('售完' if g.get('SoldOut') else '未開')}"
            for g in games) or "(沒有場次)"
        self._log(f"[POLL] 第 {self.n} 次 {state}", force=changed)
