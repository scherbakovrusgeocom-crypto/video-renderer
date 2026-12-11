import json
import os
import sys
from pathlib import Path
import requests


def _resolve_video_path(arg_path: str | None) -> Path:
    candidates = []
    if arg_path:
        candidates.append(Path(arg_path))
    candidates.extend([Path("work/output.mp4"), Path("output/final_9x16.mp4")])
    for p in candidates:
        if p.exists() and p.is_file() and p.stat().st_size > 1024:
            return p
    raise RuntimeError(
        "Rendered video file is missing or empty (checked work/output.mp4 and output/final_9x16.mp4)"
    )


def main() -> None:
    video_arg = sys.argv[1] if len(sys.argv) > 1 else None
    payload_arg = sys.argv[2] if len(sys.argv) > 2 else "work/payload.json"

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing in environment")

    video_path = _resolve_video_path(video_arg)
    payload_path = Path(payload_arg)

    payload: dict = {}
    if payload_path.exists() and payload_path.is_file():
        try:
            raw = json.loads(payload_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else raw
        except Exception as exc:
            print(f"[send_telegram] Warning: could not parse payload ({exc})")

    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    row_num = payload.get("sheet_row") or payload.get("row_id") or "?"
    title = (
        scenario.get("title")
        or payload.get("title")
        or payload.get("idea")
        or payload.get("topic")
        or payload.get("source_input")
        or "Готовый ролик"
    )

    caption = f"🎬 Видео готово (строка №{row_num})\n📌 {title}"[:1000]

    url = f"https://api.telegram.org/bot{token}/sendVideo"
    with video_path.open("rb") as vf:
        resp = requests.post(
            url,
            data={"chat_id": chat_id, "caption": caption},
            files={"video": (video_path.name, vf, "video/mp4")},
            timeout=180,
        )

    if resp.status_code != 200:
        raise RuntimeError(f"Telegram sendVideo failed ({resp.status_code}): {resp.text[:500]}")

    print(f"Video sent to Telegram successfully: {video_path} ({video_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
