# CLAUDE.md

多平台搶票機器人（Tixcraft / KKTIX / 寬宏 / TicketPlus / ibon）+ 本機 War-Room 網頁 GUI。只剩 API 引擎（舊 nodriver 腳本已移除）。

## 架構 1 分鐘版

- **平台分派**：GUI 依 `config.PLATFORM` spawn 對應套件（見 [webgui/server.py](webgui/server.py) spawn 段）
  - `TIXCRAFT` → `python -m tixcraftapi`（curl_cffi 打 API，FSM 架構；userdata cookie 模式用 Selenium 開 Chrome 登入）
  - `KKTIX` → `python -m kktix_api`（nodriver 開瀏覽器登入 → 純封包偵測：base_info 抓票種目錄 + register_info 高頻偵測開賣 → fetch 送單。票種是 Angular 前端渲染，raw HTML 拿不到，所以走 KKTIX JSON API。slug 要用「場次」slug 非「活動」slug）
  - `TICKETPLUS` → `python -m ticketplus_api`（見下方專節；全 JSON API，**開賣偵測不需要登入**）
  - `KHAM`（寬宏）→ `python -m kham_api`（nodriver 登入 → 全程頁內 fetch 打 ASP.NET 頁面；驗證碼 ddddocr + 限制 25 字元集；後端在台灣 GCP，不能搬美東。細節見 [kham_api/__init__.py](kham_api/__init__.py)）
  - `IBON` → `python -m ibon_api`（**純 curl_cffi、不需要瀏覽器**：登入只要 `ibonqware` 一顆 cookie。偵測打 `ticket.ibon.com.tw` 的 JSON API，送單打 `orders.ibon.com.tw` 的 UTK02 —— 跟寬宏是同一套 ASP.NET 售票軟體。見下方專節）
- **瀏覽器層分兩套（刻意的，不要統一）**：拓元走 **Selenium**（[browser_login.py](browser_login.py) / [finalize.py](tixcraftapi/finalize.py)），KKTIX / 寬宏 / 遠端登入走 **nodriver**。2026-07-26 曾把拓元改成 nodriver，實測被鎖，已整包回退——**不要再改**。改 nodriver 那次踩到的兩個坑（哪天真要動再看）：`Network.clearBrowserCookies` 是「整個 profile 全域清空」，連 Google / FB 登入 cookie 一起殺（selenium 的 `delete_all_cookies()` 只清目前 domain，語意完全不同，賠掉一個 profile）；`tab.evaluate` 值 falsy 時回原始 RemoteObject，`bool()` 恆真
- **驗證碼**：統一走 [captchaAI/predict.py](captchaAI/predict.py) 的 `recognize_captcha(bytes)`（自訓 ONNX），[tixcraftapi/captcha.py](tixcraftapi/captcha.py) 呼叫它，**不要自己建 OCR 實例**
- **GUI**：[webgui/](webgui/) 是 FastAPI + 原生 JS 的本機網頁版（`python run_webgui.py` 啟動），每張卡片對應一個 Python 子進程
- **根目錄只放 runtime 必要檔**：診斷 / 壓測腳本在 [tools/](tools/)（`python tools/bench_xxx.py`，開頭自己把專案根加進 `sys.path`）；VPS / AWS 東京機 / 多 IP 的維運腳本、圖示、`vps_desktop/` 整組在 [deploy/](deploy/)（彼此用 `$PSScriptRoot` / `%~dp0` 互找，**要搬就整組搬**；VPS 端路徑寫在 [setup_vps.sh](deploy/setup_vps.sh)）

## tixcraftapi/ 套件結構（API 模式，FSM 架構）

FSM：`runner.run` 派發 handler → handler 呼叫步驟函式 → 回「落點 URL 或 None」→ `state.classify(url)` 決定下個 state。
Happy path：`GAME → AREA → TICKET → QUEUE → CHECKOUT`；AREA 被導去驗證頁 → `VERIFY` → 回 AREA（不吃 cooldown）；落到 `/login` → `LOGIN_FAIL` terminal。

| 檔案 | 職責 |
|------|------|
| [tixcraftapi/__init__.py](tixcraftapi/__init__.py) | 只放 `BASE = "https://tixcraft.com"` 常數 |
| [tixcraftapi/__main__.py](tixcraftapi/__main__.py) | entry point（`python -m tixcraftapi --config X`）：argparse + `load_config_override` + log timestamp monkey-patch + `main()` 串接 |
| [tixcraftapi/state.py](tixcraftapi/state.py) | `State` enum + `classify(url)` — **全套件唯一的 URL 語意判斷**，零依賴 |
| [tixcraftapi/cache.py](tixcraftapi/cache.py) | 跨次執行的快取（`profiles/acc_N/tixcraft_cache.json`）：存 `area_url`（冷啟動跳過 GAME）+ 各票區表單結構（送單跳過 form GET）。只在 slug + date_keyword 都對得上時採用；過期由 FSM 自己 fallback 回 GAME 修正 |
| [tixcraftapi/runner.py](tixcraftapi/runner.py) | FSM runner + `Context` + handlers — **唯一讀 config 的地方**（call-time 注入步驟函式）；AREA 重入 cooldown 5s / 403 cooldown 8s；captcha prefetch 掛 `ctx.captcha_prefetch` |
| [tixcraftapi/errors.py](tixcraftapi/errors.py) | `Blocked403` + `raise_if_blocked(res, label)` — 步驟撞 403 一律 raise，音效/cooldown 由 runner 統一處理 |
| [tixcraftapi/alerts.py](tixcraftapi/alerts.py) | 音效（sounds/403.wav、sounds/checkout.wav），只被 runner 呼叫 |
| [tixcraftapi/proxy_bridge.py](tixcraftapi/proxy_bridge.py) | `LocalProxyBridge`：起 127.0.0.1 forwarder 自動補 `Proxy-Authorization`；給 Chrome 用（cmdline 不認 inline auth）。daemon thread，process 結束自動收 |
| [tixcraftapi/session.py](tixcraftapi/session.py) | `build_session` (curl_cffi + cookie + proxy)、`build_headers`、`warmup_session`、`keep_alive_loop`（背景 ping 維持 TLS）、`WarmPool`（常駐熱連線，並行請求都走它）、`csrf_from_cookie`（不用 GET 頁面就算出表單 `_csrf`，見下方專節） |
| [tixcraftapi/parsing.py](tixcraftapi/parsing.py) | 純 regex 解析，**「拓元頁面長什麼樣」的知識全集中這檔**：`game_not_open`、`has_area_button`、`parse_game_area_url`、`parse_hidden_inputs`、`parse_ticket_form`、`find_ticket_codes`、`parse_area_availables` |
| [tixcraftapi/game.py](tixcraftapi/game.py) | Step 1：`select_game`（選場次）、`poll_until_open`（T-0 高頻 polling 抓開賣，回 `PollResult`）|
| [tixcraftapi/verify.py](tixcraftapi/verify.py) | Step 2：`handle_verify`（presale code 驗證頁；一次 POST 帶 `confirmed=true` 省 RTT，失敗 fallback 走兩步） |
| [tixcraftapi/area.py](tixcraftapi/area.py) | Step 3：`select_area`（排除關鍵字 + 四種模式；被 redirect 時**回傳落點 URL 交 FSM**，不自己處理 verify；`prefetched_html` 有值就跳過 GET） |
| [tixcraftapi/captcha.py](tixcraftapi/captcha.py) | `fetch_captcha_image`、`solve_captcha`（重試直到 4 字）、`CaptchaPrefetch`（跑在 `WarmPool` 上做 GET+OCR，每步都印耗時；**啟動後到 submit POST 之間 session 不可再 GET /ticket/captcha**，server 只認最後一張） |
| [tixcraftapi/submit.py](tixcraftapi/submit.py) | Step 4：`submit_ticket`（並行 GET 表單+抓驗證碼；驗證碼錯換一張，倒數第二輪起重抓表單避免 _csrf 過期）。**坑（2026-07 花錢踩過）**：同頁可能有多個票區代碼（`find_ticket_codes` 回 list），只買 `cached_code`，**其餘代碼的 `ticketPrice` 要明確歸零**，不能只 `dict(cached_payload)`（會多買到別區）。但 **`priceSize` 相反，要照抄頁面原值不要覆蓋**——那是 hidden input，實測 VIP 套票 / 一區多票種的場次全都是 `value="1"`，跟張數無關（2026-08-16 修正，之前送的是張數）。**fast path**：`form_cache` 命中時整發 form GET 跳過，直接 POST（見下方專節） |
| [tixcraftapi/order.py](tixcraftapi/order.py) | Step 5：`follow_order` 跟隨 redirect；`_poll_order_loop` 打 `/ticket/check` 等到 checkout；非預期落點回傳 URL 交 FSM |
| [tixcraftapi/finalize.py](tixcraftapi/finalize.py) | `open_chrome_with_session`：搶到後開乾淨 Chrome 注入 cookie（**只給 string 模式用**；userdata 模式走 `browser_login.inject_cookies_and_go`） |

