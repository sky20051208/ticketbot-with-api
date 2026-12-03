# -*- coding: utf-8 -*-
"""KKTIX：`events.json` 探索清單 + `base_info` 取每場的開賣時間。

  1. `https://kktix.com/events.json` —— 探索頁的 JSON 版，100 筆，有 title / url，
     **但沒有開賣時間**（`published` 是活動開始時間不是開賣時間）
  2. `https://kktix.com/g/events/{slug}/base_info` —— 公開、免登入（搶票套件
     [kktix_api/register.py](kktix_api/register.py) 也是直接 curl 這支）。
     **開賣時間在票種身上不在活動身上**：`tickets[].start_at` / `end_at` 是售票起訖，
     活動的 `start_at` 是演出時間。所以開賣時間 = 所有票種 start_at 取最早。

**兩個坑**：
  - 時間是 **UTC**（`2026-09-10T06:00:00Z`），要 +8 才是台北時間
  - `kktix.com` 掛 Cloudflare：HTML 版 `/events` 直接 403、`events.json?page=2` 也 403，
    只有不帶 query 的 `events.json` 和 `base_info` 過得去，而且會**間歇性**被擋 ——
    所以請求全部走 [http.py](scanner/http.py) 的指紋輪替重試。org 子網域
    （`xxx.kktix.cc`）擋更兇，一律用 `kktix.com` 主網域打。
"""
import re
from concurrent.futures import ThreadPoolExecutor

from scanner import Event
from scanner.cache import DISABLED, TTL_DETAIL, TTL_LIST, Cache
from scanner.http import XHR_HEADERS, fetch_json, to_taipei

BASE = "https://kktix.com"
_HEADERS = {**XHR_HEADERS, "Referer": f"{BASE}/"}
_SLUG_RE = re.compile(r"/events/([A-Za-z0-9_-]+)")


def _explore(pages: int = 3, cache: Cache = DISABLED) -> list[tuple[str, str]]:
    """回 [(slug, 公開網址)]，同一個 slug 只留一筆。

    **一定要翻頁**：一頁 100 筆而且是照「最近公開」排，大型演唱會常常在第 2、3 頁
    （實測 page=3 才出現「【信用卡優先購】2026 SUPER JUNIOR」）。`?page=N` 會被
    Cloudflare 間歇擋，重試換指紋就過，所以這裡把 retries 拉高。回空頁就停。
    """
    out, seen = [], set()
    for page in range(1, pages + 1):
        suffix = "" if page == 1 else f"?page={page}"
        key = f"kktix:list:{page}"
        entries = cache.get(key, TTL_LIST)
        if entries is None:
            data = fetch_json(f"{BASE}/events.json{suffix}", headers=_HEADERS, retries=4) or {}
            entries = (data or {}).get("entry") or []
            if entries:
                cache.set(key, entries)
        if not entries:
            break
        for entry in entries:
            url = entry.get("url") or ""
            match = _SLUG_RE.search(url)
            if not match or match.group(1) in seen:
                continue
            seen.add(match.group(1))
            out.append((match.group(1), url))
    return out


def _price_range(tickets: list[dict]) -> str:
    """票價在 `price.cents`（分），除 100 才是元。免費票（0）也算進來。"""
    prices = [t["price"]["cents"] // 100 for t in tickets
              if isinstance(t.get("price"), dict) and t["price"].get("cents") is not None]
    if not prices:
        return ""
    low, high = min(prices), max(prices)
    return f"{low}" if low == high else f"{low}~{high}"


def _detail(item: tuple[str, str], cache: Cache = DISABLED) -> Event | None:
    slug, public_url = item
    cached = cache.get(f"kktix:event:{slug}", TTL_DETAIL)
    if cached is not None:
        return Event.from_dict(cached)
    data = fetch_json(f"{BASE}/g/events/{slug}/base_info", headers=_HEADERS)
    if not data:
        return None
    payload = (data or {}).get("eventData") or {}
    ev = payload.get("event") or {}
    tickets = payload.get("tickets") or []

    # 售票起訖 = 票種 start_at 的最早 / end_at 的最晚（UTC → 台北）。
    # **`start_at` 可以是 null**，那代表主辦沒設開賣時間＝活動一公開就能買
    # （這種票只有 `end_at_for_registration`），不是資料缺漏，所以 end 要 fallback。
    starts = [d for d in (to_taipei(t.get("start_at"), assume_utc=True) for t in tickets) if d]
    ends = [d for d in (to_taipei(t.get("end_at") or t.get("end_at_for_registration"),
                                  assume_utc=True) for t in tickets) if d]

    flags = []
    if ev.get("captcha_type"):
        flags.append("驗證碼")
    if ev.get("register_intent_start_at"):
        flags.append("登記抽選")
    if ev.get("max_to_buy"):
        flags.append(f"限購{ev['max_to_buy']}張")

    show = to_taipei(ev.get("start_at"), assume_utc=True)
    event = Event(
        platform="kktix",
        title=(ev.get("name") or slug).strip(),
        url=ev.get("public_url") or public_url,
        event_id=slug,
        sale_start=min(starts) if starts else None,
        sale_end=max(ends) if ends else None,
        show_date=f"{show:%Y-%m-%d}" if show else "",
        venue=(ev.get("location") or "").strip(),
        price=_price_range(tickets),
        flags=flags,
    )
    cache.set(f"kktix:event:{slug}", event.to_dict())
    return event


def collect(pages: int = 3, workers: int = 4, cache: Cache = DISABLED) -> list[Event]:
    """掃探索清單前 `pages` 頁（一頁 100 筆）。**workers 壓在 4** —— Cloudflare 對這個
    網域敏感，併行開太大只會換來一堆 403 重試，反而更慢。"""
    items = _explore(pages, cache)
    if not items:
        print("[KKTIX] events.json 抓不到（可能被 Cloudflare 擋，稍後再試）")
        return []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        events = [e for e in pool.map(lambda i: _detail(i, cache), items) if e]
    missing = len(items) - len(events)
    if missing:
        print(f"[KKTIX] {missing}/{len(items)} 場 base_info 沒抓到（Cloudflare），已略過")
    return events
