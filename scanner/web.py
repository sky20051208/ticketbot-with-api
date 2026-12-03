# -*- coding: utf-8 -*-
"""開賣看板網頁：`python -m scanner.web`（預設 http://127.0.0.1:7870，啟動後自動開瀏覽器；
`--no-browser` 不開）。也可以直接雙擊根目錄的 scanner.bat。

跟搶票 GUI（[webgui/](webgui/)，7860 埠）**是兩套、各跑各的**：這支唯讀、不開子進程、
不碰 config，搶票時開著也不會互相影響，所以故意不塞進 webgui。

資料流：
    瀏覽器開頁 → GET /api/events → service.scan()（吃 [cache.py](scanner/cache.py)）
    按「重新整理」→ GET /api/events?refresh=1 → 跳過快取整包重抓

**預設行為就是「開頁重抓」**：快取只擋掉「詳情」那層（開賣時間 6 小時內不會變），
清單那層 30 分鐘。所以開頁通常 2~5 秒有資料，而不是等 40 秒重掃 400 場。
真的要最新狀態（怕主辦改時間）就按重新整理，那次會整包重打。
"""
import argparse
import os
import threading
import time
import webbrowser

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from scanner import PLATFORMS
from scanner.cache import DISABLED, Cache
from scanner.service import Options, scan

_STATIC = os.path.join(os.path.dirname(__file__), "static")

app = FastAPI(title="開賣看板")
app.mount("/static", StaticFiles(directory=_STATIC), name="static")

_cache = Cache()


@app.get("/")
def index():
    return FileResponse(os.path.join(_STATIC, "index.html"))


@app.get("/api/events")
def api_events(refresh: int = 0, days: int = 14, onsale_days: int = 0,
               concert_only: int = 1, all_time: int = 0, kktix_pages: int = 3,
               ibon_all: int = 0, platforms: str = ""):
    """回整包掃描結果。前端拿到後自己做搜尋 / 排序 / 分頁，不再打 API。"""
    opts = Options(
        days=days,
        show_all=bool(all_time),
        onsale_days=onsale_days,
        concert_only=bool(concert_only),
        kktix_pages=kktix_pages,
        ibon_all=bool(ibon_all),
        platforms=tuple(p for p in platforms.split(",") if p) or tuple(PLATFORMS),
    )
    result = scan(opts, DISABLED if refresh else _cache)
    result["cache"] = _cache.stats()
    result["from_cache"] = not refresh
    return JSONResponse(result)


@app.post("/api/cache/clear")
def api_cache_clear():
    _cache.clear()
    _cache.save()
    return {"ok": True}


def main():
    import uvicorn
    ap = argparse.ArgumentParser(description="開賣看板（唯讀網頁）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7870)
    ap.add_argument("--no-browser", action="store_true", help="不要自動開瀏覽器")
    args = ap.parse_args()
    target = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    url = f"http://{target}:{args.port}"
    print(f"[WEB] 開賣看板 → {url}")
    if not args.no_browser:
        # 等 uvicorn 起來再開，不然瀏覽器先到會看到連線被拒
        threading.Thread(target=lambda: (time.sleep(1.0), webbrowser.open(url)),
                         daemon=True).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