**T-0 偵測（`poll_until_open`）**：同時 poll「GAME 頁」和「開賣前用 `data-key` 預先組好的 area 頁」（`__main__.prefetch_area_urls`）。**AREA 目標命中時那份 HTML 直接當 `ctx.area_html` 傳給 `select_area`，整發 area GET 省掉**（實測 T-0 那發 3~4 秒）；GAME 先命中就照舊。多目標會錯開相位（模擬：偵測延遲 0.11s → 0.01s）。`inflight_per_target` 預設 1 = **每個 URL 的請求頻率跟舊版一樣**，設 2 才會加倍 —— 實測拓元 eps 約 3 req/s 同一 URL 就開始 403，別亂調。

**連線就是延遲（2026-07-26 實測，別再破壞）**：curl_cffi 的 Session 連線池是 **thread-local**（`use_thread_local_curl=True`），新 thread = 新連線 = 重跑一次 TLS 握手。走 CliProxy 實測：重用連線 ~350ms、新建 750~3500ms。所以
- 並行請求**一律丟 `ctx.pool`（`WarmPool` 的常駐 worker）**，不要再 `with ThreadPoolExecutor(...)` 現開
- **form GET / POST 等主線請求留在主執行緒**，那條在倒數期間被 `make_main_thread_keepalive` 一直 ping 著（背景 keep-alive thread 暖不到主執行緒，這就是以前 T-0 第一發要 2.9 秒的原因）
- 診斷看這幾行：`[WARMUP] 第2發`（純 RTT 基準）、`[POOL]`（worker 連線）、`[KEEPALIVE] 主執行緒`、`[PREFETCH] GET=/OCR=`、`[PERF] form GET=/並行總=`

**票區代碼 & 跳過 form GET（2026-08-16 實測整串）**：`TicketForm[ticketPrice][NN]` 的 `NN` 是**票價層級**的 id，同價位的票區共用（劉若英場：藍202區3800 和 紅219區3800 都是 `03`）。
- **它只存在 ticket 頁的 HTML 裡，area 頁推不出來**。area 頁整頁 `TicketForm`/`ticketPrice`/`priceId` 出現 0 次，`<a>` 標籤只有 id 沒別的屬性。**ticket URL 最後那段不是代碼**（26_joji 有五個區尾段都是 `31`，代碼卻是 `13`/`04`/`05`/`03`/`03`；50 個區只用 10 種尾段值卻有 13+ 種票種）——[state.py](tixcraftapi/state.py) 註解寫的 `{price}` 是誤解
- **沒有任何 API 可以先問到**：前端唯一的 ajax 是 `/activity/search-suggest/`，猜測的 `/api/...` 全 301；用真 Chrome 錄 CDP 封包走一次 area→ticket，點擊那下**零 XHR**，154 個回應裡只有 ticket 頁那發 Document GET 帶代碼
- **代碼跨場次一致但不跨活動**：同活動不同場次相同（26_btskhbus 兩場 `03`~`08` 全對得上），**同場地不同活動完全不共用**（TICC 的 `code=04` 在 27_atc 是全票 2,600、在 26_khalid 是全票 6,700）
- **`_csrf` 可以不 GET 頁面自己算**（`session.csrf_from_cookie`）：Yii2 masked token，server 驗證時兩邊都 unmask 再比，cookie 那顆包在「64 字 HMAC + urlencode(PHP serialize)」裡。實測自算的 POST 回應跟正常流程 **byte 數完全相同**，亂造的則 301 踢回首頁
- 兩者合起來 → `Context.form_cache`（key = ticket_url）命中時**整發 form GET 省掉**。第一發被打回就丟快取退回正常流程（200 分不出是驗證碼錯還是快取過期，安全優先）。**T-0 第一次進場仍然要 GET 一次**，快取是給清票重試 / 同一區重進用的
- 表單總共只有五個欄位：`_csrf` / `TicketForm[ticketPrice][NN]` / `TicketForm[priceSize][NN]` / `TicketForm[verifyCode]` / `TicketForm[agree]`

**省時間只有一個方向：減少請求「發數」（2026-08-16 美東 VPS 實測）**
```
靜態 JS 128ms/3.4KB   驗證碼圖 265ms/3.5KB   search-suggest 335ms/157B
AREA 299ms/73KB       /activity 399ms/542KB  GAME 527ms/58KB
```
- **回應大小跟耗時完全無關**：只回 157 bytes 的 JSON API 要 335ms，542KB 的活動列表只要 399ms。
  `TTFB == total`（差 0.07ms）—— 頁面早就 gzip 過，傳輸時間是 0。**「換更小的 endpoint」省不到東西**
- 任何動態請求都是 **~300ms 起跳**（PHP + DB + eps 中間層的固定成本），靜態檔 128ms 是網路地板
- 所以每砍掉一發就是實打實的 300ms（本機經 proxy 更多，約 520ms）。三層優化實測：
  | | 本機 | 美東 VPS | 美東 + 快取 |
  |---|---|---|---|
  | GAME | 487ms | 545ms | **0**（cache.py） |
  | AREA | 568ms | 327ms | 573ms |
  | form GET | 599ms | 311ms | **0**（fast path） |
  | 合計 | 1654ms | 1182ms | **574ms** |
- **搬機房只值 11%**（1654→1472，網路省 218ms 但 GAME/AREA 的伺服器 render 兩邊一樣），
  真正有感的是砍發數。剩下的 AREA 那發砍不掉 —— 要即時票況
- 拓元的 TTFB 波動很大（同一個 AREA 頁量到 299~573ms），單次數字別當定論

**階段分解實測（[tools/bench_tixcraft_profile.py](tools/bench_tixcraft_profile.py)，2026-08-16 本機）**：
把一發請求拆成 DNS/TCP/TLS/伺服器/下載，確認「客戶端這邊已經沒有東西可以省」：
```
GAME 頁 第1發(冷)  772ms │ DNS 54  TCP 46  TLS 60 │ 伺服器 611 │ 下載  1 │ 58KB HTTP/2
GAME 頁 第4發(熱)  513ms │ DNS  0  TCP  0  TLS  0 │ 伺服器 499 │ 下載 12 │ 58KB HTTP/2
```
- **連線重用 / DNS / TLS / HTTP 版本（①②③④）全部沒有優化空間**：熱連線三段都是 0ms，
  協定已經是 HTTP/2。冷連線那 160ms 靠 `WarmPool` + keepalive already 解決
- **解析（⑤⑥）佔 0.12%**：57KB HTML 跑完所有 `parsing.*` 最慢的 `game_not_open` 只要
  0.608ms（其餘 0.03~0.17ms）。拓元回 HTML 不是 JSON，沒有反序列化成本
- **CPU（⑧）佔 0.0%**：一發 525ms 裡 CPU 時間量不到，100% 純等網路 —— context switch
  不可能是瓶頸，加 thread 也不會變快（只會多付新連線的 145ms）
- **⇒ 唯一的槓桿是「少發幾發」**（⑦）。這也是 cache.py 和 form fast path 的由來
- 工具用法：`python tools/bench_tixcraft_profile.py --profile <chrome profile 名>`。
  **一定要帶真 cookie 且讓瀏覽器先載入要量的那一頁** —— 只開首頁拿到的 cookie 打 GAME
  頁仍是 401（eps 挑戰按路徑跑），量到的會是 5.9KB 的挑戰頁而不是 58KB 的真頁面。
  底層要用 `Curl` 不能用 `requests.Session`（後者請求完會 `reset()`，`getinfo` 全歸零），
  而且要自己設 `CurlOpt.ACCEPT_ENCODING=b""` 才會自動解壓（否則下載時間和大小都是壓縮值）

**新增 / 改步驟時的耦合鐵律**：
- 步驟函式只收 `(session, url, 明確參數)`、回「落點 URL 或 None」；**不讀 config、不 import 彼此、不自己解讀 redirect 去向**（交給 `state.classify`）
- config 值由 [runner.py](tixcraftapi/runner.py) 的 handler 在 call-time 讀取後以參數注入；handler 層照舊 `import config` + `config.XXX`，**絕不要** `from config import X`、**絕不要**把 `config.X` 放 function default arg（import/def 時鎖死值，GUI override 會失效）
- 跨步驟共享狀態只走 `Context` 欄位，不准掛在 session 或其他物件上暗渡
- 新增「被踢去的頁面」：`state.py` 加 enum + classify pattern → `runner.py` 加 handler，三步完成
- 共用 `BASE` 從 `from tixcraftapi import BASE` 取；HTML/regex 解析一律放 [parsing.py](tixcraftapi/parsing.py)

## ticketplus_api/ 套件結構（遠大 TicketPlus，全 JSON API）

前台是 Vue SPA，**沒有任何 HTML 要解析**，全部走 JSON API。整條鏈路只有「登入」需要瀏覽器，
其餘（目錄、開賣偵測、送單）都是 curl_cffi 純封包。實測 RTT：票況 ~65ms、enqueue ~55ms。

**id 有兩種形式，最容易搞混的就這個**：網址 `/activity/<32 hex>` 跟 static S3 檔用「加密 id」，
config API 的 `/get` 用「明文 id」（`e000001451` / `s000002136`）。AES-128-CBC，key `ILOVEFETIXFETIX!`
iv `!@#$FETIXEVENTiv`（前端 bundle 模組 9263 硬寫的），見 [crypto.py](ticketplus_api/crypto.py)。
`ticketAreaId` / `productId` 在 S3 目錄裡本來就是明文，**主線流程不需要解密**。

