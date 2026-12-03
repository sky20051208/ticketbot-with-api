# -*- coding: utf-8 -*-
"""ibon 售票：Angular SPA，資料全走自家 API（`ticket.ibon.com.tw/api/...`），免登入。

  1. `POST api/ActivityInfo/GetIndexData`（form: `pattern=entertainment`）
     —— 一發拿到全站活動清單（實測 390 筆，各類別混在一起）。
     **`ActivitySDate` 不是開賣時間**，它跟 `GameStartDateMin` 一樣是演出日期
     （全部 00:00:00），拿它排序會整個錯。
  2. `POST api/ActivityInfo/GetDetailData`（form: `id=<ActivityID>`）
     —— 這裡才有 **`ActivityTicketSDate` / `ActivityTicketEDate`**（售票起訖，精確到分）。

**所以 detail 一定要打，但它一發 300KB+**（整頁 HTML 說明文都塞在 JSON 裡），
390 發 ≈ 120MB。因此預設只對**篩選後**的活動打 detail（見 `collect(categories=...)`，
預設只有 `entertainment` 類，實測 28 筆）。

API 吃 multipart form 不是 JSON，所以走 [http.py](scanner/http.py) 的 `post_form`
（requests；curl_cffi 的 `files=` 未實作）。
"""
from concurrent.futures import ThreadPoolExecutor

from scanner import Event
from scanner.cache import DISABLED, TTL_DETAIL, TTL_LIST, Cache
from scanner.http import XHR_HEADERS, post_form, to_taipei

BASE = "https://ticket.ibon.com.tw"
_API = f"{BASE}/api/ActivityInfo"
_HEADERS = {**XHR_HEADERS, "Origin": BASE, "Referer": f"{BASE}/"}

# GetIndexData 的 pattern 只是決定回哪一組首頁看板，List 都是全站的
_PATTERN = "entertainment"

# ActivityCategoryCode 對照（ibon 自己的分類代碼）
CATEGORIES = {
    "entertainment": "演唱會/娛樂",
    "drama": "戲劇表演",
    "exhibition": "展覽",
    "sport": "運動賽事",
    "leisureticket": "休閒票券",
    "theme-park": "主題樂園",
    "traffic": "交通",
}


def _index(cache: Cache = DISABLED) -> list[dict]:
    rows = cache.get("ibon:list", TTL_LIST)
    if rows is not None:
        return rows
    data = post_form(f"{_API}/GetIndexData", {"pattern": _PATTERN}, headers=_HEADERS)
    rows = ((data or {}).get("Item") or {}).get("List") or []
    if rows:
        cache.set("ibon:list", rows)
    return rows


def _detail(row: dict, cache: Cache = DISABLED) -> Event | None:
    aid = row.get("ActivityID")
    cached = cache.get(f"ibon:event:{aid}", TTL_DETAIL)
    if cached is not None:
        return Event.from_dict(cached)
    data = post_form(f"{_API}/GetDetailData", {"id": aid}, headers=_HEADERS)
    item = (data or {}).get("Item") or {}
    if not item:
        return None

    # 活動名常常帶一串 tab / 空白（主辦後台貼上來的），一律清掉
    title = " ".join((item.get("ActivityName") or row.get("ActivityName") or "").split())
    show_start = to_taipei(item.get("ActivitySDate"))
    show_end = to_taipei(item.get("ActivityEDate"))
    show = ""
    if show_start:
        show = f"{show_start:%Y-%m-%d}"
        if show_end and show_end.date() != show_start.date():
            show += f" ~ {show_end:%Y-%m-%d}"

    event = Event(
        platform="ibon",
        title=title,
        url=f"{BASE}/ActivityInfo/Details/{aid}",
        event_id=str(aid),
        sale_start=to_taipei(item.get("ActivityTicketSDate")),
        sale_end=to_taipei(item.get("ActivityTicketEDate")),
        show_date=show,
        venue=(item.get("ActivityLocation") or "").strip(),
        status=str(item.get("SalesStatus") or ""),
        flags=[CATEGORIES.get(item.get("ActivityCategoryCode"), "")] if
        item.get("ActivityCategoryCode") not in ("entertainment", None) else [],
    )
    cache.set(f"ibon:event:{aid}", event.to_dict())
    return event


def collect(categories: tuple[str, ...] = ("entertainment",), workers: int = 6,
            limit: int = 0, cache: Cache = DISABLED) -> list[Event]:
    """`categories` 是 `ActivityCategoryCode` 白名單（空 tuple = 全部）。
    **全部代表 390 發 × 300KB，會跑很久**，所以 `limit` 可以夾住上限。"""
    rows = _index(cache)
    if not rows:
        print("[ibon] GetIndexData 抓不到活動清單")
        return []
    if categories:
        rows = [r for r in rows if r.get("ActivityCategoryCode") in categories]
    if limit:
        rows = rows[:limit]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [e for e in pool.map(lambda r: _detail(r, cache), rows) if e]
