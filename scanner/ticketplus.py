# -*- coding: utf-8 -*-
"""遠大 TicketPlus：全 JSON API，開賣時間精確到分，而且**完全不用登入**。

兩層：
  1. `getS3?path=main/mainEvents.json` —— 首頁活動總表（80+ 場），給**加密** eventId
  2. `/get?eventId=<明文>`             —— 活動層即時設定：saleStart / status / isLottery

**加密 id 只存在網址和 S3 目錄裡，CONFIG_API 吃明文**，中間要過一次
`crypto.decrypt_id()`（見 [ticketplus_api/crypto.py](ticketplus_api/crypto.py)）。
一發只能帶一個 id（實測 `?eventId=a&eventId=b` 回 errCode 102），所以只能併行打。

`isLottery` 是這家**最重要的旗標**：登記抽選活動是登記完隨機抽，搶再快都沒用
（細節見 CLAUDE.md 的 ticketplus_api 專節）。
"""
from concurrent.futures import ThreadPoolExecutor

from scanner import Event
from scanner.cache import DISABLED, TTL_DETAIL, TTL_LIST, Cache
from scanner.http import XHR_HEADERS, fetch_json, to_taipei
from ticketplus_api import BASE, CONFIG_API
from ticketplus_api.crypto import decrypt_id

_S3 = f"{CONFIG_API}/getS3"
_HEADERS = {**XHR_HEADERS, "Origin": BASE, "Referer": f"{BASE}/",
            "Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty"}


def _main_events(cache: Cache = DISABLED) -> list[tuple[str, str, bool]]:
    """回 [(加密 eventId, 標題, hidden)]。`hidden` 的留著 —— 有些是還沒公開
    但開賣時間已經排好的場次。"""
    info = cache.get("ticketplus:list", TTL_LIST)
    if info is None:
        data = fetch_json(f"{_S3}?path=main/mainEvents.json", headers=_HEADERS) or {}
        info = (data or {}).get("allEventMainPageInfo") or {}
        if info:
            cache.set("ticketplus:list", info)
    return [(enc, (meta.get("title") or "").strip(), bool(meta.get("hidden")))
            for enc, meta in (info or {}).items()]


def _event_detail(item: tuple[str, str, bool], cache: Cache = DISABLED) -> Event:
    enc_id, title, hidden = item
    cached = cache.get(f"ticketplus:event:{enc_id}", TTL_DETAIL)
    if cached is not None:
        return Event.from_dict(cached)
    plain = decrypt_id(enc_id)
    data = fetch_json(f"{CONFIG_API}/get?eventId={plain}&", headers=_HEADERS) or {}
    result = (data.get("result") or {}).get("event") or {}
    if isinstance(result, list):
        result = result[0] if result else {}

    flags = []
    if result.get("isLottery"):
        flags.append("登記抽選(搶再快沒用)")
    if result.get("recaptchaEnable"):
        flags.append("圖形驗證碼")
    if hidden:
        flags.append("未公開")
    if result.get("userLimit"):
        flags.append(f"每人限{result['userLimit']}張")

    event = Event(
        platform="ticketplus",
        title=title or result.get("eventNameShort") or plain,
        url=f"{BASE}/activity/{enc_id}",
        event_id=plain,
        sale_start=to_taipei(result.get("saleStart")),
        sale_end=to_taipei(result.get("saleEnd")),
        show_date=_show_date(result),
        status=result.get("status") or "",
        flags=flags,
    )
    if result:                       # 查失敗（空 result）不要把壞資料寫進快取
        cache.set(f"ticketplus:event:{enc_id}", event.to_dict())
    return event


def _show_date(result: dict) -> str:
    start = to_taipei(result.get("eventStart"))
    end = to_taipei(result.get("eventEnd"))
    if not start:
        return ""
    if end and end.date() != start.date():
        return f"{start:%Y-%m-%d} ~ {end:%Y-%m-%d}"
    return f"{start:%Y-%m-%d}"


def collect(workers: int = 8, cache: Cache = DISABLED) -> list[Event]:
    """整站掃一輪。`workers` 預設 8 —— catalog.py 只實測過單 IP 12 req/s 不被擋。"""
    items = _main_events(cache)
    if not items:
        print("[遠大] 活動總表抓不到（mainEvents.json）")
        return []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda i: _event_detail(i, cache), items))
