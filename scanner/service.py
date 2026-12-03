# -*- coding: utf-8 -*-
"""掃描服務層：CLI（[__main__.py](scanner/__main__.py)）和網頁
（[web.py](scanner/web.py)）共用同一支，不要各寫一份。

負責三件事：
  1. 四平台併行收集（一家掛掉不拖垮其他三家）
  2. 快取（見 [cache.py](scanner/cache.py)）—— 網頁重整時只重抓清單，詳情重用
  3. 分桶 + 排序，回一包純 dict 給前端 / CLI 印

**併行度就是平台數（4）**：四家互不相干而且全在等網路，各給一條 thread 就好；
每家內部自己還有 thread pool（KKTIX 4、遠大 8、ibon 6），那才是真正的請求併行度。
"""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from scanner import PLATFORMS, Event
from scanner import ibon, kktix, ticketplus, tixcraft
from scanner.cache import Cache
from scanner.filters import bucket, classify_sale_type, looks_like_concert
from timeWatcher import taipei_now

# 一次只讓一輪掃描在跑：網頁連點重新整理不該變成四倍請求量
_scan_lock = threading.Lock()


class Options:
    """掃描參數。網頁和 CLI 都塞這個，避免一路傳 10 個參數。"""

    def __init__(self, days: int = 14, show_all: bool = False, onsale_days: int = 0,
                 keyword: str = "", concert_only: bool = True,
                 kktix_pages: int = 3, ibon_all: bool = False,
                 platforms: tuple[str, ...] = tuple(PLATFORMS)):
        self.days = days
        self.show_all = show_all
        self.onsale_days = onsale_days
        self.keyword = keyword
        self.concert_only = concert_only
        self.kktix_pages = kktix_pages
        self.ibon_all = ibon_all
        self.platforms = tuple(p for p in platforms if p in PLATFORMS) or tuple(PLATFORMS)


def _collectors(opts: Options, cache: Cache) -> dict:
    return {
        "tixcraft": lambda: tixcraft.collect(cache=cache),
        "ticketplus": lambda: ticketplus.collect(cache=cache),
        "kktix": lambda: kktix.collect(pages=opts.kktix_pages, cache=cache),
        "ibon": lambda: ibon.collect(
            categories=() if opts.ibon_all else ("entertainment",), cache=cache),
    }


def collect_raw(opts: Options, cache: Cache) -> tuple[list[Event], dict]:
    """四平台併行收集。回 (events, 每家的筆數/錯誤)。"""
    jobs = _collectors(opts, cache)
    report: dict = {}

    def run(name: str) -> list[Event]:
        try:
            events = jobs[name]()
            report[name] = {"count": len(events), "error": ""}
            print(f"[{PLATFORMS[name]}] 取得 {len(events)} 筆")
            return events
        except Exception as exc:          # 一家掛掉不該拖垮其他三家
            report[name] = {"count": 0, "error": f"{type(exc).__name__}: {exc}"}
            print(f"[{PLATFORMS[name]}] 掃描失敗: {type(exc).__name__}: {exc}")
            return []

    names = list(opts.platforms)
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        events = [e for group in pool.map(run, names) for e in group]
    return events, report


def scan(opts: Options, cache: Cache) -> dict:
    """完整一輪：收集 → 過濾 → 分桶。回純 dict（可直接 JSON 化給前端）。"""
    with _scan_lock:
        now = taipei_now()
        events, report = collect_raw(opts, cache)
        cache.save()

    # 售票類型（公售 / 會員購）：拓元 detail 頁已從「正式開賣 / Presale」判定過的最準，
    # 不覆蓋；其餘（沒 detail 資訊的）才用標題關鍵字補。
    for event in events:
        if not event.sale_type:
            event.sale_type = classify_sale_type(event)

    if opts.keyword:
        key = opts.keyword.lower()
        events = [e for e in events if key in e.title.lower()]
    if opts.concert_only:
        events = [e for e in events if looks_like_concert(e)]

    groups: dict[str, list[Event]] = {"upcoming": [], "onsale": [], "undated": []}
    for event in events:
        slot = bucket(event, now, opts.days, opts.show_all, opts.onsale_days)
        if slot not in ("upcoming", "onsale"):
            continue
        # 拓元沒有開賣時間，混進時間排序只會沉到最底 —— 拉出來自成一段
        groups["undated" if event.sale_start is None else slot].append(event)

    groups["upcoming"].sort(key=lambda e: e.sale_start or datetime.max)
    groups["onsale"].sort(key=lambda e: e.sale_start or datetime.min, reverse=True)
    groups["undated"].sort(key=lambda e: ("最新開賣" not in e.flags, e.title))

    # 前端提醒（拓元開賣時間靠背景瀏覽器過 eps 挑戰拿 cookie，不需要登入；過期會自動重抓）
    notices = []
    if "tixcraft" in opts.platforms:
        if tixcraft.COOKIE_STATUS == "expired":
            notices.append("拓元這輪被 eps 擋下（自動重抓 cookie 後仍失敗），拓元開賣時間暫缺 —— "
                           "稍後再按重新整理")
        elif tixcraft.COOKIE_STATUS == "no_cookie":
            notices.append("拓元開賣時間抓不到：背景瀏覽器過不了 eps 挑戰（看終端機的 [拓元] 訊息）")

    return {
        "generated_at": now.isoformat(),
        "notices": notices,
        "platforms": report,
        "counts": {k: len(v) for k, v in groups.items()},
        # concert：讓前端自己篩「只看演唱會」（雲端看板只上傳一份不篩的，見 publish.py）
        **{k: [dict(e.to_dict(), concert=looks_like_concert(e)) for e in groups[k]]
           for k in ("upcoming", "onsale", "undated")},
    }