| 檔案 | 職責 |
|------|------|
| [ticketplus_api/__init__.py](ticketplus_api/__init__.py) | 四組 API base URL 常數（CONFIG / QUEUE / TICKET / USER） |
| [ticketplus_api/crypto.py](ticketplus_api/crypto.py) | id 加解密（診斷用，主線用不到；`cryptography` 走 lazy import） |
| [ticketplus_api/session.py](ticketplus_api/session.py) | curl_cffi session、XHR headers、`extract_token`、暖機、`make_keepalive`（主執行緒續命 callback） |
| [ticketplus_api/catalog.py](ticketplus_api/catalog.py) | 唯讀 API：S3 靜態目錄（sessions/ticketAreas/products）+ 即時票況 `/get`、`get_session_info`（場次層）/ `get_event_info`（活動層，查 `isLottery`）；`InfoPoller` 併行偵測（見下）。**都不需要登入** |
| [ticketplus_api/parsing.py](ticketplus_api/parsing.py) | 純挑選邏輯（零 HTTP）：挑場次、票區優先序、可買判斷、`pick_target` |
| [ticketplus_api/reserve.py](ticketplus_api/reserve.py) | 送單：`enqueue`（排隊拿 uuid）→ `reserve`（換 orderId）。**唯一需要 token 的地方** |
| [ticketplus_api/browser_session.py](ticketplus_api/browser_session.py) | nodriver：登入抓 token、搶到後導向訂單頁。沒有 /login 路由（登入是 dialog），開活動頁等 `user` cookie 出現 |
| [ticketplus_api/__main__.py](ticketplus_api/__main__.py) | 串接：取 token → 建 plan → 倒數 → `poll_and_grab` → 訂單頁 + LINE 推播 |
| [ticketplus_api/js_click.py](ticketplus_api/js_click.py) | **JS 點擊模式**（`TP_JS_CLICK`，GUI「遠大JS點擊」）：nodriver 在官網購票頁點「更新票數」→ 展開票區 → 按加號 → 下一步，送單交給官網前端。購票頁結構寫在檔頭 |

**JS 點擊模式（2026-12-02）**：在 `build_plan` 之後、「啟動先換 token」之前分流 —— refresh_token 是輪替的，外面換一次瀏覽器那顆就作廢、點擊流程會被登出，所以這模式 token 全程交給官方前端自己續命。只吃 `COOKIE_SOURCE=userdata`。
- **送出去的還是同一組 enqueue / reserve**，排隊 10s 跟 121 照樣會遇到；偵測吃官網 CDN 快取（TTL ~1.5s）+ refresh 固定 500ms，比 API 模式慢
- 坑：**判斷可見不能用 `offsetParent`** —— `.float-btn`（更新票數）跟 `.v-dialog--active`（失敗對話框）都是 `position:fixed`，`offsetParent` 永遠 null，會看不到失敗訊息。用 `getClientRects().length`
- 坑：`.nextBtn` 3s 就出來、票種列表要 ~8s 才載完，要等 `.v-progress-circular` 消失才算就緒，不然會誤判「沒票」
- 坑：nodriver `evaluate` 回物件 / falsy 值不可靠，頁面端一律 `JSON.stringify` 再 `json.loads`
- 坑（2026-12-02 正式跑卡死）：**不要用 nodriver `tab.get()` 開頁** —— 它等 CDP 導航事件，連線卡住時永遠不回（頁面其實已經跳過去了）。改成 `location.assign` + 自己輪詢（每步都有超時），連續沒回應就 `browser.get(url, new_tab=True)` 換新分頁接手
- **每輪先掃全場有剩的再挑**（2026-12 使用者回報：原本照順序找第一個加號能按的，頁面一直顯示黃3H區有票、送出卻一直 121，連送 25 輪）：`_SCAN_JS` 直接讀官網選票元件（有 `tickets` 陣列 + `addCount` 方法那個 Vue 元件）的資料判斷誰有剩，條件照抄它加號的 disabled 判斷，用 productId 對應 plan；`_choose` 依 `AREA_AUTO_SELECT_MODE` 挑：隨機 = 有剩的裡面隨機、由上而下 / 由下而上 = 頁面位置、其餘照志願。送單被打回的票種冷卻 20s 先讓別區上
- 坑：**票種名稱要「最長前綴」比對** —— 同一區常有「全票」跟「全票+加購福利」，用 includes / startsWith 要買全票會點到加購那列（買錯票種）。plan 帶全場票區 / 票種名（含被排除的）給頁面比對
- 坑：**換目標前畫面上的張數一定要歸零**（加號按到一半失敗、下一步按不下去）—— 無劃位活動可以同時選多種票，不清掉會一起送出去多買。有殘留就整頁重載
- **登入也不能在外面換 token**（`open_and_login(refresh_outside=False)`）：官網前端換不換看的是它自己的 `expiredTime` cookie，我們在外面換完它不知道，下次拿作廢的 refresh_token 去換 → Refresh Failed → 登出。過期但有 refresh_token 就照收，進購票頁時前端自己會換
- 實測（真帳號 profile，只選張數不按下一步）：無劃位、有劃位（含跳過不存在的票區、展開面板）都選得到 2 張、下一步變可按。**分組座位（GroupSeat）、按下一步之後的排隊/成功/失敗對話框都還沒實測**

**登入態不是 session cookie**：是 JS 寫的 `user` cookie（非 httpOnly），內容 URL-encoded JSON
`{"access_token": "<JWT>"}`。前端每支 API 自己塞 `Authorization: Bearer`，所以**只要那串 token，
cookie 本身不用帶**。使用者說「找不到 cookie」通常是在看 Network 的 request cookie —— 要看
DevTools → Application → Cookies → `user`。`extract_token()` 吃整串 cookie / 只有 user 的值 / 純 JWT。

**開賣偵測（`catalog.InfoPoller`）**：`RETRY_INTERVAL` < 0.15 時自動改成**併行送**
（不等上一發回來，固定節奏丟），否則維持依序。差別是週期：依序 = **RTT + interval**
（東京實測 65+50 = 115ms，所以 `RETRY_INTERVAL=0.05` 只跑出 8.7 次/秒），併行 = interval
（實測 19.8 次/秒、盲區 47ms）。開賣後 `pipelined` 由 `_grab_loop` 關掉 —— 清票是 5s
一輪，併行只是多打對方。
- **worker 連線一定要在倒數期間建好**（`poller.keepalive()` 掛在 TimeWatcher 的 on_tick）。
  實測這個網域**每建一條新連線第一發要 ~2.1s**：DNS 只佔 29ms，換新 session、換新 thread、
  把 6 條錯開 80ms 送，量到的都是 2.1~2.2s，是連線本身的成本不是並發互卡。擺到 T-0 才建
  會整個吃掉 `lead_seconds=0.4`，**比不併行還糟**
- worker 數 = `ceil(0.3 / interval)` 上限 8（0.3 是 RTT 餘裕，T-0 塞車實測會噴到 127ms）。
  `_spawn()` 用 `threading.Barrier` 卡住是為了**逼 ThreadPoolExecutor 真的生出 N 條 thread**，
  不然它會重用先跑完的那條，剩下的到 T-0 才第一次跑
- log 由 `_PollLog` 節流（20 筆/秒印不完也拖慢主迴圈）：**狀態一變就立刻印**，
  沒變則每 0.5s 一筆摘要 —— 保住「看得到 pending 翻 onsale 那一瞬間」的原意
- **多開時總速率是 N 倍**：0.05s × 5 個 instance = 100 req/s。`catalog.py` 只實測過
  單 IP 12 req/s 不被擋，再往上沒驗證過，多開請自己乘回去或分 IP

**清票兩模式（`CLEAR_MODE`）**：分「嚴格」跟「寬鬆」，差別在**買不到首選時要不要退而求其次**。
- **嚴格** = 只買 `AREA_KEYWORD` 命中的票區，其餘一律不買（`rank_targets(strict=True)`
  直接把沒命中的丟掉，不當備胎）。沒填關鍵字會自動退回寬鬆並警告 —— 沒關鍵字的「嚴格」
  等於全部排除，只會整場空轉
- **寬鬆** = 命中的優先，但挑的是 `parsing.score_target()` 分數最高的：
  ```
  分數 = RANK_DECAY^名次 × count/(count + SUPPLY_HALF)      預設 0.85 / 4.0
         ↑想要程度（使用者排的志願）  ↑搶到機率（只能從剩餘張數推）
  ```
  機率用飽和曲線不用線性 —— 1 張變 8 張是天壤之別，50 張變 100 張沒差。
  實測：首選剩 1 張(0.20) 會讓給次選剩 30 張(0.75)，但第 6 志願剩 100 張(0.42) 搶不走
