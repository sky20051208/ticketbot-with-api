# -*- coding: utf-8 -*-
"""磁碟快取：`scanner/.cache.json`，一個檔搞定，開網頁時能秒開。

**為什麼要分兩種 TTL**：一輪完整掃描的成本幾乎全在「逐場查詳情」——
KKTIX 300 發 `base_info`、ibon 每發 `GetDetailData` 300KB+，加起來 30~60 秒；
而活動清單（mainEvents / events.json / GetIndexData）才幾發。兩者變動速度也不同：

  `detail`（預設 6 小時）：**開賣時間幾乎不會變**，主辦排定了就是那個時間
  `list`（預設 30 分鐘）：新活動上架 / 下架，變動頻率高一點

所以網頁重整時只重跑清單，詳情能重用就重用 —— 這就是「減少要查的量」的地方。
真的要打掉重練（懷疑資料不對、活動改時間）就 `refresh=True`，整個 cache 跳過。

**快取不是共享狀態**：搶票流程一律不讀這裡，這支只服務掃描器自己。
"""
import json
import os
import threading
from datetime import timedelta

from timeWatcher import taipei_now

_DEFAULT_PATH = os.path.join(os.path.dirname(__file__), ".cache.json")

TTL_LIST = timedelta(minutes=30)
TTL_DETAIL = timedelta(hours=6)


class Cache:
    """key → {"at": 台北時間 ISO, "data": 任意 JSON}。整包讀進記憶體再整包寫回
    （幾百筆的量級，不值得為它上 sqlite）。"""

    def __init__(self, path: str = _DEFAULT_PATH, enabled: bool = True):
        self.path = path
        self.enabled = enabled
        self._lock = threading.Lock()     # 四個平台的 thread 會同時寫
        self._data: dict = {}
        self._dirty = False
        self._load()

    def _load(self):
        if not self.enabled or not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                self._data = json.load(fh)
        except Exception as exc:          # 壞檔就當沒有，不要讓掃描整個掛掉
            print(f"[CACHE] 讀取失敗（當成空的）: {type(exc).__name__}: {exc}")
            self._data = {}

    def get(self, key: str, ttl: timedelta):
        """沒命中 / 過期 / 停用都回 None。"""
        if not self.enabled:
            return None
        with self._lock:
            row = self._data.get(key)
        if not row:
            return None
        try:
            from datetime import datetime
            at = datetime.fromisoformat(row["at"])
        except Exception:
            return None
        return row.get("data") if taipei_now() - at <= ttl else None

    def set(self, key: str, data):
        if not self.enabled:
            return
        with self._lock:
            self._data[key] = {"at": taipei_now().isoformat(), "data": data}
            self._dirty = True

    def save(self):
        """掃描結束時呼叫一次。中途不寫檔 —— 併行時每筆都寫會變成 I/O 瓶頸。"""
        if not self.enabled or not self._dirty:
            return
        with self._lock:
            try:
                with open(self.path, "w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, ensure_ascii=False)
                self._dirty = False
            except Exception as exc:
                print(f"[CACHE] 寫入失敗: {type(exc).__name__}: {exc}")

    def clear(self):
        with self._lock:
            self._data = {}
            self._dirty = True

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._data), "path": self.path}


# 停用版：`refresh=True` 時整條路徑不用再到處判斷 if cache
DISABLED = Cache(enabled=False)
