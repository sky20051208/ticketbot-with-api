# -*- coding: utf-8 -*-
"""CLI：`python -m scanner`，把四家的「即將開賣 / 開賣中」併成同一張時間表。

    python -m scanner                        # 四平台、演唱會、未來 14 天 + 開賣中
    python -m scanner --days 30 --limit 0
    python -m scanner --platform ticketplus,kktix
    python -m scanner --keyword BIGBANG --all
    python -m scanner --no-concert-filter    # 不過濾類型，展覽票券都列
    python -m scanner --refresh              # 跳過快取整包重抓
    python -m scanner --json out.json -v

實際的收集 / 過濾 / 分桶都在 [service.py](scanner/service.py)（跟網頁
[web.py](scanner/web.py) 共用同一支），這裡只負責參數和排版。
"""
import argparse
import json
import sys
from datetime import datetime

from scanner import PLATFORMS, Event
from scanner import http as scanner_http
from scanner.cache import DISABLED, Cache
from scanner.service import Options, scan


def _countdown(start: datetime, now: datetime) -> str:
    days, rem = divmod(int((start - now).total_seconds()), 86400)
    hours, minutes = divmod(rem // 60, 60)
    if days:
        return f"還有 {days} 天 {hours} 小時"
    if hours:
        return f"還有 {hours} 小時 {minutes} 分"
    return f"還有 {minutes} 分"


def _line(event: Event, now: datetime) -> str:
    start = event.sale_start
    when = f"{start:%m/%d %H:%M}" if start else "  時間未知"
    tail = f"（{_countdown(start, now)}）" if start and start > now else ""
    stype = f" {event.sale_type}" if event.sale_type else ""
    head = f"  {when} [{event.platform_name}{stype}] {event.title}{tail}"

    meta = []
    if event.show_date:
        meta.append(f"演出 {event.show_date}")
    if event.venue:
        meta.append(event.venue)
    if event.price:
        meta.append(f"${event.price}")
    if event.sale_end:
        meta.append(f"售票至 {event.sale_end:%m/%d %H:%M}")
    meta.extend(event.flags)

    lines = [head]
    if meta:
        lines.append(f"      {' ｜ '.join(meta)}")
    lines.append(f"      {event.url}")
    return "\n".join(lines)


def _print_group(events: list[Event], now: datetime, limit: int):
    if not events:
        print("  （無）")
        return
    shown = events if not limit else events[:limit]
    for event in shown:
        print(_line(event, now))
    if len(shown) < len(events):
        print(f"  …… 還有 {len(events) - len(shown)} 筆（--limit 0 全部印出）")


def main():
    ap = argparse.ArgumentParser(description="拓元 / 遠大 / KKTIX / ibon 開賣掃描（唯讀、免登入）")
    ap.add_argument("--platform", default="all",
                    help="逗號分隔：tixcraft,ticketplus,kktix,ibon（預設 all）")
    ap.add_argument("--days", type=int, default=14, help="往後 N 天內開賣（預設 14）")
    ap.add_argument("--all", action="store_true", help="不限時間區間")
    ap.add_argument("--onsale-days", type=int, default=0,
                    help="開賣中只留最近 N 天才開賣的（預設 0＝全列，只要還在售票期間）")
    ap.add_argument("--kktix-pages", type=int, default=3,
                    help="KKTIX 探索清單翻幾頁（一頁 100 筆，預設 3）")
    ap.add_argument("--keyword", default="", help="活動名稱關鍵字過濾")
    ap.add_argument("--no-concert-filter", action="store_true",
                    help="不過濾類型（展覽 / 票券 / 交通也一起列）")
    ap.add_argument("--ibon-all", action="store_true",
                    help="ibon 掃全類別（390 場 × 300KB，慢很多）")
    ap.add_argument("--refresh", action="store_true", help="跳過快取，整包重抓")
    ap.add_argument("--limit", type=int, default=40,
                    help="每段最多印幾筆（預設 40，0＝全印；--json 不受影響）")
    ap.add_argument("--json", default="", help="另存 JSON")
    ap.add_argument("-v", "--verbose", action="store_true", help="印 HTTP 重試細節")
    args = ap.parse_args()

    scanner_http.VERBOSE = args.verbose
    names = tuple(PLATFORMS) if args.platform == "all" else tuple(
        p.strip() for p in args.platform.split(",") if p.strip() in PLATFORMS)
    if not names:
        print(f"沒有可掃的平台，--platform 只能用：{', '.join(PLATFORMS)}")
        return

    opts = Options(days=args.days, show_all=args.all, onsale_days=args.onsale_days,
                   keyword=args.keyword, concert_only=not args.no_concert_filter,
                   kktix_pages=args.kktix_pages, ibon_all=args.ibon_all,
                   platforms=names)
    result = scan(opts, DISABLED if args.refresh else Cache())
    now = datetime.fromisoformat(result["generated_at"])
    groups = {key: [Event.from_dict(row) for row in result[key]]
              for key in ("upcoming", "onsale", "undated")}

    width = 86
    print("\n" + "=" * width)
    print(f"■ 即將開賣（{len(groups['upcoming'])} 場）"
          + ("" if args.all else f"　未來 {args.days} 天內"))
    print("=" * width)
    _print_group(groups["upcoming"], now, args.limit)

    print("\n" + "=" * width)
    print(f"■ 開賣中（{len(groups['onsale'])} 場）")
    print("=" * width)
    _print_group(groups["onsale"], now, args.limit)

    if groups["undated"]:
        print("\n" + "=" * width)
        print(f"■ 開賣時間查不到（{len(groups['undated'])} 場，多半是拓元）")
        print("=" * width)
        _print_group(groups["undated"], now, args.limit)
        print("\n※ 拓元的 detail / game 頁被 eps 擋（401），列表頁只給得出"
              "「最新開賣 / 近期演出」分類，精確開賣時間請點進活動頁看")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
        print(f"[SCAN] 已寫入 {args.json}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
