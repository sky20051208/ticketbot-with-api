"""從 LineBotWorker（D1）取客人在 LINE 填的表單。自動登入用：帳密不存本機，現抓現用。

一位客人可以有多筆訂單（同時登記寬宏跟拓元，帳密各自不同），所以這裡回「訂單表單的清單」，
再由 pick() 依平台（和活動）挑出對應那筆。
"""
import json
import os
import re

import requests

import config

_PLATFORM_URL = {
    "tixcraft": r"tixcraft\.com",
    "kham": r"kham\.com\.tw",
    "ticketplus": r"ticketplus\.com\.tw",
    "kktix": r"kktix\.(com|cc)",
    "ibon": r"ibon\.com\.tw",
}
_PLATFORM_HOW = {"tixcraft": "拓元", "kham": "寬宏", "ticketplus": "遠大", "kktix": "kktix", "ibon": "ibon"}


def fetch(user_id: str) -> list[dict]:
    """這位客人所有訂單的表單（沒選客人 / 沒訂單回 []）。連不上讓錯誤浮出來。"""
    if not user_id or not config.LINE_WORKER_URL:
        return []
    res = requests.get(f"{config.LINE_WORKER_URL}/api/customers",
                       headers={"X-Admin-Key": config.LINE_WORKER_ADMIN_KEY}, timeout=8)
    res.raise_for_status()
    for c in res.json():
        if c.get("user_id") == user_id:
            orders = [o.get("form") or {} for o in (c.get("orders") or [])]
            return orders or ([c["form"]] if c.get("form") else [])
    return []


def _is_platform(form: dict, platform: str) -> bool:
    if re.search(_PLATFORM_URL[platform], form.get("活動網址") or "", re.I):
        return True
    return _PLATFORM_HOW[platform].lower() in (form.get("登入方式") or "").lower()


def pick(forms: list[dict], platform: str, slug: str = "") -> dict | None:
    """挑出該平台、有帳密的那筆訂單；同平台有多筆時，活動網址含 slug 的優先。"""
    mine = [f for f in forms if _is_platform(f, platform) and login_pair(f)]
    if slug:
        mine.sort(key=lambda f: slug not in (f.get("活動網址") or ""))
    return mine[0] if mine else None


def login_pair(form: dict | None) -> tuple[str, str] | None:
    """(帳號, 密碼)，任一空就 None。"""
    if not form:
        return None
    account, password = (form.get("帳號") or "").strip(), form.get("密碼") or ""
    return (account, password) if account and password else None


def is_fb(form: dict | None) -> bool:
    """客人登入方式是不是拓元的 FB（「拓元-fb」/ fb / facebook）。"""
    how = ((form or {}).get("登入方式") or "").lower()
    return "fb" in how or "facebook" in how or "臉書" in how


# ---- profile 記得它屬於哪位客人（只存 LINE userId，不存帳密）----
# 建立 Profile 時從客人卡片開 → 寫下 owner；搶票時選了這個 profile，就知道要抓誰的帳密自動登入。
OWNER_FILE = "customer.json"


def write_owner(profile_dir: str, user_id: str) -> None:
    os.makedirs(profile_dir, exist_ok=True)
    with open(os.path.join(profile_dir, OWNER_FILE), "w", encoding="utf-8") as f:
        json.dump({"user_id": user_id}, f)


def read_owner(profile_dir: str) -> str:
    """profile 所屬客人的 LINE userId；沒記錄（手動建的舊 profile）回空字串。"""
    try:
        with open(os.path.join(profile_dir, OWNER_FILE), encoding="utf-8") as f:
            return json.load(f).get("user_id", "")
    except (OSError, ValueError):
        return ""
