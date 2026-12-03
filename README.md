# TicketBot With API

多平台搶票機器人 + 本機網頁操作介面（War-Room）。支援五個售票平台：

| 平台 | 搶票方式 |
|---|---|
| 拓元 Tixcraft | 直接打 API（Selenium 只用來登入、搶到後開結帳頁） |
| KKTIX | 瀏覽器登入後直接打 API |
| 遠大 TicketPlus | 直接打 API；也可以改用「JS 點擊模式」在官網購票頁按按鈕 |
| 寬宏 KHAM | 瀏覽器登入後在頁面裡送單 |
| ibon | 直接打 API，只要一顆 cookie，不用開瀏覽器 |

另外附一個「開賣掃描器」，可以查四個平台哪些演唱會即將開賣。

> 完整的操作說明（每個欄位怎麼填、各平台的活動代號怎麼找、常見問題）寫在
> [使用說明.txt](使用說明.txt)。這份 README 只講怎麼裝起來、怎麼開。

---

## 快速開始（在自己電腦上跑，不需要虛擬機）

大部分情況直接在自己的 Windows 電腦上跑就好。

### 需要準備

- Windows 10 / 11
- **Python 3.10 ~ 3.12**（不能用 3.13，curl_cffi 還不支援）。安裝時勾選「Add Python to PATH」
- Google Chrome

### 第一次安裝

1. 下載或 clone 這個 repo
2. 把 `config.py.example` 複製一份，改名成 `config.py`
   （`config.py` 放的是你自己的 LINE 金鑰、proxy 帳密等，不會被 git 追蹤）
3. 雙擊 `setup.bat`，等它顯示 `Setup complete!`
   （它會建立 `.venv` 虛擬環境並安裝 `requirements.txt` 的套件）

### 登入售票帳號（每個帳號做一次）

雙擊 `create_profile.bat`，照提示輸入帳號名稱和平台，在跳出的 Chrome 裡登入，
登入完關掉視窗、回黑窗按 Enter。登入狀態會存在 `chrome_profiles/<平台>/<帳號名>/`。

### 每次搶票：啟動網頁介面

雙擊 `start.bat`，瀏覽器會自動打開 <http://127.0.0.1:7860>。

不想用 bat 的話，也可以自己在終端機跑：

```
.venv\Scripts\python.exe run_webgui.py
```

在網頁上按 INIT 建立卡片、填好活動和張數，開賣前按 START ALL。
每張卡片是一個獨立的搶票程式，可以多帳號、多平台同時跑。

### 開賣掃描器

雙擊 `scanner.bat`，瀏覽器會打開 <http://127.0.0.1:7870>（跟搶票介面不同 port，可以同時開）。
唯讀、不用登入、不會送單。

---

## 選配：放到雲端虛擬機跑

只有在想縮短到售票網站的網路距離時才需要（例如拓元的伺服器在美東、遠大在東京）。
一般使用**不需要**這部分，上面的本機流程就能完整搶票。

相關腳本全部在 [deploy/](deploy/)：

- `deploy/setup_vps.sh`：在 Ubuntu 虛擬機上一鍵裝好環境
- `deploy/vps_panel.bat`：本機的開關機面板（`deploy/make_shortcuts.bat` 可以建桌面捷徑）
- `deploy/aws_tokyo.py`：東京機（遠大用）的建立與開關

---

## 資料夾結構

| 路徑 | 內容 |
|---|---|
| `run_webgui.py`、`webgui/` | 網頁操作介面（FastAPI） |
| `tixcraftapi/` | 拓元 |
| `kktix_api/` | KKTIX |
| `ticketplus_api/` | 遠大（`js_click.py` 是 JS 點擊模式） |
| `kham_api/` | 寬宏 |
| `ibon_api/` | ibon |
| `scanner/` | 開賣掃描器 |
| `ScannerWorker/` | 開賣掃描器的雲端看板（Cloudflare Worker，選配） |
| `LineBot/`、`LineBotWorker/` | LINE 推播與客服 bot |
| `captchaAI/` | 拓元驗證碼辨識模型 |
| `remote_login/` | 讓客人用手機遠端登入帳號的閘道 |
| `deploy/` | 雲端虛擬機相關腳本（選配） |
| `tools/` | 開發用的效能量測工具 |
| `tests/` | 單元測試（`.venv\Scripts\python.exe -m pytest tests`） |

`profiles/`（每張卡片的設定）和 `chrome_profiles/`（各帳號的登入狀態）都在 `.gitignore` 裡，
不會被上傳。**不要把這兩個資料夾或 `config.py` 傳給別人**，裡面有帳號登入狀態和金鑰。

---

## 開發者

架構、各平台的實測紀錄和踩過的坑都寫在 [CLAUDE.md](CLAUDE.md)。
