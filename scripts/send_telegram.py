import json
import os
import sys
import requests


def main():
    if len(sys.argv) < 3:
        raise RuntimeError("Usage: python3 scripts/send_telegram.py <video.mp4> <payload.json>")

    video_path = sys.argv[1]
    payload_path = sys.argv[2]

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing in environment")

    with open(payload_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    row_num = payload.get("sheet_row") or payload.get("row_id") or "?"
    title = scenario.get("title") or payload.get("source_input") or "Готовый ролик"

    caption = f"🎬 Видео готово (строка №{row_num})\n📌 {title}"[:1000]

    url = f"https://api.telegram.org/bot{token}/sendVideo"
    with open(video_path, "rb") as vf:
        resp = requests.post(
            url,
            data={"chat_id": chat_id, "caption": caption, "supports_streaming": "true"},
            files={"video": (os.path.basename(video_path), vf, "video/mp4")},
            timeout=180,
        )

    if resp.status_code != 200:
        raise RuntimeError(f"Telegram sendVideo failed ({resp.status_code}): {resp.text}")

    print("Video sent to Telegram successfully.")


if __name__ == "__main__":
    main()