- **關鍵字全沒中時改用「目標價位」算期望值**（`desirability()` / `price_affinity()`）。
  使用者的習慣是**把價位打在關鍵字最後一順位**（`搖滾A;搖滾B;6800`），
  `target_price()` 自動認出來。這條很重要 —— 沒中的票區原本是照官方 `sortedIndex`
  排，名次衰減套在那個順序上等於**在跟使用者意圖無關的排序上加權**，而且價位剛好對
  但排第 50 的票區只有 `0.85^50 ≈ 0.0003`，等於永遠選不到。改成：沒中的一律先退到
  命中的後面當同一階（`RANK_DECAY^n_matched`），再由價位契合度連續拉開
  ```
  契合度：便宜 = price/target（線性折）；超價 = (target/price)^PRICE_OVER_PENALTY
  目標 6800 → 6500:0.96  3800:0.56  1800:0.26 ／ 8800:0.46  12000:0.18
  ```
  刻意不對稱（超價罰更重）：買貴了客人可能不認差額、變成自己吃掉，比坐差一點嚴重。
  **`PRICE_OVER_PENALTY=1.0` 就變成貴便宜一視同仁**。不是硬上限 —— 只剩超價的還是會買
- **價位認定有防呆**：只認純數字那組（`綠517`、`G05` 帶字母的不算），多組取最後一組，
  還會拿這場的真實票價區間健檢（`[min×0.5, max×2]`），離譜的數字當一般關鍵字用。
  實測 Vaundy（票價 800/2880/3880/4880/5880）打 `搖滾X;搖滾Y;5800` 關鍵字 0 命中，
  正確落在最接近的 5880（契合度 0.96）—— 子字串比對在這種「打的價位不完全等於任一區」
  的情況會整個沒中，這就是價位契合度要存在的理由
- **比較是全部攤平一起比，沒有分層** —— 所以同價位的票區必須自己破同分（`TIER_DECAY`，
  `_tier_ranks`）。少了這一項的話「藍1A~藍1E」價位契合度一模一樣、想要度也一模一樣，
  誰被選中就 100% 由張數決定，實測會挑到同價位裡**位置最差**的那一區。用 0.97 這種
  弱衰減而不是 `RANK_DECAY`，是因為場館把它們定成同一個價，本身就代表差不多，
  不該蓋過真實的張數差距（設 1.0 = 回到修之前、同價位純看張數）
- **同一票區底下的票種共用同一個名次**（`_area_ranks`），不然一區掛 3 個票種
  （全票/身障/陪同）就會白白把下一個票區推後 3 名
- **T-0 跟清票不需要分兩套邏輯**：T-0 時庫存都幾百幾千，機率分全部逼近 1.0 → 名次說了算，
  等於照志願走；清票時庫存剩個位數，機率分才拉開差距。`SUPPLY_HALF` 就是這個切換點
- **「要 poll 什麼」跟「要買什麼」是分開的**（`plan["poll_products"]` vs `plan["targets"]`）。
  嚴格清票會把候選縮到 1~2 個票區，而 `_fresh_params` 繞 CloudFront 快取靠的是
  **id 排列組合**，變體不足就繞不過、偵測慢約 1 秒 —— 剛好把併行偵測省下來的全賠回去。
  所以偵測一律打整場所有 id（反正本來就是一發查全部，多帶不用多送請求），只有下單才看
  targets。變體不足的警告因此掛在 `InfoPoller.__init__`，不在 `_fresh_params`
  （那支也會被開賣前的一次性檢查呼叫，擺那裡會變成假警報，還會因為 one-shot 旗標
  把真警告吃掉）

**登記抽選（`isLottery`）—— 開搶前一定要先看的旗標**：TicketPlus 有兩種活動，
一般搶票（先搶先贏）跟**登記抽選**（登記完隨機抽）。抽選那種**搶再快都沒用**，
官方公告原文「將根據登記訂單進行隨機抽選」。判斷方式（`catalog.get_event_info()`，
一發請求、不需登入、開賣前就查得到）：
```
GET {CONFIG_API}/get?eventId=<明文 eventId>   →  result.event.isLottery
  e000001417（AKASAKI 登記抽選）→ isLottery=True
  e000001329 / Vaundy（一般搶票）→ 根本沒這個欄位
```
- **不要拿 `lotteryDeadline` 判斷** —— 一般活動也有，那是付款期限，不是抽選旗標
- 前端是看 `campaign.isLottery` 切整套 UI（語系檔有 35 條 `_lottery`：立即登記 /
  排隊登記中 / 您的登記已完成），`campaign` 就是這支 API 回的東西
- `build_plan` 會警告但**照樣跑**（登記還是得登記），只是別為這種場次多開 IP 或調快間隔

**其他踩點**：
- **`consecutiveSeats` 永遠送 false，這不是選項**：官方 `enquene()` 是硬寫的
  `s.reserveSeats=!0, s.consecutiveSeats=!1, "1"===seatReserve && (s.finalizedSeats=!0)`。
  即時票況裡開賣後才出現的 `onlyConsecutive` **前端從頭到尾沒讀過**（全站 js 零命中），
  所以不用管它。結帳頁那個 `consecutiveSeats` 是拿到座位後**事後**檢查連不連號
  （`isConsecutive()`）好決定要不要跳「座位不相連」提示，跟送單參數無關
- **實名制的 `applicants`（身分證/姓名/國籍）不在 reserve 裡**：是拿到 orderId 之後在
  結帳頁填的（`session.applicants.properties.*` 驅動表單）。所以我們送單不用帶，
  但要提醒客人**15 分鐘內**得填完，實名制場次尤其花時間
- **enqueue 回 137 但沒給 `waitSecond` 時不能放棄**：官方 `enquene()` 自己只認
  `n.waitSecond`，給不出秒數就轉 `errorHandler`，那裡的 137 分支是
  `1e3 * (e.waitSecond || this.defaultWaitSec)`、`defaultWaitSec: 15` —— 也就是官方
  會繼續排。已對齊（`reserve.enqueue(default_wait=15)`）
- **enqueue 的 timeout 不能短（`reserve.ENQUEUE_TIMEOUT=20`）**：曾改成 5s（以為 5s 沒回就是斷線），2026-12-09 熱門場實測T-0 後該拿 uuid 那發要 5s 以上才回，被自己砍掉重送 5 次、拖 25s 回來已 121 售完。**10s 是遠大排隊撈一批處理的週期**（137 的 waitSecond），該發 uuid 那發可能要等到下一批才回，timeout 必須大於一個週期 —— **不要改到 10s 以下**。官網 enqueue timeout = 10s，逾時當成 `{137, localCheck, waitSecond:15}` 繼續排（bundle `f00f` 模組）；reserve 不設 timeout
- **排隊沒有「順序 / 位置 / 剩幾人」這種東西**：全站 js 對 `queuePosition` / `rank` /
  `estimate` 零命中，官方自己也看不到，所以任何「查排隊名次」的想法都不用試
- **`localCheck` = 伺服器叫前端自己重查票況再決定要不要繼續排**（不是錯誤）。官方收到
  它會 `isRefresh=true` → `refreshTicket()` → 重打票況，票沒了就自產 errCode 121。
  **但 121 伺服器也會回**（2026-11-19 清票實測，enqueue 跟 reserve 都會）：排到 uuid 後 reserve 回 121、
  或等完 137 的 10 秒再 enqueue 回 121 —— 都是「排隊那 10 秒內這個票種被買走了」。照售完處理換下一區即可
  我們的做法是直接重排一次，等價
- **網路上流傳的「honeypot sessionId」是誤判**：bouob/tickets_hunter 硬寫
  `c18900a1d5f295218fe60b982d7ece96` 說遠大會對被抓到的 bot 回假資料。實查
  = `s000001729`，saleStart 2026-05-13 / `exposeEnd` 2026-06-01 / status `soldout`
  的**真實過期活動**，只是不在 sitemap 裡了。對方的 date fallback 撿到殘留場次而已，
  **不用為此做任何防禦**
- **兩種活動，票種掛的位置完全不同**（2026-07-29 踩過，無劃位的活動被誤判成沒票）：
  `session.ticketArea=True` → ticketAreas.json 有內容、票種帶 `ticketAreaId`，關鍵字比對票區名；
  `session.ticketArea=False` → **ticketAreas.json 是空陣列**、票種身上沒有 `ticketAreaId` 欄位，
  關鍵字直接比對票種名。統一走 `parsing.rank_targets()` 產出扁平的 `[(票區 or None, 票種)]`，
  **不要再假設「票種一定掛在票區底下」**
