# -*- coding: utf-8 -*-
"""開賣看板一鍵部署（專案根目錄跑）：python ScannerWorker/deploy.py

依序做完，每一步都可以重跑（已經做過的會跳過或覆蓋成一樣的結果）：
  1. 確認 wrangler 已登入（沒登入就開瀏覽器讓你登）
  2. 建 KV namespace，把 id 寫進 wrangler.toml
  3. wrangler deploy → 網址寫回 config.py 的 SCANNER_WORKER_URL
  4. 設 UPLOAD_KEY / VIEW_KEY 兩個 secret（值取自 config.py）
     —— 刻意排在 deploy 之後：wrangler 3 對「還不存在的 Worker」put secret 會卡互動問答。
        中間那幾秒 Worker 沒有鑰匙，keyOk() 一律 401，不會被讀到也不會被寫入
  5. 上傳第一份資料（python -m scanner.publish）
  6. 註冊 Windows 工作排程：每 30 分鐘用 pythonw 跑一次（不跳視窗，輸出寫 scanner/publish.log）

  python ScannerWorker/deploy.py --no-schedule   # 不註冊排程
  python ScannerWorker/deploy.py --unschedule    # 只移除排程
"""
import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TOML = HERE / "wrangler.toml"
CONFIG = ROOT / "config.py"
PLACEHOLDER = "REPLACE_WITH_KV_NAMESPACE_ID"
TASK_NAME = "TicketBot 開賣看板上傳"

sys.path.insert(0, str(ROOT))
import config  # noqa: E402


def npx(*args, input_text=None, capture=True) -> subprocess.CompletedProcess:
    exe = shutil.which("npx") or shutil.which("npx.cmd")
    if not exe:
        sys.exit("找不到 npx —— 先裝 Node.js（https://nodejs.org）")
    return subprocess.run([exe, "wrangler", *args], cwd=HERE, input=input_text, text=True,
                          encoding="utf-8", errors="replace",
                          capture_output=capture)


def step(msg: str) -> None:
    print(f"\n==> {msg}", flush=True)


def ensure_login() -> None:
    step("確認 wrangler 登入")
    r = npx("whoami")
    out = (r.stdout + r.stderr).lower()
    if "not logged in" in out or "not authenticated" in out:
        print("    還沒登入，開瀏覽器登入 Cloudflare（登完回到這裡）")
        if npx("login", capture=False).returncode != 0:
            sys.exit("登入失敗")
    print("    OK")


def ensure_kv() -> None:
    step("KV namespace")
    toml = TOML.read_text(encoding="utf-8")
    if PLACEHOLDER not in toml:
        print("    wrangler.toml 已經有 id，跳過")
        return
    r = npx("kv", "namespace", "create", "BOARD")
    out = r.stdout + r.stderr
    m = re.search(r'id\s*=\s*"([0-9a-f]{32})"', out)
    if not m:
        sys.exit(f"建 KV 失敗：\n{out}")
    TOML.write_text(toml.replace(PLACEHOLDER, m.group(1)), encoding="utf-8")
    print(f"    建好了，id 寫進 wrangler.toml：{m.group(1)}")


def deploy() -> str:
    step("部署 Worker")
    r = npx("deploy")
    out = r.stdout + r.stderr
    m = re.search(r"https://[\w.-]+\.workers\.dev", out)
    if r.returncode != 0 or not m:
        sys.exit(f"部署失敗：\n{out}")
    url = m.group(0)
    print(f"    {url}")
    text = CONFIG.read_text(encoding="utf-8")
    new = re.sub(r'^SCANNER_WORKER_URL\s*=\s*"[^"]*"', f'SCANNER_WORKER_URL = "{url}"', text, count=1, flags=re.M)
    if new == text and f'"{url}"' not in text:
        print("    ⚠ config.py 找不到 SCANNER_WORKER_URL 那行，請自己填")
    else:
        CONFIG.write_text(new, encoding="utf-8")
        config.SCANNER_WORKER_URL = url
        print("    網址已寫回 config.py")
    return url


def put_secrets() -> None:
    step("設定 UPLOAD_KEY / VIEW_KEY")
    for name, value in (("UPLOAD_KEY", config.SCANNER_UPLOAD_KEY), ("VIEW_KEY", config.SCANNER_VIEW_KEY)):
        if not value:
            sys.exit(f"config.py 的 SCANNER_{name} 是空的")
        r = npx("secret", "put", name, input_text=value + "\n")
        if r.returncode != 0:
            sys.exit(f"{name} 設定失敗：\n{r.stdout}{r.stderr}")
        print(f"    {name} OK")


def publish() -> None:
    step("上傳第一份資料（會掃四個平台，約 1~2 分鐘）")
    r = subprocess.run([sys.executable, "-m", "scanner.publish"], cwd=ROOT)
    if r.returncode != 0:
        print("    ⚠ 上傳失敗，看上面的訊息；排程照樣會每 30 分鐘再試")


def _ps(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-Command", script],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def schedule() -> None:
    step("註冊工作排程（每 30 分鐘，背景執行）")
    # 優先用專案 .venv（套件版本以它為準）；沒有 .venv 才退回跑這支腳本的那個 Python
    venv_pyw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    pyw = venv_pyw if venv_pyw.exists() else Path(sys.executable).with_name("pythonw.exe")
    if not pyw.exists():
        print(f"    ⚠ 找不到 {pyw}，跳過排程")
        return
    # WorkingDirectory 一定要設：`-m scanner.publish` 靠目前目錄找到 scanner 套件
    script = f"""
$a = New-ScheduledTaskAction -Execute '{pyw}' -Argument '-m scanner.publish' -WorkingDirectory '{ROOT}'
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(30) -RepetitionInterval (New-TimeSpan -Minutes 30)
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $a -Trigger $t -Settings $s -Force | Out-Null
"""
    r = _ps(script)
    if r.returncode != 0:
        print(f"    ⚠ 註冊失敗：{r.stderr.strip()[:300]}")
        return
    print(f"    已註冊「{TASK_NAME}」。輸出看 scanner/publish.log；"
          f"移除：python ScannerWorker/deploy.py --unschedule")


def unschedule() -> None:
    step("移除工作排程")
    r = _ps(f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false")
    print("    已移除" if r.returncode == 0 else f"    沒有這個排程或移除失敗：{r.stderr.strip()[:200]}")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="開賣看板一鍵部署")
    ap.add_argument("--no-schedule", action="store_true", help="不註冊工作排程")
    ap.add_argument("--unschedule", action="store_true", help="只移除工作排程")
    args = ap.parse_args()
    if args.unschedule:
        unschedule()
        return

    if not (HERE / "node_modules").exists():
        step("npm install")
        subprocess.run([shutil.which("npm") or "npm.cmd", "install", "--no-audit", "--no-fund"], cwd=HERE, check=True)
    ensure_login()
    ensure_kv()
    url = deploy()
    put_secrets()
    publish()
    if not args.no_schedule:
        schedule()
    print(f"\n完成。看板網址（手機開這個，分享給自己人）：\n    {url}/?k={config.SCANNER_VIEW_KEY}")


if __name__ == "__main__":
    main()
