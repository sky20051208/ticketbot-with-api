"""一次性上傳常駐素材（教學影片/縮圖）給 LineBotWorker 當圖床/影片庫。

跟 line_push.py 的結帳截圖不一樣：那個是每次搶到票才上傳、1 小時後過期；
這個是固定檔名、長期提供（見 LineBotWorker/schema.sql 的 assets 表），上傳一次就好，
之後 index.js 用同一個 name 的 URL 回給客人。

用法（專案根目錄）：
    python -m LineBot.upload_asset <name> <檔案路徑>
例：
    python -m LineBot.upload_asset tixuisid_tutorial.mp4 scratchpad/tixuisid_tutorial.mp4
    python -m LineBot.upload_asset tixuisid_tutorial_preview.jpg scratchpad/preview.jpg
"""
import mimetypes
import sys

import requests

import config


def main():
    if len(sys.argv) != 3:
        print("用法: python -m LineBot.upload_asset <name> <檔案路徑>")
        sys.exit(1)
    name, path = sys.argv[1], sys.argv[2]
    if not config.LINE_WORKER_URL:
        print("[ERROR] config.py 沒設定 LINE_WORKER_URL")
        sys.exit(1)

    content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with open(path, "rb") as f:
        data = f.read()
    print(f"[UPLOAD] {path} ({len(data)} bytes, {content_type}) -> assets/{name}")

    res = requests.put(
        f"{config.LINE_WORKER_URL}/assets/{name}",
        headers={"X-Admin-Key": config.LINE_WORKER_ADMIN_KEY, "Content-Type": content_type},
        data=data,
    )
    if res.status_code != 200:
        print(f"[ERROR] HTTP {res.status_code}: {res.text[:300]}")
        sys.exit(1)
    print(f"[UPLOAD] 完成: {res.json()}")
    print(f"[UPLOAD] 公開網址: {config.LINE_WORKER_URL}/assets/{name}")


if __name__ == "__main__":
    main()
