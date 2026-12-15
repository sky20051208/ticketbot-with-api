"""打包朋友版 zip：TicketBot_朋友版.zip。

把 ticketbotWithApi 內 runtime 必要的檔案壓成 zip 給朋友用。
排除：訓練素材、profile、cache、git、venv 等。

跑法：python pack_friend_zip.py
輸出：TicketBot_朋友版.zip (覆蓋舊版，**含 config.py 金鑰，只能私下給人**)

線上更新用的公開版（不含 config.py）由 release.py 呼叫 build() 產生，見該檔。
"""
import os
import zipfile
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
ZIP_PATH = ROOT / "TicketBot_朋友版.zip"
PREFIX = "TicketBot_朋友版/"

# runtime 必要：朋友拿到後 `setup.bat → start.bat` 就能跑
FILES = [
    "browser_login.py",
    "config.py",
    "create_profile.bat",
    "create_profile.py",
    "proxy_pool.py",
    "requirements.txt",
    "run_webgui.py",
    "scanner.bat",      # 開賣看板啟動檔（雙擊 → 自動開 http://127.0.0.1:7870）
    "setup.bat",
    "start.bat",
    "timeWatcher.py",
    "update.bat",       # 一鍵更新：新 zip 蓋上來，保留 chrome_profiles / profiles / config_local.py
    "update.py",
    "使用說明.txt",
    "config.py.example",  # 更新時把新增的設定欄位補進朋友自己的 config.py 用
    "captchaAI/__init__.py",
    "captchaAI/predict.py",
    "captchaAI/tixcraft_ocr.onnx",   # 7MB 自訓 model
    "webgui/__init__.py",
    "webgui/server.py",
]

# 整個目錄打包（會自動排除 __pycache__）
DIRS = [
    "tixcraftapi",      # 拓元整套（含 state.py / runner.py FSM / alerts.py）
    "kktix_api",        # KKTIX 整套（nodriver 登入 + 頁內 fetch 搶票）
    "ticketplus_api",   # 遠大 TicketPlus 整套（全 JSON API + crypto.py）
    "kham_api",         # 寬宏整套（ASP.NET 頁內 fetch，驗證碼走 ddddocr + 限制字元集）
    "ibon_api",         # ibon 整套（ticket API 偵測 + orders UTK02 送單 + Rush AES）
    "scanner",          # 開賣掃描器網站（python -m scanner.web，127.0.0.1:7870）
    "remote_login",     # 遠端登入閘道（webgui/server.py 直接 import，不含會啟動失敗）
    "webgui/static",
    "sounds",           # 音效檔（朋友放自己的 403.wav / checkout.wav 進來）
    "LineBot",          # 本機推播（line_push.py）+ rich menu 設定（setup_richmenu.py）
    "LineBotWorker",    # 客服選單雲端 Worker 原始碼（src/ + schema.sql + wrangler.toml）
]

# 不共用帳號機密的資料夾/檔案（node_modules 是 npm 產物、.wrangler 是本機部署快取，
# 兩個都不是原始碼，朋友要用 LineBotWorker 自己 npm install 即可重新生成）
EXCLUDE_NAMES = {"__pycache__", ".pyc", "node_modules", ".wrangler"}
# 個別排除的檔名（本機暫存 / 本機開發密鑰，不該進發佈包）
EXCLUDE_FILES = {".cache.json", ".eps_cookie.txt", ".tixcraft_sched.json", ".dev.vars", ".DS_Store", "Thumbs.db"}


def _should_skip(p: Path) -> bool:
    parts = p.parts
    if any(seg in EXCLUDE_NAMES or seg.endswith(".pyc") for seg in parts):
        return True
    return p.name in EXCLUDE_FILES


def build(zip_path: Path, *, include_config: bool, version: str = "", tracked_only: bool = False) -> int:
    """打包。include_config=False 是給公開 Release 用的：不放 config.py（有金鑰）。
    tracked_only：只收 git 追蹤的檔案，確保沒有被忽略的本機檔（金鑰、cookie）混進公開包。
    version 寫進 zip 裡的 VERSION。回檔案數。"""
    import subprocess
    tracked = None
    if tracked_only:
        tracked = set(subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True,
                                              encoding="utf-8").splitlines())
    if zip_path.exists():
        zip_path.unlink()

    def want(rel: str) -> bool:
        if not include_config and rel == "config.py":
            return False
        return tracked is None or rel in tracked

    n_files = 0
    total_bytes = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for rel in FILES:
            src = ROOT / rel
            if not want(rel):
                continue
            if not src.exists():
                print(f"  [WARN] 缺檔: {rel}")
                continue
            z.write(src, PREFIX + rel)
            n_files += 1
            total_bytes += src.stat().st_size

        for d in DIRS:
            base = ROOT / d
            if not base.exists():
                print(f"  [WARN] 缺目錄: {d}")
                continue
            for p in base.rglob("*"):
                if not p.is_file() or _should_skip(p.relative_to(ROOT)):
                    continue
                rel = p.relative_to(ROOT).as_posix()
                if not want(rel):
                    continue
                z.write(p, PREFIX + rel)
                n_files += 1
                total_bytes += p.stat().st_size
        if version:
            z.writestr(PREFIX + "VERSION", version + "\n")
            n_files += 1

    print(f"\n[DONE] {zip_path.name}")
    print(f"  檔案數: {n_files}")
    print(f"  原始尺寸: {total_bytes / 1024 / 1024:.1f} MB")
    print(f"  壓縮後尺寸: {zip_path.stat().st_size / 1024 / 1024:.1f} MB")
    return n_files


def main():
    build(ZIP_PATH, include_config=True)


if __name__ == "__main__":
    main()
