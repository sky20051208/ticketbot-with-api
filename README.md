# TicketBot With API

在自己電腦上跑的搶票機器人，用瀏覽器裡的網頁介面操作。支援五個售票平台：

**拓元 Tixcraft、KKTIX、遠大 TicketPlus、寬宏 KHAM、ibon**

- 一次可以開好幾張「卡片」，每張卡片搶一個帳號，不同平台可以混著開
- 定時開搶：設好開賣時間，到點自動開始
- 售完會自動清票（有人退票、釋票時自動補搶），直到搶到或你按停止
- 附一個「開賣掃描器」，查哪些演唱會快要開賣

> 每個欄位的詳細說明、各平台的活動代號怎麼找、常見問題，都在 [使用說明.txt](使用說明.txt)。

---

## 開始使用（約 10 分鐘）

### 1. 準備

- Windows 10 / 11
- **Python 3.10、3.11 或 3.12**（不能用 3.13）：<https://www.python.org/downloads/>
  安裝畫面最下面的 **「Add Python to PATH」一定要打勾**
- Google Chrome

### 2. 下載

點這個頁面右上方綠色的 **Code → Download ZIP**，解壓縮到任何地方
（例如 `D:\ticketbot`，路徑裡不要有中文或空白比較保險）。

會用 git 的話也可以：

```
git clone https://github.com/sky20051208/ticketbot-with-api.git
```

### 3. 安裝：雙擊 `setup.bat`

等黑色視窗顯示 `Setup complete!` 就好，大約 3 到 5 分鐘。
它會自動建立設定檔和安裝需要的套件，只要做一次。

### 4. 登入售票帳號：雙擊 `create_profile.bat`

1. 輸入一個帳號名稱，自己取，例如 `me`
2. 選平台（1=拓元 2=KKTIX 3=遠大 4=寬宏 5=ibon）
3. 在跳出來的 Chrome 裡登入你的售票帳號
4. 登入完關掉那個 Chrome，回黑窗按 Enter

有幾個帳號、幾個平台就做幾次。登入狀態會記住，之後不用再登入。

### 5. 搶票：雙擊 `start.bat`

瀏覽器會自動打開 <http://127.0.0.1:7860>（不用虛擬機，就是在你自己電腦上跑）。

1. 上方輸入要開幾張卡片，按 **INIT**
2. 每張卡片填：平台、活動代號、張數、開賣時間，「帳號 PROFILE」選第 4 步建好的帳號
3. 開賣前幾分鐘按 **START ALL**，到點會自動開搶

搶到票會發出音效，瀏覽器會自動跳到結帳頁，**記得在時限內自己付款**。

想用指令開的話，在資料夾裡執行：

```
.venv\Scripts\python.exe run_webgui.py
```

---

## 開賣掃描器

雙擊 `scanner.bat`，瀏覽器會打開 <http://127.0.0.1:7870>。
列出四個平台即將開賣和開賣中的活動，不用登入、不會買票，可以跟搶票介面同時開。

---

## 選配：搶到票時推 LINE 給自己

不設定也能正常搶票，只是搶到時只有電腦會響。想在手機收到通知的話：

1. 到 [LINE Developers](https://developers.line.biz/console/) 用自己的 LINE 帳號登入，
   建一個 Provider，再建一個 **Messaging API** channel（會順便建一個免費的 LINE 官方帳號）
2. 在 channel 的 **Messaging API** 分頁：
   - 最下面 **Channel access token** 按 Issue，複製那串
   - 用手機掃 QR code，**把這個官方帳號加為好友**（沒加好友收不到推播）
3. 在 **Basic settings** 分頁最下面複製 **Your user ID**（U 開頭的一串）
4. 用記事本打開資料夾裡的 `config.py`，填這兩行：

   ```python
   LINE_CHANNEL_ACCESS_TOKEN = "第 2 步複製的那串"
   LINE_SELF_USER_ID = "第 3 步複製的 U 開頭那串"
   ```

5. 重開 `start.bat`，卡片的「LINE通知」選 **自己**

---

## 更新到新版

**用 ZIP 下載的**：把新版解壓到一個新資料夾，把舊資料夾的這三樣複製過去，再跑一次 `setup.bat`：

- `config.py`（你的設定，例如 LINE 金鑰）
- `profiles\`（卡片設定）
- `chrome_profiles\`（各帳號的登入狀態，不搬的話要重新登入）

**用 git 的**：在資料夾裡 `git pull`，再跑一次 `setup.bat`。上面那三樣不會被覆蓋。

> **不要把 `config.py`、`profiles\`、`chrome_profiles\` 傳給別人**，裡面有你的帳號登入狀態和金鑰。

---

## 個人使用可以忽略的部分

這個專案也拿來做代搶，所以介面和資料夾裡有些東西個人用不到，空著或不理它就好：

- 網頁上方的 **客人管理**、卡片上的 **搶票費**：代搶時對客人用的
- 卡片上的 **PROXY POOL**：要自己買住宅 proxy 才能用，不勾就是用你家的網路
- `deploy/`：放到雲端虛擬機跑的腳本。在自己電腦上跑就能完整搶票，不需要
- `LineBotWorker/`、`ScannerWorker/`、`remote_login/`：代搶用的客服 bot、雲端看板、讓客人遠端登入
- `tools/`、`tests/`、`CLAUDE.md`：開發用

---

## 資料夾一覽

| 路徑 | 內容 |
|---|---|
| `setup.bat` / `create_profile.bat` / `start.bat` / `scanner.bat` | 安裝 / 登入帳號 / 開搶票介面 / 開掃描器 |
| `webgui/` | 網頁操作介面 |
| `tixcraftapi/`、`kktix_api/`、`ticketplus_api/`、`kham_api/`、`ibon_api/` | 五個平台的搶票程式 |
| `scanner/` | 開賣掃描器 |
| `captchaAI/` | 拓元驗證碼辨識 |
| `LineBot/` | LINE 推播 |
| `config.py.example` | 設定檔範本（第一次執行 `setup.bat` 會自動複製成 `config.py`） |

架構、各平台的實測紀錄和踩過的坑寫在 [CLAUDE.md](CLAUDE.md)，改程式之前可以先看。
