"""朋友版一鍵更新：從 GitHub Release 抓最新版，蓋到目前資料夾，**不動**登入過的東西。

用法（雙擊 update.bat，或網頁版右上角的「更新」按鈕）：
  python update.py              從 GitHub 抓最新 Release 並套用
  python update.py --check      只看有沒有新版，不更新
  python update.py 某個.zip      用本機的 zip 更新（沒網路 / 私下給的包）

保留（zip 裡沒有、也絕不覆蓋）：
  chrome_profiles/   各帳號 Chrome 登入狀態（刪了就要全部重登）
  profiles/          GUI 各卡片的設定
  .venv/             已裝好的 Python 套件
  config.py          自己的設定與金鑰。Release 是公開的，**不含 config.py**；
                     新版新增的設定欄位會從 config.py.example 自動補進去（merge_config）
  config_local.py    自己的個人設定（OPERATOR_NAME 等），見 config.py 最後一段

只「覆蓋 / 新增」檔案，不刪檔：新版拿掉的舊檔會留著，不影響執行。
更新完自動 pip install -r requirements.txt，把新版用到的套件補齊。
版本號 = 根目錄的 VERSION 檔（發版時 release.py 寫進 zip），沒有這個檔 = 還沒用過線上更新。
"""
import ast
import hashlib
import json
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
REPO = "sky20051208/ticketbot-with-api"
ASSET = "TicketBot_update.zip"
KEEP_DIRS = {"chrome_profiles", "profiles", ".venv"}
KEEP_FILES = {"config_local.py", "config.py"}
_TIMEOUT = 15


def local_version(root: Path = ROOT) -> str:
    """本機版本；沒有 VERSION 檔回空字串。"""
    p = root / "VERSION"
    return p.read_text(encoding="utf-8").strip() if p.is_file() else ""


def is_dev_checkout(root: Path = ROOT) -> bool:
    """有 .git 的是開發機，不要對它提示更新（它本來就是來源）。"""
    return (root / ".git").exists()


def latest_release() -> dict:
    """GitHub 最新 Release → {tag, notes, url, sha256}。沒有 / 抓不到就 raise。"""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/releases/latest",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "ticketbot-updater"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
        data = json.load(r)
    asset = next((a for a in data.get("assets", []) if a["name"] == ASSET), None)
    if not asset:
        raise RuntimeError(f"最新版（{data.get('tag_name')}）沒有附 {ASSET}")
    digest = asset.get("digest") or ""
    return {"tag": data["tag_name"], "notes": (data.get("body") or "").strip(),
            "url": asset["browser_download_url"],
            "sha256": digest.split(":", 1)[1] if digest.startswith("sha256:") else ""}


def check(root: Path = ROOT) -> dict:
    """有沒有新版。回 {current, latest, has_update, notes, dev}；網路 / GitHub 出問題多一個 error。"""
    current = local_version(root)
    out = {"current": current, "latest": "", "has_update": False, "notes": "",
           "dev": is_dev_checkout(root)}
    try:
        rel = latest_release()
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    out.update(latest=rel["tag"], notes=rel["notes"],
               has_update=not out["dev"] and rel["tag"] != current)
    return out


def _download(url: str, expect_sha256: str) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="ticketbot_update_")) / ASSET
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "ticketbot-updater"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            f.write(chunk)
    if expect_sha256 and h.hexdigest() != expect_sha256:
        raise RuntimeError("下載的檔案跟 GitHub 記錄的雜湊不一致，已放棄（網路問題？再試一次）")
    return tmp


def apply_zip(zp: Path, root: Path = ROOT) -> tuple[int, int]:
    """把 zip 蓋到 root。回 (覆蓋/新增數, 略過數)。"""
    written = skipped = 0
    root = root.resolve()
    with zipfile.ZipFile(zp) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            # zip 裡統一包一層「TicketBot_朋友版/」，拿掉它
            parts = Path(info.filename).parts
            rel = Path(*parts[1:]) if len(parts) > 1 else Path(parts[0])
            if rel.parts[0] in KEEP_DIRS or rel.as_posix() in KEEP_FILES:
                skipped += 1
                continue
            dest = (root / rel).resolve()
            if root not in dest.parents:        # zip 裡的 ../ 之類，不准寫到資料夾外
                raise RuntimeError(f"zip 內容不安全，已中止: {info.filename}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                out.write(src.read())
            written += 1
    return written, skipped


def _assignments(source: str) -> dict[str, str]:
    """config 檔最上層的 `NAME = ...` → {名字: 該段原始碼（含上方連續的註解行）}。"""
    lines = source.splitlines()
    out = {}
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign):
            continue
        start = node.lineno - 1
        while start > 0 and lines[start - 1].lstrip().startswith("#"):
            start -= 1
        text = "\n".join(lines[start:node.end_lineno])
        for t in node.targets:
            if isinstance(t, ast.Name):
                out[t.id] = text
    return out


def merge_config(root: Path = ROOT) -> list[str]:
    """新版 config.py.example 有、使用者 config.py 沒有的設定，補進 config.py。
    不動已存在的值（那裡有金鑰跟個人調整）。補在「個人覆寫」那段之前，config_local 仍然最後蓋。
    回補進去的名字。使用者沒有 config.py 就直接複製範本（回 []）。"""
    cfg, example = root / "config.py", root / "config.py.example"
    if not example.is_file():
        return []
    if not cfg.is_file():
        cfg.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        return []
    have = _assignments(cfg.read_text(encoding="utf-8"))
    missing = {k: v for k, v in _assignments(example.read_text(encoding="utf-8")).items()
               if k not in have}
    if not missing:
        return []
    block = "\n# --- 更新時自動補上的新設定（來自 config.py.example）---\n"
    block += "\n".join(dict.fromkeys(missing.values())) + "\n\n"
    text = cfg.read_text(encoding="utf-8")
    marker = "# --- 個人覆寫"
    i = text.find(marker)
    cfg.write_text(text[:i] + block + text[i:] if i >= 0 else text.rstrip("\n") + "\n" + block,
                   encoding="utf-8")
    return list(missing)


def update(zip_path: Path | None = None, root: Path = ROOT) -> str:
    """更新並回結果訊息（失敗 raise）。zip_path 沒給就走 GitHub。"""
    tag = ""
    if zip_path is None:
        rel = latest_release()
        tag = rel["tag"]
        print(f"[UPDATE] 下載 {tag} …")
        zip_path = _download(rel["url"], rel["sha256"])
    written, skipped = apply_zip(zip_path, root)
    print(f"[UPDATE] 覆蓋 / 新增 {written} 個檔案（保留登入資料與設定，略過 {skipped} 個）")
    added = merge_config(root)
    if added:
        print(f"[UPDATE] config.py 補上新設定: {', '.join(added)}")
    req = root / "requirements.txt"
    if req.is_file():
        print("[UPDATE] 檢查套件…")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(req)])
    return f"已更新到 {tag or local_version(root) or '新版'}"


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:]
    if args == ["--check"]:
        info = check()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    try:
        msg = update(Path(args[0]) if args else None)
    except Exception as e:
        print(f"[ERROR] 更新失敗: {type(e).__name__}: {e}")
        sys.exit(1)
    print(f"[UPDATE] 完成！{msg}。登入好的帳號都還在，請關掉程式重開 start.bat。")


if __name__ == "__main__":
    main()
