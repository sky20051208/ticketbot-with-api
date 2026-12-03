# -*- coding: utf-8 -*-
"""掃一輪 → 上傳到雲端看板（[ScannerWorker/](ScannerWorker/)），給自己人用手機看。

    python -m scanner.publish                 # 掃 + 上傳（排程每 30 分鐘跑的就是這個）
    python -m scanner.publish --dry-run       # 只掃、印大小，不上傳
    python -m scanner.publish --url http://127.0.0.1:8787   # 打本機 wrangler dev 測試

**掃描留在本機、雲端只負責顯示**：拓元的開賣時間要真瀏覽器過 eps 挑戰（見
[tixcraft_detail.py](scanner/tixcraft_detail.py)），Cloudflare 上跑不了；而且這樣別人
怎麼刷看板都打不到售票網站，不會連累搶票用的 IP。

上傳的是**不篩天數、不篩類型的完整一份**（每筆帶 `concert` 旗標），天數 / 只看演唱會 /
平台全部由看板頁在手機上篩 —— 雲端只存一份，不能像本機版那樣每次換條件重掃。

照常吃 [cache.py](scanner/cache.py)：清單 30 分鐘、詳情 6 小時，排程跑時拓元 detail 只補新上架的。
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import requests

import config
from scanner.cache import Cache
from scanner.service import Options, scan


_LOG = Path(__file__).with_name("publish.log")


def _setup_output() -> None:
    """排程用 pythonw.exe 跑（沒有主控台、不跳視窗），那時 sys.stdout 是 None ——
    把輸出接到 scanner/publish.log，出問題才有地方看。手動跑照常印在終端機。"""
    if sys.stdout is None:
        if _LOG.exists() and _LOG.stat().st_size > 1_000_000:     # 約 1MB 就從頭寫，不讓它無限長
            _LOG.unlink()
        sys.stdout = sys.stderr = open(_LOG, "a", encoding="utf-8", buffering=1)
        print()
        print(f"===== {datetime.now():%Y-%m-%d %H:%M:%S} =====")
    else:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    _setup_output()
    ap = argparse.ArgumentParser(description="掃描並上傳到雲端看板")
    ap.add_argument("--url", default="", help="看板 Worker 網址（預設 config.SCANNER_WORKER_URL）")
    ap.add_argument("--dry-run", action="store_true", help="只掃描、印資料大小，不上傳")
    args = ap.parse_args()

    url = (args.url or config.SCANNER_WORKER_URL).rstrip("/")
    key = config.SCANNER_UPLOAD_KEY
    if not args.dry_run and not (url and key):
        print("[PUBLISH] config.py 要填 SCANNER_WORKER_URL 和 SCANNER_UPLOAD_KEY（見 ScannerWorker/ 的說明）")
        return 1

    result = scan(Options(show_all=True, concert_only=False), Cache())
    body = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    counts = "  ".join(f"{k} {v}" for k, v in result["counts"].items())
    print(f"[PUBLISH] {counts}（{len(body) / 1024:.0f} KB）")
    for n in result["notices"]:
        print(f"[PUBLISH] ⚠ {n}")
    if args.dry_run:
        return 0

    try:
        res = requests.post(f"{url}/api/board", data=body, timeout=30,
                            headers={"Content-Type": "application/json", "X-Upload-Key": key})
    except requests.RequestException as e:
        print(f"[PUBLISH] 上傳失敗（網路）：{type(e).__name__}: {e}")
        return 1
    if res.status_code != 200:
        print(f"[PUBLISH] 上傳失敗 HTTP {res.status_code}: {res.text[:200]}")
        return 1
    print(f"[PUBLISH] 已上傳 → {url}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
