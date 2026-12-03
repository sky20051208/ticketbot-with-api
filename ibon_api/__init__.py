"""ibon 售票系統 API 模式套件（純 curl_cffi，不需要瀏覽器就能偵測 + 送單）。

Entry point: `python -m ibon_api --config <path>`。GUI 平台選 IBON；
ACTIVITY SLUG 填**活動頁網址或活動 id**（`https://ticket.ibon.com.tw/ActivityInfo/Details/39906`
或 `39906`），也吃 `PRODUCT_ID=xxx` / 整串 orders 的 UTK0201_000 網址。

## 兩個網域、兩套系統（最容易搞混的就這個）

| 網域 | 是什麼 | 誰在用 |
|------|--------|--------|
| `ticket.ibon.com.tw` | Angular SPA + JSON API（`/api/...`） | 活動目錄、場次、開賣偵測 |
| `orders.ibon.com.tw` | **UTK02 ASP.NET**（跟寬宏 kham 同一套售票軟體） | 一般模式的票區/張數/購物車 |

活動的「立即購票」連到哪裡，由 `GetGameInfoList` 的 **`Rush`** 決定：
- **`Rush=0`（一般模式，實測 507 個場次裡 506 個是這種）** → `orders.ibon.com.tw/application/UTK02/…`
  - 有劃位 → `UTK0201_000.aspx`（選票區）→ `UTK0201_001.aspx`（電腦配位輸入張數）
    或 `UTK0205_.aspx`（自行選位點座位）→ `UTK0206_.aspx`（購物車）
  - 不劃位 → `UTK0202_.aspx`（直接輸入張數）→ 購物車
- **`Rush=1`（搶票模式，只有 1 個場次在用）** → 留在 Angular：`/Vaildate` → `/Event` → `/EventBuy`
  → 前端自己 AES 加密訂單 → 直接跳 `UTK0206_0.aspx`（見 [crypto.py](crypto.py) / `reserve.buy_rush`）

本套件兩種都做，主力是一般模式。

## 登入：只要 `ibonqware` 一顆 cookie（2026-09-21 實測）

`ibonqware=mem_id=…&mem_email=…&huiwanTK=…&ibonqwareverify=…`，domain `.ibon.com.tw`，
**兩個網域共用**。實測只帶這一顆（連 `cf_clearance` 都不帶）就能：
  - `orders.ibon.com.tw` 認得出會員（頁面渲染出 email）
  - `ticket.ibon.com.tw/api/Event/GetIV` 回得出 `User_id`
**Cloudflare 沒有擋 curl_cffi 的 chrome 指紋**，所以不需要 `cf_clearance`，也不需要開瀏覽器。
→ `COOKIE_SOURCE="string"` 直接貼 cookie 是 ibon 的主要模式；`"userdata"` 只是替代方案。
登入本身走 OPENPOINT SSO（`huiwan.ibon.com.tw`），bot 不碰，人工登入一次就好。

## 開賣前拿不到 PERFORMANCE_ID（設計上的硬限制）

`GetGameInfoList` 在 `CanBuy=false`（還沒到開賣時間）時 **`Href` 回 null**，
而 `Href` 是全站唯一會吐出 `PERFORMANCE_ID` 的地方 —— `GetDetailData` / `GetSeoData`
/ `GetOtherData` 全都沒有，舊的選日期頁 `UTK0201_.aspx?PRODUCT_ID=…` 已經 404（ibon
把它搬到 Angular 了，跟寬宏不一樣）。所以：
- **開賣偵測就是 poll `GetGameInfoList` 等 `Href` 冒出來**（500B / ~70ms，超輕）
- 拿到之後寫進 `profiles/acc_N/ibon_cache.json`，**下次冷啟動就能直接打票區頁**，省一發
- 使用者手上已經有 orders 網址的話直接貼，也是走快路徑

附帶好處：`GetGameInfoList` 每筆都帶 **`NowDT`（伺服器時間，到 0.1µs）**，
拿來校正本機時鐘比 HTTP `Date` header（只有秒）準得多。

## 實測數字（2026-09-21，家用網路打台灣 origin）

```
GetGameInfoList      ~70ms /   0.5KB   ← 開賣偵測用這支
GetAreasInfo (Rush)  ~70ms /   1.7KB
UTK0201_000 票區頁   ~170ms / 161KB    ← 一般模式的即時票況（含每區空位數）
UTK0201_001 張數頁   ~230ms /  69KB
UTK0205_ 選位頁      ~230ms /  85KB
UTK0206_ 購物車      ~480ms / 105KB
```
161KB 是解壓後大小，傳輸有 gzip；`orders` 連打 8 發 0.3s 間隔沒被擋。

## 票況資料在哪

- **一般模式**：票區頁 `UTK0201_000.aspx` 的 inline `const jsonData = '[…]'`，
  每區 `{PERFORMANCE_PRICE_AREA_ID, GROUP_ID, NAME, PRICE, SORT, AMOUNT, BACKGROUND_COLOR}`。
  `AMOUNT` 是**字串**：數字（精確空位）/ `熱賣中`（多到不想講）/ `已售完`；
  `BACKGROUND_COLOR == "disabled"` = 不能點。要精確張數就進 `UTK0201_001` 看 `H_AMOUNT`
- **Rush 模式**：`/api/Event/GetAreasInfo`，每區只有 `Sold_Out` 0/1，沒有剩餘張數

## 反機器人

- **`orders.ibon.com.tw` 有自家 WAF，會依「這個 IP 近期打了多少」機率性拒絕**
  （HTTP 403 + 6.3KB 的「連線安全檢查 / Access Temporarily Restricted」頁，
  `parsing.access_denied` 認它）。2026-09-21 從家用 IP 實測出來的曲線：
    - IP 乾淨時：1.5 req/s 連打 25 發，25/25 都 200
    - 累積打到七十幾發之後：**拒絕率跳到 ~50% 並且卡在那裡**。之後降到
      30 秒一發、連跑 20 分鐘 40 發，403 比例 50%（前半 45% / 後半 55%）——
      **看不到任何回復趨勢**，不是短期冷卻就會過去的東西
    - 換 curl_cffi 的 impersonate 指紋（chrome124/131/136/142/145/146、safari、firefox）
      **沒有差別**；重用 session 帶著 `__cf_bm` / `_cfuvid` 也**沒有差別**
    - 同一時間 `ticket.ibon.com.tw` 的 JSON API 完全不受影響，照樣 200
  ⇒ 設計上的結論（已寫進 `__main__` 的節奏常數）：**開賣偵測打 API，orders 只在
  要買的時候碰**，403 當成「立刻重試」而不是「被封鎖」，長時間清票要放慢。
  ⇒ **正式開搶前不要用同一個 IP 對 orders 做大量測試** —— 半小時前的乾跑會讓你
  帶著 50% 的拒絕率進 T-0。要試就開 proxy（`ENABLE_PROXY_POOL`）或換機器。
  多開時同理 —— N 個 instance 共用一個出口 IP 就是 N 倍流量。
- `GOOGLEV3_TOKEN` 欄位在 UTK0201_001 / UTK0205 都預留了，但實測的活動**沒有載
  reCAPTCHA 腳本**（全站 `grecaptcha` 零命中），欄位送空的就過。真的有活動打開它時
  bot 送不出去，只能退回瀏覽器 —— [reserve.py](reserve.py) 會把這種回應標成 fatal
- **沒有圖形驗證碼**（跟寬宏不一樣，ibon 的 UTK0205 沒有 `pic.aspx`）
- 首頁載 Queue-it（`static.queue-it.net`），`GetGameInfoList` 也有 `PreQueue` 旗標，
  但 **orders 那三頁完全沒有 queue 相關程式碼**，實測 `PreQueue=1` 的活動照樣直接打得進去。
  別當保證 —— 哪天對方改成伺服器端擋（Queue-it KnownUser）就會整組失效
- `ticket.ibon.com.tw` 前端有個 `getMD5Token4Buyer()` + `appendToIbonqwareCookie()`
  會往 cookie 補 `&datetime=&checksum=`，看起來像送單防護 —— **實際是死程式碼**，
  整包 bundle（main + scripts）零呼叫點。不用實作

## 鐵律（跟其他平台一致）

- 每個檔都 `import config` + `config.XXX`，**絕不** `from config import X`，
  也絕不把 `config.X` 當 function default arg（GUI override 會失效）
- HTML/JS 解析一律放 [parsing.py](parsing.py)，那裡零 HTTP、純函式
- 常數從 `from ibon_api import TICKET, ORDERS, UTK02` 取
"""

TICKET = "https://ticket.ibon.com.tw"      # Angular SPA + JSON API
ORDERS = "https://orders.ibon.com.tw"      # UTK02 ASP.NET 售票流程
UTK02 = f"{ORDERS}/application/UTK02"
CART_URL = f"{UTK02}/UTK0206_.aspx"        # 購物車（一般模式送單成功的落點）
RUSH_CART_URL = f"{UTK02}/UTK0206_0.aspx"  # Rush 模式：帶 EncryptData 直接建單的購物車