- 多場次活動的 products.json 是**所有場次混在一起**的，一定要先用 `sessionId` 篩過再排優先序
- 即時票況裡 ticketArea 的 id 欄位叫 `id`，**不是** S3 目錄的 `ticketAreaId`（`index_infos` 處理掉了）
- 「售完」判斷要看旗標：`productLimit` / `ticketAreaLimit` 為 false 時 `count=0` **不代表售完**（不限量）
- `finalizedSeats=True` = 系統配位（前端 `seatReserve` 預設值），拿到 orderId 座位就定了直接進結帳；設 False 會多一頁自己點位子，搶票沒意義
- token 失效官方回 **HTTP 200 + errCode 103**，不是 401 —— 這種錯要標 `fatal` 直接中止，不然 poll 迴圈會對每個票區空打（見 `reserve.AUTH_ERR_CODES`）
- **access_token 只有 60 分鐘壽命**（JWT `exp`-`iat`）。手貼 COOKIE 模式要臨開賣前才貼，不然等倒數的時候就過期了；長時間掛機一律用 `COOKIE_SOURCE="userdata"`。**但 userdata 模式不等於自動安全**：profile 裡的 `user` cookie 上次登入留下來就一直在，2026-08-06 正式搶票就是這樣掛的 —— 「登入」只花 1 毫秒（直接讀到舊 cookie），一路跑到 T-0 才被 errCode 103 打回。現在 `session.token_remaining()` 會解 JWT 的 `exp`，`open_and_login()` 拒收剩餘壽命 < 120s 的 token，開搶前也會再檢查一次（快過期才回瀏覽器重讀，健康就完全不動）。**過期了會自動換發，不用重登**：`user` cookie 裡除了 `access_token` 還有一顆 `refresh_token`，官方前端自己就在用（token 剩不到 5 分鐘就先換一張再繼續）。`session.refresh_access_token()` 照著做 —— `POST {USER_API}/refreshToken`、空 body、**Authorization 帶的是 refresh_token 不是 access_token**，回 `{"errCode":"00","userInfo":{access_token, refresh_token}}`。**refresh_token 是輪替的**，所以換完一定要用 `browser_session.write_user_cookie()`（走 CDP，才保得住 domain/path）寫回瀏覽器，不然瀏覽器手上那顆作廢、搶到票跳結帳頁時會被登出，客人付不了款。只有連 refresh_token 都過期才需要手動重登（那時畫面通常還顯示已登入，要先登出再登入）
- enqueue 常見 **errCode 137 + waitSecond** = 排隊中、叫你等 N 秒（實測 10s），照做就好，硬打不會比較快。2026-07-29 實測全鏈路：enqueue 105ms → 等 10s → enqueue 83ms 拿 uuid → reserve 2138ms 拿 orderId（reserve 慢是伺服器端在配位寫訂單，壓不下來）
- **TicketPlus 一律回 HTTP 200，成敗全看 errCode**，不要看 status code。完整對照表在
  `reserve.ERR_MESSAGES`（官方沒文件，是拿前端 `errorHandler` 的分支 × `/assets/lang/tw.json`
  的訊息湊出來的）。特別注意 **999 不是伺服器回的** —— 是前端 axios `.catch()` 自己捏的碼，
  代表網路/HTTP 層掛了，該重試不該當成沒票。121 前端會自產、**伺服器也會回**（見上面 localCheck 那條）
- 搶到後票只保留 **15 分鐘**（實測有活動設 10 分鐘，以 reserve 回應的 `expiryTimestamp` 為準），逾時自動釋放；要主動放掉打 `POST ticket/api/v1/release` `{orderId, culturePointInfo:{}}`
- **專屬代碼 / 序號**（`PRESALE_CODE` → `payload.serialNumber`，enqueue 跟 reserve 都要帶）：
  欄位只在 `hasSerial && transactionValidType` 都成立時渲染 —— 票種的 `serialKey` 非空
  **且** `session.transactionValidType` 非空（它的值就是那個 serialKey，例如 `sk00000433`）。
  說明文字在 `session.SNDescription[serialKey][語系]`。填錯回 **124**、已被用過回 **125**，
  兩者都標 fatal（重試無用）；`build_plan` 會在開賣前先查 `serialKey` 預警。
  **掃站實測（2026-08-08，全站 95 場 / 155 場次 / 1778 票種）：13 個場次開了
  `transactionValidType`，其中 12 個是周邊加購**（VIP PASS / 手燈 / 特典，價格 0~1800，
  文案寫「加購序號」「預購序號」），序號是用來證明「你是有票的人」防黃牛掃周邊的。
  **但第 13 個是真的門票**：NCT WISH 2ND ANNIVERSARY FANMEETING（`s000002171`，
  `sk00000466`，全票 $6200，2026-08-10 11:00 開賣）—— 所以**「搶門票不會用到會員碼」
  已經不成立**，遇到新活動一律讓 bot 自己檢查，不要憑印象假設。
  掃描方法（要重查時照跑）：`mainEvents.json` → 每場 `sessions.json` → `crypto.decrypt_id`
  轉明文 → 分批打 `/get?sessionId=…` 看 `transactionValidType`。全程不需要登入。
  另外前端有「問答題模式」（票種帶 `hint` → 欄位變答案欄）但 1746 個票種裡 `hint` 全是空的，
  等於沒人在用，別為它花時間
- **序號驗證的實測行為**（2026-08-08 拿真帳號對三種情況打過）：
  1. 有 serialKey 的票種 + 亂填序號 → **enqueue 就擋**（不是 reserve），
     `errCode 124 / errMsg "Serial number not found"`，RTT **2246ms**（一般 66ms，
     它真的去查了序號庫）
  2. 有 serialKey 的票種 + **完全不帶** serialNumber → **不擋**，照樣回 137 進排隊 ——
     驗證只在「有給」的時候才做，所以沒填會白排完一輪隊才失敗，`build_plan` 的開賣前預警
     就是為了這個
  3. 一般票種硬塞 serialNumber → **完全無視**，不報錯 ⇒ `PRESALE_CODE` 填了不該填的場次無害
- **偵測要看兩個信號，只看票種層會漏**（2026-08-08 用 NCT WISH 抓到）：場次層
  `transactionValidType` 主辦一設定就有，票種層 `serialKey` 常常晚好幾天才補上 ——
  那場開賣前 2 天場次層已是 `sk00000466`、71 個票種的 `serialKey` 卻全是 `null`，
  `SNDescription` 也還沒填。`_warn_if_serial_required()` 因此兩個都查（`catalog.get_session_info()`
  查場次層，要傳**明文** sessionId，用 `crypto.decrypt_id()` 轉）
- **reserve 成功回應的欄位**（實測，`summarize()` 靠這些組摘要）：
  頂層 `orderId` / `total` / **`remainSecond`**（伺服器直接給剩餘秒數，比自己拿
  expiryTimestamp 減本機時鐘準）/ `welfareFee` / `finalizedSeats` / `hash` / `products[]`；
  `products[]` 有 `ticketAreaName` / `singleTicketPrice` / `expiryTimestamp` / `status` / `seats[]`；
  `seats[]` 是 `ticketAreaName` / `row` / `column` / `seatId` / `area`。
  **座位標籤用 `ticketAreaName`+`row`+`column`，不要用 `area`** —— 那是主辦匯座位圖留下的
  內部名稱，實測看過整區叫「工作表1」（Excel 分頁名）
- **圖形驗證碼**：errCode **135**（驗證失敗）/ **136**（已過期）代表這場有 captcha（`api/captcha/api/v1/generate`，另有 reCAPTCHA sitekey 在 bundle 裡）。本 bot **未實作**，遇到只能中止 —— 目前實測的活動都沒觸發
- 送單成功後**直接導結帳確認頁**（`browser_session.checkout_url`）：有劃位 → `/confirmSeat/<加密eventId>/<加密sessionId>`（ConfirmSt），無劃位 → `/confirm/…`（Order2），跟前端 `nextStep` 自己的路由判斷一致。這兩頁 `init()` 會先打 `getUserCurrentReservedOrder`，有保留中的訂單就 `setReservedData()` 純從伺服器重建（**不依賴搶票當下的前端狀態**），沒訂單才自己退回 Order1 —— 所以直接跳是安全的，不用先繞 Order1

## ibon_api/ 套件結構（ibon 售票，兩個網域兩套系統）

**ibon 是唯一「偵測跟送單不在同一個網域」的平台**，而且那兩個網域的性格完全相反：

| 網域 | 是什麼 | 耐不耐打 |
|------|--------|----------|
| `ticket.ibon.com.tw` | Angular SPA + JSON API | **很耐打**（0.3s 一發連續幾百發都 200） |
| `orders.ibon.com.tw` | **UTK02 ASP.NET**（跟寬宏同一套售票軟體） | **有自家 WAF，會依 IP 近期流量機率性擋** |

活動走哪一條由 `GetGameInfoList` 的 **`Rush`** 決定，實測 507 個場次裡 **506 個是 `Rush=0`**
（走 orders UTK02），只有 1 個 `Rush=1`（留在 Angular，前端自己 AES 加密訂單直送購物車）。
兩條都做了，主力是前者。

| 檔案 | 職責 |
|------|------|
| [ibon_api/__init__.py](ibon_api/__init__.py) | 常數 + **踩點全集**（兩個網域怎麼分工、WAF、登入、開賣前拿不到場次代碼的限制） |
| [ibon_api/session.py](ibon_api/session.py) | curl_cffi session、`extract_ibonqware`（整串 cookie / 只有這顆 / 只有值都吃）、三種 header、`check_login`、keepalive |
| [ibon_api/catalog.py](ibon_api/catalog.py) | `ticket.ibon.com.tw` 的 JSON API（活動 / 場次 / Rush 票區 / GetIV）+ `GamePoller` 開賣偵測 |
| [ibon_api/parsing.py](ibon_api/parsing.py) | 純函式：票區頁 inline `jsonData`、張數頁 DataGrid、選位頁 `var data`、WAF 頁判斷、關鍵字選區 |
| [ibon_api/reserve.py](ibon_api/reserve.py) | 三種送單：`buy_quantity`（ASP.NET postback）/ `buy_seats`（UTK0205 ajax）/ `buy_rush`（AES 直送購物車） |
| [ibon_api/crypto.py](ibon_api/crypto.py) | Rush 模式的 AES-256-CBC（key 硬寫在前端 bundle，IV 由 `GetIV` 當場給） |
| [ibon_api/cache.py](ibon_api/cache.py) | 存上次學到的 `PERFORMANCE_ID`（`profiles/acc_N/ibon_cache.json`），下次冷啟動省一發偵測 |
| [ibon_api/browser_session.py](ibon_api/browser_session.py) | **選配**：nodriver 登入抓 cookie、搶到後開購物車。主線完全不用它 |
| [ibon_api/__main__.py](ibon_api/__main__.py) | 串接 + 清票迴圈 |

