"""發新版：打包公開更新包 → 建 GitHub Release。朋友的網頁版會偵測到新版，按「更新」就好。

跑法：
  python release.py                       版本號自動取今天日期（v2026.12.15，同一天再發加 .2）
  python release.py -m "寬宏支援張數頁"      更新說明（沒給就用上次發版以來的 commit 標題）
  python release.py --full                順便產生 TicketBot_朋友版.zip（含 config.py 金鑰，給新朋友私下用）

發版前必須：
  1. 要發的內容已 commit 並 push 到 GitHub（Release 對應的是 push 上去的那個 commit）
  2. 追蹤的檔案沒有未 commit 的修改

⚠️ repo 是 PUBLIC，Release 的 zip 誰都抓得到，所以：只收 git 追蹤的檔案、不含 config.py，
   而且打包後會拿 config.py 裡的金鑰字串掃一遍 zip，掃到就中止、不上傳。
"""
import argparse
import re
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path

import pack_friend_zip as pack
from update import ASSET, REPO

ROOT = Path(__file__).parent.resolve()
_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PAYMENT|USERNAME|_KEY$", re.I)


def run(*cmd: str) -> str:
    return subprocess.check_output(cmd, cwd=ROOT, text=True, encoding="utf-8").strip()


def secrets_in_config() -> list[str]:
    """本機 config.py 裡看起來是機密的字串值（要確保它們不在公開包裡）。"""
    import ast
    cfg = ROOT / "config.py"
    if not cfg.is_file():
        return []
    out = []
    for node in ast.parse(cfg.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str) and len(node.value.value) >= 6:
            if any(isinstance(t, ast.Name) and _SECRET_NAME.search(t.id) for t in node.targets):
                out.append(node.value.value)
    return out


def scan_zip(zip_path: Path, secrets: list[str]) -> list[str]:
    hits = []
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            data = z.read(info).decode("utf-8", errors="ignore")
            hits += [f"{info.filename}（含 {s[:4]}…）" for s in secrets if s in data]
    return hits


def next_version() -> str:
    base = f"v{date.today():%Y.%m.%d}"
    tags = set(run("git", "ls-remote", "--tags", "origin").replace("refs/tags/", "").split())
    if base not in tags:
        return base
    n = 2
    while f"{base}.{n}" in tags:
        n += 1
    return f"{base}.{n}"


def default_notes() -> str:
    try:
        last = run("gh", "release", "view", "--repo", REPO, "--json", "tagName", "-q", ".tagName")
        log = run("git", "log", f"{last}..HEAD", "--format=- %s")
    except subprocess.CalledProcessError:
        log = run("git", "log", "-10", "--format=- %s")
    return log or "(無說明)"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-m", "--message", default="")
    ap.add_argument("--full", action="store_true")
    args = ap.parse_args()

    if run("git", "status", "--porcelain", "--untracked-files=no"):
        sys.exit("[ERROR] 有追蹤的檔案還沒 commit，先 commit 再發版")
    head = run("git", "rev-parse", "HEAD")
    if not run("git", "branch", "-r", "--contains", head):
        sys.exit("[ERROR] HEAD 還沒 push 到 GitHub，先 git push 再發版")

    version = next_version()
    out = ROOT / ASSET
    print(f"[RELEASE] 版本 {version}（commit {head[:7]}）")
    pack.build(out, include_config=False, version=version, tracked_only=True)

    hits = scan_zip(out, secrets_in_config())
    if hits:
        out.unlink()
        sys.exit("[ERROR] 公開包裡發現 config.py 的機密字串，已中止、沒有上傳：\n  " + "\n  ".join(hits))

    notes = args.message or default_notes()
    run("gh", "release", "create", version, str(out), "--repo", REPO, "--target", head,
        "--title", version, "--notes", notes)
    out.unlink()
    print(f"[RELEASE] ✅ 已發佈 https://github.com/{REPO}/releases/tag/{version}")

    if args.full:
        pack.build(pack.ZIP_PATH, include_config=True, version=version)
        print("[RELEASE] 已產生完整包（含金鑰，只能私下給人）:", pack.ZIP_PATH.name)


if __name__ == "__main__":
    main()
