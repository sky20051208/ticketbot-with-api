"""從 LineBotWorker（D1）取客人在 LINE 填的表單。自動登入用：帳密不存本機，現抓現用。"""
import requests

import config


def fetch(user_id: str) -> dict | None:
    """回表單 dict（帳號 / 密碼 / 登入方式 …）；沒選客人 / 沒表單回 None。連不上讓錯誤浮出來。"""
    if not user_id or not config.LINE_WORKER_URL:
        return None
    res = requests.get(f"{config.LINE_WORKER_URL}/api/customers",
                       headers={"X-Admin-Key": config.LINE_WORKER_ADMIN_KEY}, timeout=8)
    res.raise_for_status()
    for c in res.json():
        if c.get("user_id") == user_id:
            return c.get("form") or None
    return None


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
