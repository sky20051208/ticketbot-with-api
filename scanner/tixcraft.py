# -*- coding: utf-8 -*-
"""拓元 Tixcraft：只剩 `/activity` 列表頁能爬，**拿不到開賣時間**。

`/activity`（532KB HTML）是唯一不必通過 eps 挑戰的頁面，裡面有三個分頁：
  `#all`（全部節目）／`#upcoming-activity`（近期演出）／`#latest-selling`（最新開賣）
每個活動只有：演出日期、名稱、場地、slug。

**開賣時間真的拿不到**（2026-09-21 實測）：`/activity/detail/{slug}` 和
`/activity/game/{slug}` 一律回 **401 eps 挑戰頁**（5.9KB 的 "Let's Get Your Identity
Verified"），先 GET `/activity` 拿 BID / TIXUISID / _csrf 再打也一樣 —— eps 的挑戰是
**按路徑跑的**，列表頁過了不代表詳情頁過（CLAUDE.md 的 bench 章節踩過同一件事）。
連 `https://tixcraft.com/` 首頁都是 401。

所以這支只做兩件事：列出活動、標出它在哪個分頁。要精確開賣時間得開真瀏覽器
（[browser_login.py](browser_login.py) 那套），那是搶票流程的事，不放進掃描器。
"""
import re

from scanner import Event
from scanner import tixcraft_detail
from scanner.cache import DISABLED, TTL_LIST, Cache
from scanner.http import BROWSER_HEADERS, fetch_text
from tixcraftapi import BASE

_LIST_URL = f"{BASE}/activity"

# 最近一次補開賣時間的狀態（service 讀去給前端提醒）：
#   ok / expired（自動重抓後仍被擋）/ no_cookie（過不了 eps）/ skip / ""（沒跑）
COOKIE_STATUS = ""

# 三個 tab-pane 的 id → 中文。順序就是頁面上的順序
_TABS = {"all": "全部節目", "upcoming-activity": "近期演出", "latest-selling": "最新開賣"}

_TAB_RE = re.compile(r'id="(all|upcoming-activity|latest-selling)"')
_BLOCK_RE = re.compile(r'<div class="eventbl.*?</div>\s*</div>\s*</div>', re.S)
_DATE_RE = re.compile(r'<div class="text-small date">(.*?)</div>', re.S)
_TITLE_RE = re.compile(r'<div class="text-bold[^"]*"><a href="/activity/detail/([^"]+)">(.*?)</a>', re.S)
_VENUE_RE = re.compile(r'<div class="text-small text-med-light">(.*?)</div>', re.S)


def _clean(text: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", "", text).split())


def _tab_of(pos: int, bounds: list[tuple[int, str]]) -> str:
    """用「區塊在 HTML 裡的位置」反推它屬於哪個分頁 —— 三個 tab-pane 是平鋪的
    兄弟節點，巢狀 div 太深，直接切區間比配對標籤可靠。"""
    tab = ""
    for start, name in bounds:
        if pos >= start:
            tab = name
        else:
            break
    return tab


def collect(cache: Cache = DISABLED) -> list[Event]:
    """列表頁列活動 → 再用 detail 頁 + 背景過 eps 拿的 cookie 補開賣時間（見 tixcraft_detail）。
    補時失敗（過不了 eps）不影響列表，只是那些活動照舊沒有開賣時間。"""
    global COOKIE_STATUS
    events = _collect_list(cache)
    COOKIE_STATUS = tixcraft_detail.enrich(_detail_targets(events))   # 開賣時間有自己的快取，不吃 refresh
    return events


# detail 頁最多補幾場（排得到的都是真的要開賣的，全站常駐的展覽 / 長期節目排在後面）。
# 每輪實際只打 tixcraft_detail._PER_RUN 頁，其餘靠開賣時間快取一輪輪補齊。
DETAIL_LIMIT = 40


def _detail_targets(events: list[Event]) -> list[Event]:
    """挑要補開賣時間的那 DETAIL_LIMIT 場：「最新開賣」優先 → 「近期演出」→ 其餘照頁面順序。
    沒挑到的照常列出，只是沒有開賣時間（排在「查不到」那段）。"""
    def rank(e: Event) -> int:
        if "最新開賣" in e.flags:
            return 0
        if "近期演出" in e.flags:
            return 1
        return 2
    return sorted(events, key=rank)[:DETAIL_LIMIT]      # sorted 是穩定排序，同級保留頁面順序


def _collect_list(cache: Cache = DISABLED) -> list[Event]:
    # 拓元整份清單就一發請求，所以快取的是「解析完的結果」不是 HTML（532KB 不值得存）
    cached = cache.get("tixcraft:events", TTL_LIST)
    if cached is not None:
        return [Event.from_dict(row) for row in cached]

    html = fetch_text(_LIST_URL, headers=BROWSER_HEADERS)
    if not html:
        print("[拓元] /activity 抓不到（eps 擋或網路問題）")
        return []

    bounds = [(m.start(), _TABS[m.group(1)]) for m in _TAB_RE.finditer(html)]
    events: dict[str, Event] = {}
    for block in _BLOCK_RE.finditer(html):
        body = block.group(0)
        title_match = _TITLE_RE.search(body)
        if not title_match:
            continue
        slug, title = title_match.group(1), _clean(title_match.group(2))
        date = _DATE_RE.search(body)
        venue = _VENUE_RE.search(body)
        tab = _tab_of(block.start(), bounds)

        # 同一個活動會同時出現在多個分頁 —— 合併成一筆，把分頁名都收進 flags
        event = events.get(slug)
        if event is None:
            event = Event(
                platform="tixcraft",
                title=title,
                url=f"{BASE}/activity/detail/{slug}",
                event_id=slug,
                show_date=_clean(date.group(1)) if date else "",
                venue=_clean(venue.group(1)) if venue else "",
                status="unknown",     # 拓元列表頁不講開賣狀態
            )
            events[slug] = event
        if tab and tab != "全部節目" and tab not in event.flags:
            event.flags.append(tab)

    result = list(events.values())
    if result:
        cache.set("tixcraft:events", [e.to_dict() for e in result])
    return result