跟 [scanner/ibon.py](scanner/ibon.py) 是**不同的東西、不要合併**：scanner 是「全站有哪些活動
要開賣」的掃描器（只打 `GetIndexData` / `GetDetailData`，免登入、走 requests），
`ibon_api/` 是「這一場怎麼搶到手」的引擎。兩邊都會碰 `ticket.ibon.com.tw` 的 API，
但用途、節奏、依賴（curl_cffi vs requests）都不一樣。

**登入只要 `ibonqware` 一顆（2026-09-21 實測）**：domain `.ibon.com.tw`，兩個網域共用。
只帶這一顆、**連 `cf_clearance` 都不帶**，orders 照樣認得出會員、`GetIV` 照樣給得出 `User_id`。
所以 ibon 的主要模式是 `COOKIE_SOURCE="string"` 直接貼 cookie，`"userdata"` 只是替代方案
（登入本身走 OPENPOINT SSO，bot 不碰）。cookie 過期時 HTTP 還是 200、只是 `User_id` 變空
—— **要看內容不能看狀態碼**，`session.check_login()` 就是幹這個的。

**開賣前拿不到 `PERFORMANCE_ID`，這是設計上的硬限制**：`GetGameInfoList` 在 `CanBuy=false`
時 `Href` 回 null，而 `Href` 是全站唯一吐 `PERFORMANCE_ID` 的地方 —— `GetDetailData` /
`GetSeoData` / `GetOtherData` 都沒有，舊的選日期頁 `UTK0201_.aspx?PRODUCT_ID=…` **已經 404**
（ibon 把它搬到 Angular 了，這點跟寬宏不一樣）。所以：
- 開賣偵測 = poll `GetGameInfoList` 等 `Href` 冒出來（500B / ~70ms，超輕）
- 學到之後寫進 `cache.py`，下次冷啟動直接打票區頁
- `GetDetailData` 的 **`ActivityCode` 就是 `PRODUCT_ID`**（三個活動都對得上），開賣前也拿得到，
  可以用來確認代碼填對了
- 附帶好處：`GetGameInfoList` 每筆都帶 **`NowDT`（伺服器時間，精度 0.1µs）**，對時比 HTTP
  `Date` header（只有秒）準得多

**WAF：`orders` 會依 IP 近期流量機率性拒絕（HTTP 403 + 6.3KB「連線安全檢查」頁）**。
2026-09-21 從家用 IP 量到的曲線：
```
IP 乾淨時          1.5 req/s 連打 25 發 → 25/25 都 200
累積打到 ~70 發後   拒絕率跳到 ~50% 並卡住
降到 30s 一發       連跑 20 分鐘 40 發，403 佔 50%（前半 45% / 後半 55%）—— 看不到回復趨勢
```
- **換 impersonate 指紋沒用**（chrome124/131/136/142/145/146、safari184、firefox135 全試過）
- **重用 session 帶著 `__cf_bm` / `_cfuvid` 也沒用**
- 同一時間 `ticket.ibon.com.tw` 的 API 完全不受影響
⇒ 所以節奏常數分兩套（[__main__.py](ibon_api/__main__.py) 開頭）：`DETECT_INTERVAL=0.3`（API）
vs `AREA_POLL_INTERVAL=1.0`（orders）。403 當「立刻重試」不是「被封鎖」——
`_get_page` 會先原地快速重試 2 次（0.4s），還是不行才丟回主迴圈等 `WAF_COOLDOWN`。
**絕對不要拿 orders 當輪詢目標**，倒數期間的 keepalive 也打 API 不打 orders。
**正式開搶前也不要用同一個 IP 對 orders 做大量測試** —— 半小時前的乾跑會讓你帶著
50% 拒絕率進 T-0；要試就開 proxy 或換機器。多開時同理：N 個 instance 共用一個
出口 IP 就是 N 倍流量。

**一般模式的三頁（跟寬宏同構，但渲染方式不同）**：
- `UTK0201_000` 選票區：票區**不是 server render 的表格**，是 inline 的
  `const jsonData = '[…]'` 給 JS 畫。`AMOUNT` 是字串：數字（精確剩餘）/ `熱賣中`（多到不講）/
  `已售完`；**權威判斷看 `BACKGROUND_COLOR == "disabled"`**，不要只看 `AMOUNT` 的字
- 點下去進哪一頁，逐字照 inline 的 `Send()` 判斷（`parsing.next_page_kind`）：
  `chooseType=2` + 勾自行選位 → `UTK0205_`，否則 → `UTK0201_001`（電腦配位）；
  `SHOW_PLACE_MAP` 不含 `<PERFORMANCE_ID>*` → 不劃位的 `UTK0202_`
- `UTK0201_001`（電腦配位）/ `UTK0202_`（不劃位）**同構**：hidden `H_AMOUNT` 才是精確剩餘、
  DataGrid 每列一個 `AMOUNT_DDL`，送出是標準 ASP.NET postback。
  **「下一步」的 `__EVENTTARGET` 兩頁名字不一樣**（`…$A2` vs `…$AddShopingCart2`），
  所以是從「btn-block 那顆的 `__doPostBack`」抓出來的，不要硬寫
- `UTK0205_`（自行選位）：座位在 inline `var data = [{row, seats:[[idname,狀態,名稱,顯示字]]}]`，
  狀態 **1 = 空位**（0=走道 / 2=已售出 / 3=已被選 / 4=已加入訂單）。送單封包逐字照
  `addShoppingCart()`，**頁面上不存在的 hidden 欄位要送字面的 `undefined`**
  （jQuery `$(...).val()` 對空集合回 undefined，真瀏覽器送出去就是 `LOGIN_ID=undefined`）

**Rush 模式（Angular）**：`GetBuyData`（埋點，回應沒用）→ `GetIV` → 把訂單物件
`JSON.stringify` 後 AES-256-CBC 加密 → 直接 GET
`UTK0206_0.aspx?User_id=…&Buy_DateTime=…&EncryptData=…`。**沒有「送單 API」**，
購物車頁自己解密建單。key `Q32R68GZIY32WN222W984F9YP625N53Z` 硬寫在 bundle 的
`environment` 物件裡；`/Vaildate` 寫的那顆驗證 cookie 用固定 IV `2999120110219992`，
**但那顆只有前端自己在讀，伺服器不看**，我們直送購物車用不到。

**沒有驗證碼，但有預留**：UTK0205 / UTK0201_001 都有 `GOOGLEV3_TOKEN` 欄位，
實測的活動**都沒載 reCAPTCHA 腳本**（全站 `grecaptcha` 零命中），送空的就過。
`parsing.needs_recaptcha()` 看的是有沒有載腳本 —— 不能拿欄位存在與否當判準。
真的有活動打開它時 bot 送不出去，會標成 fatal 直接停，只能退回瀏覽器。
**也沒有圖形驗證碼**（跟寬宏的 `pic.aspx` 不一樣）。

**Queue-it**：首頁有載 `static.queue-it.net`，`GetGameInfoList` 也有 `PreQueue` 旗標，
但 **orders 那三頁完全沒有 queue 相關程式碼**，實測 `PreQueue=1` 的活動照樣直接打得進去。
別當保證 —— 改成伺服器端擋（Queue-it KnownUser）就會整組失效。

**前端那個 `getMD5Token4Buyer()` + `appendToIbonqwareCookie()` 是死程式碼**：
看起來像送單防護（往 cookie 補 `&datetime=&checksum=`），實際整包 bundle（main + scripts）
**零呼叫點**。不用實作，也不要因為看到它就以為送單少帶東西。

## Cookie 來源（兩種）

