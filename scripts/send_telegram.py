import json
import os
import subprocess
import sys
import requests


def _get_duration(mp4_path):
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                mp4_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if r.returncode == 0:
            return f"{float(r.stdout.strip()):.1f}s"
    except Exception:
        pass
    return "n/a"


def _resolve_paths(arg1, arg2):
    a1, a2 = arg1.strip(), arg2.strip()
    if a1.lower().endswith(".mp4") or a2.lower().endswith(".json"):
        return a1, a2
    return a2, a1


def main():
    if len(sys.argv) < 3:
        raise RuntimeError("Usage: python3 scripts/send_telegram.py <output.mp4> <payload.json>")

    mp4_path, payload_path = _resolve_paths(sys.argv[1], sys.argv[2])

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing")

    if not os.path.exists(mp4_path) or os.path.getsize(mp4_path) < 1024:
        raise RuntimeError(f"MP4 file not found or empty: {mp4_path}")

    payload = {}
    if os.path.exists(payload_path):
        with open(payload_path, "r", encoding="utf-8") as f:
            payload = json.load(f)

    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    title = scenario.get("title") or payload.get("source_input") or "Видео"
    scenes = scenario.get("scenes") if isinstance(scenario.get("scenes"), list) else []
    row_num = payload.get("row_number") or payload.get("row") or "?"
    dur_str = _get_duration(mp4_path)
    size_mb = os.path.getsize(mp4_path) / (1024 * 1024)

    caption = (
        f"🎬 {title}\n"
        f"Строка: #{row_num} | Сцен: {len(scenes)} | Длительность: {dur_str} | {size_mb:.1f} MB"
    )[:1024]

    url = f"https://api.telegram.org/bot{token}/sendVideo"
    with open(mp4_path, "rb") as f:
        resp = requests.post(
            url,
            data={
                "chat_id": chat_id,
                "caption": caption,
                "supports_streaming": "true",
            },
            files={"video": (os.path.basename(mp4_path), f, "video/mp4")},
            timeout=120,
        )

    if resp.status_code != 200:
        raise RuntimeError(f"Telegram sendVideo failed ({resp.status_code}): {resp.text}")

    print("Sent video to Telegram successfully:", caption)


if __name__ == "__main__":
    main()