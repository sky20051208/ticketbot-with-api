"""LINE Rich Menu 設定 — 一次性帳號設定，讓客人底部有常駐選單可以點，不用手打字。

用法（專案根目錄）：python -m LineBot.setup_richmenu

用 Pillow 產生選單圖（2500x843，左右各半），呼叫 LINE Rich Menu
API 建立 + 上傳圖片 + 設成全體客人預設選單。
左半「搶票登記」動作是 type=message，點擊會送出跟客人手打「搶票」完全一樣的文字訊息，
直接吃 LineBotWorker 現有的關鍵字比對（見 index.js 的 TICKET_KEYWORDS），不用改 webhook 邏輯。
右半「分享我們」動作是 type=uri，連去 LINE 官方帳號的「推薦給朋友」分享頁
（`line.me/R/nv/recommendOA/`），純 LINE 內建功能、不會進 webhook，不用額外處理。
"""
import io
import sys

import requests
from PIL import Image, ImageDraw, ImageFont

import config

RICHMENU_API = "https://api.line.me/v2/bot/richmenu"
UPLOAD_API = "https://api-data.line.me/v2/bot/richmenu"

WIDTH, HEIGHT = 2500, 843
FONT_PATH = r"C:\Windows\Fonts\msjhbd.ttc"  # 微軟正黑體 Bold
LINE_OA_BASIC_ID = "@499rnwpv"  # 見 config.py 的 LINE 區塊 / memory project_line_oa


def _headers(content_type: str | None = None) -> dict:
    h = {"Authorization": f"Bearer {config.LINE_CHANNEL_ACCESS_TOKEN}"}
    if content_type:
        h["Content-Type"] = content_type
    return h


def _build_image() -> bytes:
    img = Image.new("RGB", (WIDTH, HEIGHT), "#2e7dd7")
    draw = ImageDraw.Draw(img)

    title_font = ImageFont.truetype(FONT_PATH, 90)
    sub_font = ImageFont.truetype(FONT_PATH, 42)

    half = WIDTH // 2
    draw.line([(half, 0), (half, HEIGHT)], fill="#ffffff", width=4)
    draw.rectangle([half, 0, WIDTH, HEIGHT], fill="#1f9d55")

    def center_text(cx: float, cy: float, text: str, font, fill="white"):
        bbox = draw.textbbox((0, 0), text, font=font)
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text((cx - w / 2 - bbox[0], cy - h / 2 - bbox[1]), text, font=font, fill=fill)

    center_text(half / 2, HEIGHT / 2 - 60, "搶票登記", title_font)
    center_text(half / 2, HEIGHT / 2 + 90, "點我取得填寫表單", sub_font)
    center_text(half + half / 2, HEIGHT / 2 - 60, "分享我們", title_font)
    center_text(half + half / 2, HEIGHT / 2 + 90, "推薦給朋友", sub_font)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not config.LINE_CHANNEL_ACCESS_TOKEN:
        print("[ERROR] config.py 缺 LINE_CHANNEL_ACCESS_TOKEN")
        sys.exit(1)

    half = WIDTH // 2
    body = {
        "size": {"width": WIDTH, "height": HEIGHT},
        "selected": True,
        "name": "搶票客服選單",
        "chatBarText": "點我開啟選單",
        "areas": [
            {
                "bounds": {"x": 0, "y": 0, "width": half, "height": HEIGHT},
                "action": {"type": "message", "label": "搶票登記", "text": "搶票"},
            },
            {
                "bounds": {"x": half, "y": 0, "width": WIDTH - half, "height": HEIGHT},
                "action": {"type": "uri", "label": "分享我們",
                           "uri": f"https://line.me/R/nv/recommendOA/{LINE_OA_BASIC_ID}"},
            },
        ],
    }

    print("[SETUP] 建立 rich menu...")
    res = requests.post(RICHMENU_API, headers=_headers("application/json"), json=body)
    if res.status_code != 200:
        print(f"[ERROR] 建立失敗 HTTP {res.status_code}: {res.text[:300]}")
        sys.exit(1)
    rich_menu_id = res.json()["richMenuId"]
    print(f"[SETUP] richMenuId = {rich_menu_id}")

    print("[SETUP] 產生圖片並上傳...")
    image_bytes = _build_image()
    res2 = requests.post(
        f"{UPLOAD_API}/{rich_menu_id}/content",
        headers=_headers("image/png"),
        data=image_bytes,
    )
    if res2.status_code != 200:
        print(f"[ERROR] 上傳圖片失敗 HTTP {res2.status_code}: {res2.text[:300]}")
        sys.exit(1)
    print("[SETUP] 圖片上傳完成")

    print("[SETUP] 設為全體客人預設選單...")
    res3 = requests.post(f"https://api.line.me/v2/bot/user/all/richmenu/{rich_menu_id}",
                         headers=_headers())
    if res3.status_code != 200:
        print(f"[ERROR] 設定預設選單失敗 HTTP {res3.status_code}: {res3.text[:300]}")
        sys.exit(1)

    print("[SETUP] 完成！客人的 LINE 聊天視窗底部現在會看到選單：左「搶票登記」、右「分享我們」。")


if __name__ == "__main__":
    main()
