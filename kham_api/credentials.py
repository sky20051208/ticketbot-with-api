"""寬宏帳密：從客人在 LINE 填的表單抓（LineBotWorker 的 D1），不存在本機。

寬宏的登入態是 session cookie、profile 存不住，bot 每次啟動要自己登入。帳密不落地：
卡片選的 profile 記著它屬於哪位客人（customer_form.read_owner），啟動時打 Worker 取他的訂單，挑寬宏那筆
（同客人有多場寬宏時，活動 PRODUCT_ID 對得上的優先）的「帳號」「密碼」。
沒選客人 / 沒填 / 連不上就回 None，退回手動登入。
"""
import customer_form


def from_customer(user_id: str, product_id: str = "") -> tuple[str, str] | None:
    """回 (帳號, 密碼)；沒有可用的回 None。"""
    return customer_form.login_pair(customer_form.pick(customer_form.fetch(user_id), "kham", product_id))
