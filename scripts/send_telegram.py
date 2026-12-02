import json
import os
import subprocess
import sys
import requests


def _clean_env(name):
    val = os.environ.get(name, "")
    return str(val or "").strip().strip('"').strip("'")


def _normalize_chat_id(raw_chat_id):
    s = str(raw_chat_id or "").strip()
    if not s:
        return ""
    if s.lstrip("-").isdigit():
        try:
            return int(s)
        except ValueError:
            return s
    return s


def _get_duration(mp4_path):
    try:
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                mp4_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            return f"{float(r.stdout.strip()):.1f}s"
    except Exception:
        pass
    return "n/a"


def _resolve_paths(arg1, arg2):
    a1, a2 = str(arg1 or "").strip(), str(arg2 or "").strip()
    if a1.lower().endswith(".mp4") or a2.lower().endswith(".json"):
        return a1, a2
    return a2, a1


def main():
    if len(sys.argv) < 3:
        raise RuntimeError(
            "Usage: python3 scripts/send_telegram.py <output.mp4> <payload.json>"
        )

    mp4_path, payload_path = _resolve_paths(sys.argv[1], sys.argv[2])

    token = _clean_env("TELEGRAM_BOT_TOKEN")
    raw_chat_id = _clean_env("TELEGRAM_CHAT_ID")
    chat_id = _normalize_chat_id(raw_chat_id)

    print(
        f"Telegram config check: token_len={len(token)}, chat_id={chat_id!r}, mp4={mp4_path!r}"
    )

    if not token or ":" not in token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is missing or invalid (expected format <bot_id>:<hash>)"
        )
    if not chat_id:
        raise RuntimeError("TELEGRAM_CHAT_ID is missing or empty")

    if not os.path.exists(mp4_path) or os.path.getsize(mp4_path) < 1024:
        raise RuntimeError(f"MP4 file not found or empty: {mp4_path}")

    payload = {}
    if payload_path and os.path.exists(payload_path):
        try:
            with open(payload_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as e:
            print(f"Warning: could not parse payload {payload_path}: {e}")

    scenario = (
        payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    )
    title = scenario.get("title") or payload.get("source_input") or "Видео"
    scenes = (
        scenario.get("scenes") if isinstance(scenario.get("scenes"), list) else []
    )
    row_num = payload.get("row_number") or payload.get("row") or "?"
    dur_str = _get_duration(mp4_path)
    size_mb = os.path.getsize(mp4_path) / (1024 * 1024)

    caption = (
        f"🎬 {title}\n"
        f"Строка: #{row_num} | Сцен: {len(scenes)} | Длительность: {dur_str} | {size_mb:.1f} MB"
    )[:1024]

    base_url = f"https://api.telegram.org/bot{token}"

    # 1. Пробуем отправить как видео (sendVideo)
    with open(mp4_path, "rb") as f:
        resp = requests.post(
            f"{base_url}/sendVideo",
            data={
                "chat_id": str(chat_id),
                "caption": caption,
                "supports_streaming": "true",
            },
            files={"video": (os.path.basename(mp4_path), f, "video/mp4")},
            timeout=180,
        )

    if resp.status_code == 200:
        print("Sent video via sendVideo successfully:", caption)
        return

    print(f"sendVideo returned {resp.status_code}: {resp.text}")

    # 2. Запасной вариант — отправить файл как документ (sendDocument)
    with open(mp4_path, "rb") as f:
        doc_resp = requests.post(
            f"{base_url}/sendDocument",
            data={
                "chat_id": str(chat_id),
                "caption": caption,
            },
            files={"document": (os.path.basename(mp4_path), f, "video/mp4")},
            timeout=180,
        )

    if doc_resp.status_code == 200:
        print("Sent video via sendDocument fallback successfully:", caption)
        return

    raise RuntimeError(
        f"Telegram send failed. sendVideo ({resp.status_code}): {resp.text} | "
        f"sendDocument ({doc_resp.status_code}): {doc_resp.text}"
    )


if __name__ == "__main__":
    main()