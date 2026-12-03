"""跨次執行的快取：把「開賣前拿不到、開賣後才學到」的場次代碼留在 profiles/acc_N/。

**為什麼需要**：ibon 在 `CanBuy=false`（還沒開賣）時 `GetGameInfoList` 的 `Href` 是 null，
而那是全站唯一吐 `PERFORMANCE_ID` 的地方（見套件 docstring）。所以第一次跑一定要在
T-0 多花一發偵測去等 `Href` 冒出來；**存下來之後，下一次（加場、第二輪、清票重啟）
就能直接打票區頁**，省掉那一跳。

跟 tixcraftapi/cache.py 同一個設計：只在活動對得上時採用，內容過期不用特別判斷 ——
打過去會拿到空票區 / 錯誤頁，主迴圈自己會退回 GetGameInfoList 重新學一份。
"""
import json
import os

_EMPTY = {"performance_id": "", "product_id": "", "page": ""}


def cache_path(base_dir: str, acc_id: int) -> str:
    return os.path.join(base_dir, "profiles", f"acc_{acc_id}", "ibon_cache.json")


def load(path: str, activity_id: str, date_keyword: str) -> dict:
    """回 `{performance_id, product_id, page}`；沒檔案 / 不是同一個活動或場次 → 空的。

    `date_keyword` 也要對得上 —— 使用者換了場次關鍵字就代表想買的場次變了，
    照舊用上次那個 PERFORMANCE_ID 等於無視新設定買錯場。
    讀檔失敗一律當沒有：這只是加速用的，不能因為它壞掉就讓 bot 起不來。
    """
    if not os.path.exists(path):
        return dict(_EMPTY)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"[CACHE] 快取讀取失敗，當作沒有（{type(e).__name__}）")
        return dict(_EMPTY)
    if str(data.get("activity_id", "")) != str(activity_id) \
            or data.get("date_keyword", "") != date_keyword:
        return dict(_EMPTY)
    return {"performance_id": data.get("performance_id", ""),
            "product_id": data.get("product_id", ""),
            "page": data.get("page", "")}


def save(path: str, activity_id: str, date_keyword: str,
         performance_id: str, product_id: str, page: str) -> None:
    if not performance_id:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"activity_id": str(activity_id), "date_keyword": date_keyword,
                       "performance_id": performance_id, "product_id": product_id,
                       "page": page}, f, ensure_ascii=False, indent=1)
    except OSError as e:
        print(f"[CACHE] 寫入失敗（不致命）: {e}")