- `config.COOKIE_SOURCE = "string"` → 直接用 `config.COOKIE` 字串（**ibon 建議用這個**：它只要 `ibonqware` 一顆，不用開瀏覽器）
- `config.COOKIE_SOURCE = "userdata"` → bot 用 `config.CHROME_USER_DATA_DIR` 的 Chrome profile 開瀏覽器自己抓 cookie（[browser_login.py](browser_login.py)）；搶到票後 cookie 灌回同一視窗跳結帳頁。**啟用 proxy 時 Chrome 也走同一 proxy**（經 [proxy_bridge.py](tixcraftapi/proxy_bridge.py) 起 localhost forwarder 補 auth header），全程同 IP 避免風控。proxy_url 為空時 Chrome 直連、bridge 不啟動，不影響本機效能
- `create_profile.py --name 帳號名 [--platform tixcraft|kktix|ticketplus|kham|ibon]` 建立 `chrome_profiles/<平台>/<帳號名>/` 專用 profile（一帳號一資料夾，cookie jar 隔離）。**預設每執行一次就換一個 proxy 出口 IP**（sid 加亂數尾巴），卡 reCAPTCHA 就原指令重跑換 IP；`--fixed-ip` 才固定同 name 同 IP。啟動時會打 ipify 印出本次出口 IP。**坑（2026-07-26 實測）：CliProxy 的 sid 只能英數，不能有連字號** —— 帳號字串 `-region-TW-sid-{sid}-t-90` 是用 `-` 分隔 key/value，sid 裡有 `-` 會靜默退回帳號預設 IP（看起來換了其實沒換，舊的 `p-{name}` 就是這樣壞的）。**坑（2026-07 實測）**：有帶 proxy 時先開平台首頁（`PLATFORM_HOME`）暖機、別直衝登入頁——剛換的 proxy IP 直攻 FB/Google OAuth 容易卡 reCAPTCHA（是 proxy IP 風評問題非 bot 偵測，暖機能降低但不保證，本質是對方風控）。**拓元 FB 自動填帳密**（`--user-id`，GUI 客人卡片建 profile 時自動帶）：客人表單登入方式是 fb 且有帳密，就多開 `--remote-debugging-port`、[fb_login.py](fb_login.py) 用 Selenium `debugger_address` 接管那個一般 Chrome 填 FB 帳密送出，停在批准 / 授權畫面交給人（實測 `navigator.webdriver` 仍是 false；只送一次、密碼錯不重試；做完只停 chromedriver 不關 Chrome）。帳密現抓 Worker 表單（[customer_form.py](customer_form.py)），不落地

## Config 串接規則（非常重要）

GUI 每個 instance 把設定寫到 `profiles/acc_{id}/config.json`，Python 端用 `--config` 在啟動時透過 `load_config_override()` 以 `setattr(config, key, val)` 動態蓋掉 [config.py](config.py) 的模組變數。

**所以所有 Python 檔案都必須用 `import config` + `config.XXX`，絕不用 `from config import XXX`**（後者會在 override 前就抓成本地變數，GUI 設定失效）。

GUI 寫出的 JSON key 必須和 config.py 變數名一字不差：
`PLATFORM`, `COOKIE`, `COOKIE_SOURCE`, `CHROME_USER_DATA_DIR`, `ACTIVITY_SLUG`,
`TICKET_AMOUNT`, `AREA_KEYWORD`, `AREA_AUTO_SELECT_MODE`, `EXCLUDE_AREA_KEYWORD`, `CLEAR_MODE`,
`DATE_KEYWORD`, `PRESALE_CODE`, `TARGET_START_TIME`, `ENABLE_TIME_WATCHER`,
`TIME_WATCH_URL`, `ENABLE_PROXY_POOL`, `LINE_USER_ID`, `TICKET_FEE`。

新增任何 config 欄位時，要同時改：
1. [config.py](config.py) — 加預設值
2. [webgui/server.py](webgui/server.py) `InstanceConfig` model 加欄位（純前端欄位如 `run_mode`、`chrome_profile` 也放這，在 `save_config()` 轉成真正的 config key）
3. [webgui/static/index.html](webgui/static/index.html) `card-template` 加對應 UI 元素
4. [webgui/static/app.js](webgui/static/app.js) `renderCard()` bind、`readCardConfig()` 回傳該欄位

## LINE（LineBot/ 本機推播 + LineBotWorker/ 雲端客服 bot）

搶到票推播（本機 Python）和客服選單（雲端 Cloudflare Workers）是兩個獨立系統，分開部署：

- [LineBot/line_push.py](LineBot/line_push.py)：單向 push（不需 webhook / 公網），token / 匯款資訊在 config.py 的 LINE 區塊。`notify_grabbed()` 由 [runner.py](tixcraftapi/runner.py) 在 TERMINAL_OK 時呼叫（跟 `alerts.play_checkout` 同位置）。**推播失敗只 print 不 raise**（票已到手，不能影響開結帳頁）。訊息提醒客人匯款備註填本名方便對帳
  - `notify_checkout_from_driver(user_id, driver)`：搶到票後截結帳頁推給客人證明。`_capture_confirmation_area()` 用文字錨點（「購票會員聯絡資訊」→「我同意本節目規則」按鈕）定位、拉寬到 1280 捲動後一次截完；抓不到錨點退回捲到最底。呼叫點在 [__main__.py](tixcraftapi/__main__.py)（userdata）和 [finalize.py](tixcraftapi/finalize.py)（string）。LINE 圖片訊息要公開 HTTPS 網址，借 LineBotWorker 的 `/api/screenshot` + `/img/:id` 當臨時圖床（1 小時失效）
  - **坑（2026-07）：先截圖、後 `minimize_window()`**。Chrome 對真正最小化的視窗停止渲染，截圖會被迫還原（CDP 硬截甚至卡死）；開在螢幕外雖能截但難找回。順序才是關鍵，minimize 不影響已拍好的截圖
- **個人使用（GitHub 上的使用者）推給自己**：`config.LINE_SELF_USER_ID` 有填 → `/api/customers` 最前面多一個「自己」（沒部署 Worker 也有），`notify_grabbed` 發現目標是自己就改發簡短版（不含匯款 / 搶票費）。各平台呼叫點不用動
- [LineBot/setup_richmenu.py](LineBot/setup_richmenu.py)：**一次性帳號設定**（`python -m LineBot.setup_richmenu`），Pillow 產生底部選單圖上傳 LINE，按鈕 `type=message` 送出文字跟客人手打一樣，直接吃 Worker 現有關鍵字比對。改文案/顏色就改這支重跑
- [LineBotWorker/](LineBotWorker/)：客服選單 + 搶票登記（**對客人全程不能透露是 bot**），**跑在 Cloudflare Workers（`wrangler deploy`），非本機 process**。沒有「專員」了（2026-12 拔掉）：「搶票」→ 回一張填寫表單（登入方式 / 帳密 / 價位 / 張數 / 日期 / 清票隨機 / 備註），客人貼回帶「帳號」「密碼」的整段 → 用 LINE 暱稱（舊資料有本名就沿用）+「演唱會日期 活動網址」upsert 進 D1 `customers`（表單其餘欄位存 `form` JSON 欄）、push 通知 `OWNER_LINE_USER_ID`。帳密也存在 `form` 裡（給「建立 Profile」分頁的登入卡片用，`/api/customers` 有 ADMIN_KEY 擋；推播不帶帳密）。GUI 卡片「貼表單」按鈕 = 從 D1 客人清單挑一位（只列有 `form` 的、可搜尋），點了就帶入並把 LINE 通知設成他；「客人」下拉選了有 `form` 的客人也會問要不要帶入（`app.js` `applyCustomerForm`：網址 → 平台 + slug、張數、關鍵字、日期、會員碼→PRESALE_CODE、清票隨機 是/否→寬鬆/嚴格）。其餘訊息 bot 一律不回（留給真人在官方帳號回，不然選單洗版），選單只在加好友時發。**對話進度存 D1 `pending` 表，不能用記憶體字典**（Workers 無狀態、跨請求不保證同節點）
  - schema 見 [schema.sql](LineBotWorker/schema.sql)；`wrangler secret put` 設 `LINE_CHANNEL_ACCESS_TOKEN` / `LINE_CHANNEL_SECRET` / `ADMIN_KEY` / `OWNER_LINE_USER_ID`
  - webgui 不存本機客人 DB，`/api/customers` 全是 proxy，帶 `config.LINE_WORKER_ADMIN_KEY` 打 Worker（要跟 Worker 的 `ADMIN_KEY` 一致）。`config.LINE_WORKER_URL` 沒填時客人下拉照常開、只是空的
  - GUI topbar「客人管理」面板增刪；卡片「客人」下拉選 userId 存進 `LINE_USER_ID`（選 (不推播) = 空字串）；`TICKET_FEE` 每人不同、卡片填

## scanner/ 開賣掃描器（唯讀看板，跟搶票流程完全分開）

查「哪些演唱會即將開賣 / 開賣中」用的，**四平台、全部不需要登入、不碰 config、不送單**（拓元開賣時間要在背景開一次瀏覽器過 eps，見下）。
CLI `python -m scanner`，網頁 `python -m scanner.web` 或雙擊根目錄 `scanner.bat`（127.0.0.1:**7870**，啟動後自動開瀏覽器，`--no-browser` 不開；跟 webgui 的 7860 分開跑）。

- 資料來源：遠大 `mainEvents.json` + `/get?eventId=`（時間精確到分、附 isLottery）／
  KKTIX `events.json?page=N` + `/g/events/{slug}/base_info`（**開賣時間在票種 `start_at`，UTC 要 +8**）／
  ibon `api/ActivityInfo/GetIndexData` + `GetDetailData`（**`ActivityTicketSDate` 才是開賣時間，`ActivitySDate` 是演出日**）
