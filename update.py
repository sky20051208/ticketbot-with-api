"""朋友版一鍵更新：把新的 TicketBot_朋友版.zip 蓋到目前資料夾，**不動**登入過的東西。

用法：把新的 zip 丟進這個資料夾（或留在「下載」資料夾），雙擊 update.bat。
      也可以指定：python update.py D:\\某處\\TicketBot_朋友版.zip

保留（zip 裡沒有、也絕不覆蓋）：
  chrome_profiles/   各帳號 Chrome 登入狀態（刪了就要全部重登）
  profiles/          GUI 各卡片的設定
  .venv/             已裝好的 Python 套件
  config_local.py    自己的個人設定（OPERATOR_NAME 等），見 config.py 最後一段

只「覆蓋 / 新增」檔案，不刪檔：新版拿掉的舊檔會留著，不影響執行。
更新完自動 pip install -r requirements.txt，把新版用到的套件補齊。
"""
import os
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
KEEP_DIRS = {"chrome_profiles", "profiles", ".venv"}
KEEP_FILES = {"config_local.py"}


def find_zip() -> Path | None:
    if len(sys.argv) > 1:
        return Path(sys.argv[1])
    cands = list(ROOT.glob("TicketBot*.zip"))
    downloads = Path.home() / "Downloads"
    if downloads.is_dir():
        cands += list(downloads.glob("TicketBot*.zip"))
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    zp = find_zip()
    if not zp or not zp.is_file():
        print("[ERROR] 找不到新版 zip。把 TicketBot_朋友版.zip 放進這個資料夾再跑一次。")
        sys.exit(1)
    print(f"[UPDATE] 使用: {zp}")

    written = skipped = 0
    with zipfile.ZipFile(zp) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            # zip 裡統一包一層「TicketBot_朋友版/」，拿掉它
            parts = Path(info.filename).parts
            rel = Path(*parts[1:]) if len(parts) > 1 else Path(parts[0])
            if rel.parts[0] in KEEP_DIRS or rel.name in KEEP_FILES:
                skipped += 1
                continue
            dest = ROOT / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                out.write(src.read())
            written += 1
    print(f"[UPDATE] 覆蓋 / 新增 {written} 個檔案（保留登入資料，略過 {skipped} 個）")

    req = ROOT / "requirements.txt"
    if req.is_file():
        print("[UPDATE] 檢查套件…")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(req)])
    print("[UPDATE] 完成！chrome_profiles 裡登入好的帳號都還在，直接 start.bat 即可。")


if __name__ == "__main__":
    main()
