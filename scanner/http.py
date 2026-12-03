# -*- coding: utf-8 -*-
"""四家共用的 HTTP 層：重試 + TLS 指紋輪替 + 時間字串轉台北時間。

**為什麼要輪替 impersonate**：KKTIX 掛 Cloudflare，同一個指紋連打會間歇性回
403「Just a moment...」（實測 chrome131 第一發過、第二發被擋，換 chrome124 又過）。
所以這裡失敗就換一個指紋重來，而不是單純 sleep 重試。

ibon 走 `requests` 不走 curl_cffi：它的 API 吃 **multipart form**（前端是
`new FormData()`），而 curl_cffi 的 `files=` 參數未實作（會 raise
NotImplementedError）。ibon 沒有 TLS 指紋檢查，用 requests 反而單純。
"""
import time
from datetime import datetime, timedelta, timezone

import requests
from curl_cffi import requests as cf_requests

TAIPEI = timezone(timedelta(hours=8))

# 依序輪替；第一個是最常用、被擋機率最低的
_IMPERSONATES = ("chrome124", "chrome131", "chrome136", "firefox133")

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

BROWSER_HEADERS = {
    "User-Agent": _UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
}

XHR_HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}

VERBOSE = False


def log(msg: str):
    if VERBOSE:
        print(msg)


def fetch_text(url: str, headers: dict | None = None, retries: int = 3,
               timeout: float = 30.0) -> str:
    """GET 回文字。每次重試換一個 TLS 指紋；全失敗回空字串（呼叫端自己決定要不要吵）。"""
    for attempt in range(retries):
        imp = _IMPERSONATES[attempt % len(_IMPERSONATES)]
        try:
            res = cf_requests.get(url, impersonate=imp, timeout=timeout,
                                  headers=headers or BROWSER_HEADERS)
            if res.status_code == 200:
                return res.text
            log(f"[HTTP] {res.status_code} {url[:70]}（{imp}）")
        except Exception as exc:
            log(f"[HTTP] {type(exc).__name__} {url[:70]}（{imp}）")
        if attempt < retries - 1:
            time.sleep(0.4 * (attempt + 1))
    return ""


def fetch_json(url: str, headers: dict | None = None, retries: int = 3,
               timeout: float = 30.0) -> dict | list | None:
    """GET 回 JSON。**非 JSON 也算失敗**：Cloudflare 擋下來時是 HTTP 200 + HTML
    挑戰頁，不檢查會 JSONDecodeError 炸在呼叫端。"""
    for attempt in range(retries):
        imp = _IMPERSONATES[attempt % len(_IMPERSONATES)]
        try:
            res = cf_requests.get(url, impersonate=imp, timeout=timeout,
                                  headers=headers or XHR_HEADERS)
            body = res.text.lstrip()
            if res.status_code == 200 and body[:1] in "{[":
                return res.json()
            log(f"[HTTP] {res.status_code} 非 JSON {url[:70]}（{imp}）")
        except Exception as exc:
            log(f"[HTTP] {type(exc).__name__} {url[:70]}（{imp}）")
        if attempt < retries - 1:
            time.sleep(0.4 * (attempt + 1))
    return None


def post_form(url: str, fields: dict, headers: dict | None = None,
              retries: int = 3, timeout: float = 30.0) -> dict | None:
    """POST multipart form（ibon 專用，見檔頭說明）。回 JSON 或 None。"""
    merged = {**XHR_HEADERS, **(headers or {})}
    files = {k: (None, str(v)) for k, v in fields.items()}
    for attempt in range(retries):
        try:
            res = requests.post(url, headers=merged, files=files, timeout=timeout)
            body = res.text.lstrip()
            if res.status_code == 200 and body[:1] in "{[":
                return res.json()
            log(f"[HTTP] POST {res.status_code} {url[:70]}")
        except Exception as exc:
            log(f"[HTTP] POST {type(exc).__name__} {url[:70]}")
        if attempt < retries - 1:
            time.sleep(0.4 * (attempt + 1))
    return None


def to_taipei(value, assume_utc: bool = False) -> datetime | None:
    """各家時間字串 → **naive 台北時間**，好跟 `taipei_now()` 直接比大小。

    三種格式都吃：
      遠大 `2026-09-21T12:00:00+08:00`（帶時區）
      KKTIX `2026-09-10T06:00:00Z`（UTC，要 +8）
      ibon  `2026-06-30T14:58:00`（沒時區，本來就是台北時間）

    `assume_utc` 給「沒帶時區但其實是 UTC」的來源用；預設 False = 當成台北時間。
    """
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        if not assume_utc:
            return dt
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TAIPEI).replace(tzinfo=None)
