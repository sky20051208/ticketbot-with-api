# -*- coding: utf-8 -*-
"""「這是不是演唱會」的判斷 + 時間分桶。零 HTTP、純字串比對。

**為什麼用排除法而不是命中法**：正面關鍵字（演唱會 / TOUR / LIVE…）漏得很兇 ——
實測 ibon 的「Pami in Taipei 2026」、遠大的「爛泥發芽10週年」都是演唱會卻一個
關鍵字都沒中。所以規則是：

    命中正面字 → 是；否則命中負面字 → 不是；兩邊都沒中 → **當成是**（寧可多列）

漏掉一場真的演唱會，比多列幾筆展覽糟糕得多。
"""
from datetime import datetime, timedelta

from scanner import Event

_POSITIVE = (
    "演唱會", "音樂會", "演奏會", "concert", "live", "tour", "巡迴", "專場",
    "fan meeting", "fanmeeting", "fan-meeting", "見面會", "粉絲", "showcase",
    "music", "音樂節", "演出", "live house", "發片", "unplugged", "不插電",
)

_NEGATIVE = (
    "展覽", "特展", "大展", "主題樂園", "樂園", "住宿", "高鐵", "台鐵", "客運",
    "溫泉", "農場", "牧場", "券", "套票", "餐", "電影", "影展", "親子", "講座",
    "課程", "路跑", "馬拉松", "球賽", "職棒", "露營", "水族", "動物園", "門市",
    "加購", "周邊", "商品", "特典", "停車", "旅遊", "一日遊", "體驗", "手作",
    # KKTIX 的探索清單有大量這種非表演活動，不濾掉會把真正的演唱會洗掉
    "預約", "參訪", "導覽", "工作坊", "研習", "說明會", "分享會", "招募", "報名",
    "市集", "營隊", "瑜伽", "志工", "讀書", "論壇", "研討", "培訓", "考試",
    "聚會", "桌遊", "捐血", "健檢", "面試", "徵才", "招生", "寫生", "攝影棚",
)


# 售票類型分類：公售（一般公開發售）vs 會員購（會員 / 卡友 / 粉絲俱樂部 優先購、預購）。
# **為什麼靠標題關鍵字**：四平台都沒有統一、開賣前拿得到的結構化「售票類型」欄位可讀
# （遠大的會員序號是場次層 serialKey、拓元 detail 頁還被 eps 擋），但台灣售票的標題對
# 這件事非常明確 ——【會員優先購】【信用卡優先購】【OO 預購】【搶先場】。標題沒特別講
# 的一律當「公售」（多數本來就是），寧可把少數沒寫清楚的會員場誤標公售，也不要反過來。
# 關鍵字全小寫；中文 .lower() 不變，拉丁字才會被 lower 到，所以比對前把標題整個 lower 即可。
_MEMBER_SALE = (
    "會員", "卡友", "信用卡", "優先購", "先行購", "先購", "預購", "搶先",
    "後援會", "應援會", "俱樂部", "presale", "pre-sale", "fan club", "fanclub",
    "獨家購", "限定購",
)
_PUBLIC_SALE = ("公開發售", "公開販售", "公售", "一般發售", "全面啟售", "正式售票")


def classify_sale_type(event: Event) -> str:
    """回 "公售" / "會員購"。純標題關鍵字判斷（見上方說明，平台沒有統一結構化欄位）。

    明講「公開發售」的優先認公售 —— 有些會員限定活動的標題也帶「會員」兩字，但真正
    決定它是哪一階的是有沒有寫「公開發售」；兩邊都沒中就當公售。"""
    t = event.title.lower()
    if any(k in t for k in _PUBLIC_SALE):
        return "公售"
    if any(k in t for k in _MEMBER_SALE):
        return "會員購"
    return "公售"


def looks_like_concert(event: Event) -> bool:
    """命中正面字 → 是；命中負面字 → 不是；**免費票**再擋一層（KKTIX 上 0 元的
    幾乎都是預約 / 說明會 / 線上分享，真的演唱會不會免費）；其餘當成是。"""
    text = f"{event.title} {event.venue}".lower()
    if any(word in text for word in _POSITIVE):
        return True
    if any(word in text for word in _NEGATIVE):
        return False
    return event.price not in ("0", "0~0")


# 平台明說「不在賣」的狀態值。只認這幾個 —— ibon 的 SalesStatus 是數字（1=販售中）、
# KKTIX 根本沒這欄位，拿「不等於 onsale 就排除」會把那兩家整個殺光。
_NOT_SELLING = {"pending", "soldout", "sold_out", "end", "ended", "closed", "0"}


def bucket(event: Event, now: datetime, days: int, show_all: bool,
           onsale_days: int = 0) -> str:
    """回 `upcoming` / `onsale` / `other`。

    - **`days` 只管「即將開賣」**：往後看幾天。
    - **「開賣中」= 現在還在售票期間內**，不受 `days` 限制 —— 一場 8 月開賣、賣到
      11 月的演唱會今天當然還買得到，用「最近 N 天內開賣」去篩會把它整個蓋掉。
      要縮範圍才用 `onsale_days`（只留最近 N 天才開賣的）。
    - 拓元沒有開賣時間（見 [tixcraft.py](scanner/tixcraft.py)），只能靠列表頁的分頁
      名字歸類：「最新開賣」當開賣中，其餘丟 other。
    """
    start, end = event.sale_start, event.sale_end

    if event.status and str(event.status).lower() in _NOT_SELLING and (
            start is None or start <= now):
        return "other"

    if start is None:
        # KKTIX 的 start_at=null＝一公開就能買；只要售票還沒截止就是開賣中
        if end and end > now:
            return "onsale"
        return "onsale" if "最新開賣" in event.flags else "other"

    if start > now:
        return "upcoming" if show_all or start <= now + timedelta(days=days) else "other"

    if end and end < now:
        return "other"
    if onsale_days and start < now - timedelta(days=onsale_days):
        return "other"
    return "onsale"