- **拓元開賣時間要過 eps 挑戰，但不用登入**（2026-11-19 實測）：`/activity` 列表頁沒有開賣時間；`detail` 頁有，但被 eps 401 JS 挑戰擋。
  真瀏覽器跑完挑戰就發 `eps_sid`，**跟登入無關**，拿它給 curl_cffi 就能打任意 detail 頁。
  [scanner/tixcraft_detail.py](scanner/tixcraft_detail.py) 每次開**用完即刪的空白暫存 profile**，不碰任何搶票帳號。
  **背景執行**：純 `--headless=new` 會被認出來（UA 帶 `HeadlessChrome`，畫面是封鎖頁）；把 UA 改回 `Chrome` 就過，
  不行再退「視窗開在螢幕外」。封鎖頁也夠大，`looks_eps()` 判不出來，所以**抽完一律拿 curl 實打一發驗證**。
  cookie 存 `scanner/.eps_cookie.txt` 跨 process 重用（gitignore、不進朋友版），第一發就被擋才重過挑戰。
  **eps 擋的是「這個 IP 短時間打了多少 detail」，不是 cookie**（實測：並行 4 條線打 62 頁會被擋；改一秒一發後
  單輪打到第 20~24 頁一樣被擋，當場換新 cookie 也被擋，冷卻 5~8 分鐘恢復）。所以只補 40 場
  （`tixcraft.DETAIL_LIMIT`，「最新開賣」→「近期演出」→其餘），**每輪最多打 15 頁**（`_PER_RUN`），
  其餘靠開賣時間自己的快取 `scanner/.tixcraft_sched.json` 一輪輪接力（**不吃 refresh**，不然每輪只剩 15 場有時間）。
  中途被擋就停，不換 cookie。
  這個 IP 通常也是搶票用的，別拿它狂測
- 快取 [scanner/cache.py](scanner/cache.py) 分兩層 TTL：詳情 6 小時（開賣時間幾乎不變）、清單 30 分鐘。
  冷掃 ~16s、命中 ~0.4s。網頁「重新整理」= 跳過快取整包重抓
- 收集 / 過濾 / 分桶都在 [scanner/service.py](scanner/service.py)，CLI 和網頁共用，不要各寫一份
- **雲端看板（自己人用，手機看）**：[ScannerWorker/](ScannerWorker/) 是獨立的 Cloudflare Worker，**跟客人的 LineBotWorker 分開**。
  本機 `python -m scanner.publish`（Windows 工作排程每 30 分鐘、pythonw 不跳視窗、輸出寫 `scanner/publish.log`）
  掃完 POST 上去存 KV，手機開 `<SCANNER_WORKER_URL>/?k=<SCANNER_VIEW_KEY>`。**掃描不能搬上 Worker**（拓元要真瀏覽器過 eps）。
  上傳的是不篩天數 / 類型的完整一份（每筆帶 `concert` 旗標），篩選全在頁面上做。
  兩把鑰匙分開：`UPLOAD_KEY` 只在本機，`VIEW_KEY` 分享給自己人。部署 / 排程一鍵：`python ScannerWorker/deploy.py`

## 發版 / 朋友端線上更新

- 發版：commit + push 之後跑 `python release.py [-m "說明"]` → 打包公開更新包（[pack_friend_zip.py](pack_friend_zip.py) 的 `build()`）→ `gh release create`，版本號 `vYYYY.MM.DD[.N]` 寫進 zip 裡的 `VERSION`。`--full` 另外產生含 config.py 的完整包（新朋友私下用）
- 朋友端：網頁版載入時問 `/api/update/check`（[update.py](update.py) `check()` 對 GitHub `releases/latest`），版本不同才在 topbar 出現「更新」按鈕；`/api/update/apply` 有卡片在跑時拒絕。開發機（有 `.git`）永遠不提示
- **repo 是 PUBLIC，Release 的 zip 誰都能抓**：只收 git 追蹤的檔案、不含 config.py，`release.py` 打包後還會拿本機 config.py 的機密值（TOKEN / SECRET / PASSWORD / PAYMENT / USERNAME / `*_KEY`）掃整包 zip，掃到就中止不上傳。**不要把金鑰寫進會被追蹤的檔案**；新增機密欄位時名稱要符合上面的規則，掃描才認得
- 更新時 config.py 不覆蓋，新欄位由 `merge_config()` 從 config.py.example 補（所以**新增 config 欄位一定要同步寫進 config.py.example**）
- 2026-12-15 發現舊歷史（`b7cd215`、`deb2335`）裡有 CliProxy 帳密，已用 filter-branch 清掉並強制覆蓋 GitHub main；備份 bundle 在專案資料夾外（`ticketbotWithApi_backup_*.bundle`，確認沒問題後可刪，它還含舊歷史）

## 其他約束

- **多開隔離**：每個 instance 獨立資料夾 `profiles/acc_{id}/`
- **PAUSE 按鈕目前無效**：GUI 寫 `pause.lock` 但 tixcraftapi / kktix_api 都沒讀（舊 `check_pause()` 在已刪的 bot.py），只有 START / STOP 有作用。要恢復得在 FSM 迴圈加 pause.lock 輪詢
- **定時啟動**：`config.ENABLE_TIME_WATCHER = False` 時所有平台直接開搶、不等 `TARGET_START_TIME`（GUI「定時啟動」checkbox 就是這個）
- **時間一律用 [timeWatcher.py](timeWatcher.py) 的 `taipei_now()`，不要用 `datetime.now()`**：兩台 VPS 的 OS 時區都是 `Etc/UTC`（伺服器慣例，跟機房在東京還是美東無關），`datetime.now()` 在那裡回的是 UTC，當成台北時間就差 8 小時 —— `TARGET_START_TIME="12:00:00"` 會等到台灣晚上 8 點。2026-08-07 在東京機實測抓到，`TimeWatcher.sync_with_ntp` 和 `tixcraftapi.wait_until_t_minus` 都中過。**本機開發看不出來**（Windows 就在 UTC+8，兩者剛好相等），而且 NTP 那條路才是壞的、HTTP fallback 有做 `astimezone` —— 所以還會因為 NTP 通不通而行為不一致。倒數的 log 現在會印機器時區，「本地系統時間」跟「台北標準時間」差 8 小時是正常的，要盯的是後者
- **驗證碼 DOM ID**（硬編在 [captchaAI/predict.py](captchaAI/predict.py) 的 `CAPTCHA_IMAGE_ID`，**不要放回 config**，config.py 的 `Selector` class 是遺留物）：輸入框 `TicketForm_verifyCode`、圖片 `TicketForm_verifyCode-image`
- **建立 Profile 分頁**：webgui topbar「建立 Profile」開新分頁 `/profiles`（[profiles.html](webgui/static/profiles.html)），按鈕背景跑 `create_profile.py --wait-chrome`，完成通知用 `GET /api/profile_wait`（server 掛著等 Chrome 關掉才回，**不輪詢**）（不等 Enter、Chrome 視窗關掉就結束 —— process 要活到那時，proxy bridge 在它裡面），下方列客人 LINE 表單的登入方式 / 帳號 / 密碼（複製鍵）+ 一鍵用客人名字建 profile。下方「已建立的 Profile」按平台列出全部 profile、只提供刪除（`POST /api/profile_delete`：有卡片搶票中 / 登入視窗開著 / 檔案被占用都會擋；名字帶路徑字元一律拒絕）。`create_profile.bat` 照舊可用。**profile 本身是各台電腦的本機檔案，不會同步**（拓元登入態還綁 IP，複製過去也常失效）；所以從客人卡片建完會打 Worker `POST /api/customers/:id/profile` 在共用 D1 `customers.profiles` 標「哪個平台、誰建的」（`config.OPERATOR_NAME`，空 = 電腦名），跟朋友共用 D1 時兩邊卡片都顯示「建立完成（誰）」，再按會跳撞號提醒。關掉 Chrome 就算完成（沒法判斷有沒有真的登入）
- **GUI 啟動**：`python run_webgui.py`（預設 `127.0.0.1:7860`，需先 `pip install fastapi uvicorn`）。`chrome_profile` 下拉在載入 / INIT 時掃 `chrome_profiles/`，新增後要重整網頁才出現

## 不要做的事

- **不要拿 `orders.ibon.com.tw` 當輪詢目標**（有 WAF，見 ibon 專節），偵測一律打 `ticket.ibon.com.tw` 的 JSON API
- **不要加 proxy pool 相關程式碼**，除非我主動給 proxy 來源
- **不要 mock `load_config_override` 的行為**或用 feature flag 包住它
- **不要把 `from config import X` 加回來**，即使 IDE 嫌 `config.XXX` 囉嗦
- **不要把 `config.X` 當 function default arg**
- **不要把 tixcraftapi/ 的步驟函式塞回 __main__.py**（只做串接）
- **不要為了沉默 warning 而加 try/except**，讓錯誤浮出來

## 對話風格偏好

- 我用繁體中文，你也用繁體中文回
- 改檔時直接動手，不要先問要不要 clone / fetch 資料
- 回報簡短，diff 我自己會看
- 已建立 planner / coder / tester / reviewer subagent 與 `/dev-cycle` skill，可視情況主動使用；但小改直接動手就好，別硬拖整套 dev-cycle（大型需求才跑全套）
