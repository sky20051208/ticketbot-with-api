# -*- coding: utf-8 -*-
"""四平台開賣掃描器（唯讀、**全部不需要登入**）：拓元 / 遠大 / KKTIX / ibon。

`python -m scanner` 一次把四家的「即將開賣 + 開賣中」拉成同一張時間表。
跟 `tixcraftapi/` `ticketplus_api/` 那些搶票套件**完全獨立**：這裡只做「查」，
不碰 config、不碰 cookie、不送單，所以可以隨便跑。

各平台拿得到什麼（2026-09-21 實測）：

| 平台 | 來源 | 開賣時間 | 備註 |
|------|------|---------|------|
| 遠大 TicketPlus | `getS3?path=main/mainEvents.json` + `/get?eventId=` | ✅ 精確到分 | 還附 isLottery / 驗證碼旗標 |
| KKTIX | `kktix.com/events.json` + `/g/events/{slug}/base_info` | ✅ 票種 `start_at` 取最早 | 時間是 UTC，要 +8 |
| ibon | `api/ActivityInfo/GetIndexData` + `GetDetailData` | ✅ `ActivityTicketSDate` | detail 一發 300KB+，所以只打篩選後的 |
| 拓元 Tixcraft | `/activity` 列表頁 | ❌ **拿不到** | 見下 |

**拓元為什麼沒有開賣時間**：`/activity` 列表頁（532KB HTML）是唯一不需要通過 eps
挑戰就能拿的頁面，但它只有活動名 / 演出日期 / 場地 / slug。真正寫著開賣時間的
`/activity/detail/{slug}` 和 `/activity/game/{slug}` **一律回 401 eps 挑戰頁**
（連先 GET `/activity` 拿 BID/TIXUISID cookie 再打也一樣，挑戰是按路徑跑的）。
所以拓元只能靠列表頁自己的三個分頁分類：「最新開賣」→ 當成開賣中、「近期演出」→
近期有演出。要精確時間只能開瀏覽器（見 [browser_login.py](browser_login.py)），
不在本工具範圍內。
"""
from dataclasses import dataclass, field
from datetime import datetime

# 平台顯示名 ←→ CLI 代號
PLATFORMS = {
    "tixcraft": "拓元",
    "ticketplus": "遠大",
    "kktix": "KKTIX",
    "ibon": "ibon",
}


@dataclass
class Event:
    """四家共用的掃描結果。**時間一律是 naive 台北時間**（各平台自己轉好再塞進來）。"""
    platform: str                        # PLATFORMS 的 key
    title: str
    url: str
    event_id: str = ""
    sale_start: datetime | None = None   # 開賣時間；拓元永遠 None
    sale_end: datetime | None = None
    show_date: str = ""                  # 演出日期（各家格式不同，原樣保留）
    venue: str = ""
    status: str = ""                     # 平台自己講的狀態（onsale / pending / …）
    price: str = ""                      # 票價區間，抓不到就空字串
    sale_type: str = ""                  # 公售 / 會員購（由 filters.classify_sale_type 判定）
    flags: list[str] = field(default_factory=list)   # 抽選 / 驗證碼 / 實名制 …

    @property
    def platform_name(self) -> str:
        return PLATFORMS.get(self.platform, self.platform)

    def to_dict(self) -> dict:
        """給快取檔和 Web API 用。時間轉 ISO 字串（JSON 不吃 datetime）。"""
        return {
            "platform": self.platform,
            "platform_name": self.platform_name,
            "title": self.title,
            "url": self.url,
            "event_id": self.event_id,
            "sale_start": self.sale_start.isoformat() if self.sale_start else None,
            "sale_end": self.sale_end.isoformat() if self.sale_end else None,
            "show_date": self.show_date,
            "venue": self.venue,
            "status": self.status,
            "price": self.price,
            "sale_type": self.sale_type,
            "flags": list(self.flags),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Event":
        def _dt(value):
            return datetime.fromisoformat(value) if value else None
        return cls(
            platform=data.get("platform", ""),
            title=data.get("title", ""),
            url=data.get("url", ""),
            event_id=data.get("event_id", ""),
            sale_start=_dt(data.get("sale_start")),
            sale_end=_dt(data.get("sale_end")),
            show_date=data.get("show_date", ""),
            venue=data.get("venue", ""),
            status=data.get("status", ""),
            price=data.get("price", ""),
            sale_type=data.get("sale_type", ""),
            flags=list(data.get("flags") or []),
        )
