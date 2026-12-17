"""寬宏帳密：從客人在 LINE 填的表單抓（LineBotWorker 的 D1），不存在本機。

寬宏的登入態是 session cookie、profile 存不住，bot 每次啟動要自己登入。帳密不落地：
GUI 卡片選了「客人」（config.LINE_USER_ID），啟動時打 Worker `/api/customers` 取表單的
「帳號」「密碼」。沒選客人 / 沒填 / 連不上就回 None，退回手動登入。
"""
import requests

import config


def from_customer(user_id: str) -> tuple[str, str] | None:
    """回 (帳號, 密碼)；沒有可用的回 None。"""
    if not user_id or not config.LINE_WORKER_URL:
        return None
    res = requests.get(f"{config.LINE_WORKER_URL}/api/customers",
                       headers={"X-Admin-Key": config.LINE_WORKER_ADMIN_KEY}, timeout=8)
    res.raise_for_status()
    for c in res.json():
        if c.get("user_id") == user_id:
            form = c.get("form") or {}
            account, password = (form.get("帳號") or "").strip(), form.get("密碼") or ""
            return (account, password) if account and password else None
    return None
