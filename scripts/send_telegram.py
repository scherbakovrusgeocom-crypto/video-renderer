import json
import os
import subprocess
import sys
import time
import requests


def _clean_env(*names):
    for name in names:
        val = os.environ.get(name, "")
        cleaned = str(val or "").strip().strip('"').strip("'")
        if cleaned:
            return cleaned
    return ""


def _normalize_chat_id(raw_chat_id):
    s = str(raw_chat_id or "").strip()
    if not s:
        return ""
    if s.startswith("@"):
        return s
    if s.lstrip("-").isdigit():
        return s
    return s


def _probe_video_meta(mp4_path):
    meta = {"duration": 0, "width": 1080, "height": 1920}
    try:
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:format=duration",
                "-of",
                "json",
                mp4_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            data = json.loads(r.stdout)
            fmt = data.get("format") or {}
            streams = data.get("streams") or []
            if fmt.get("duration"):
                meta["duration"] = int(round(float(fmt["duration"])))
            if streams:
                if streams[0].get("width"):
                    meta["width"] = int(streams[0]["width"])
                if streams[0].get("height"):
                    meta["height"] = int(streams[0]["height"])
    except Exception:
        pass
    return meta


def _compress_if_needed(mp4_path, max_mb=48.0):
    size_mb = os.path.getsize(mp4_path) / (1024 * 1024)
    if size_mb <= max_mb:
        return mp4_path

    print(f"Video size {size_mb:.1f}MB exceeds {max_mb}MB limit, compressing...")
    compressed_path = mp4_path.replace(".mp4", "_tg.mp4")
    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            mp4_path,
            "-c:v",
            "libx264",
            "-crf",
            "28",
            "-preset",
            "fast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            compressed_path,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode == 0 and os.path.exists(compressed_path) and os.path.getsize(compressed_path) > 1024:
        return compressed_path
    return mp4_path


def _resolve_paths(args):
    mp4_path = ""
    payload_path = ""
    for arg in args:
        a = str(arg or "").strip()
        if a.lower().endswith(".mp4") and not mp4_path:
            mp4_path = a
        elif a.lower().endswith(".json") and not payload_path:
            payload_path = a
    if not mp4_path and len(args) >= 1:
        mp4_path = str(args[0]).strip()
    if not payload_path and len(args) >= 2:
        payload_path = str(args[1]).strip()
    return mp4_path, payload_path


def _verify_bot(base_url):
    try:
        r = requests.get(f"{base_url}/getMe", timeout=20)
        if r.status_code == 200:
            bot_user = ((r.json().get("result") or {}).get("username")) or "unknown"
            print(f"Telegram bot verified: @{bot_user}")
            return
        raise RuntimeError(f"Telegram getMe failed ({r.status_code}): {r.text}")
    except requests.RequestException as e:
        raise RuntimeError(f"Telegram network error on getMe: {e}") from e


def _post_with_retries(url, data, file_field, file_path, attempts=3):
    last_resp = None
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            with open(file_path, "rb") as f:
                resp = requests.post(
                    url,
                    data=data,
                    files={file_field: (os.path.basename(file_path), f, "video/mp4")},
                    timeout=180,
                )
            if resp.status_code == 200:
                return resp
            last_resp = resp
            print(f"Attempt {attempt}/{attempts} to {url} returned {resp.status_code}: {resp.text}")
        except Exception as e:
            last_err = e
            print(f"Attempt {attempt}/{attempts} to {url} raised {type(e).__name__}: {e}")
        if attempt < attempts:
            time.sleep(2 * attempt)
    if last_resp is not None:
        return last_resp
    raise RuntimeError(f"Request to {url} failed after {attempts} attempts: {last_err}")


def main():
    if len(sys.argv) < 2:
        raise RuntimeError("Usage: python3 scripts/send_telegram.py <output.mp4> [payload.json]")

    mp4_path, payload_path = _resolve_paths(sys.argv[1:])

    payload = {}
    if payload_path and os.path.exists(payload_path):
        try:
            with open(payload_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as e:
            print(f"Warning: could not parse payload {payload_path}: {e}")

    token = _clean_env("TELEGRAM_BOT_TOKEN", "TG_BOT_TOKEN")
    raw_chat_id = _clean_env("TELEGRAM_CHAT_ID", "TG_CHAT_ID") or str(payload.get("chat_id") or "")
    chat_id = _normalize_chat_id(raw_chat_id)

    print(f"Telegram config check: token_len={len(token)}, chat_id={chat_id!r}, mp4={mp4_path!r}")

    if not token or ":" not in token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing or invalid (expected format <bot_id>:<hash>)")
    if not chat_id:
        raise RuntimeError("TELEGRAM_CHAT_ID is missing or empty")
    if not mp4_path or not os.path.exists(mp4_path) or os.path.getsize(mp4_path) < 1024:
        raise RuntimeError(f"MP4 file not found or empty: {mp4_path}")

    base_url = f"https://api.telegram.org/bot{token}"
    _verify_bot(base_url)

    ready_mp4 = _compress_if_needed(mp4_path)
    meta = _probe_video_meta(ready_mp4)
    size_mb = os.path.getsize(ready_mp4) / (1024 * 1024)

    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    title = str(scenario.get("title") or payload.get("source_input") or "Видео").strip()
    scenes = scenario.get("scenes") if isinstance(scenario.get("scenes"), list) else []
    row_num = payload.get("row_number") or payload.get("row") or "?"
    dur_str = f"{meta['duration']}s" if meta["duration"] > 0 else "n/a"

    caption = (
        f"🎬 {title}\n"
        f"Строка: #{row_num} | Сцен: {len(scenes)} | Длительность: {dur_str} | {size_mb:.1f} MB"
    )[:1024]

    video_data = {
        "chat_id": chat_id,
        "caption": caption,
        "supports_streaming": "true",
        "width": str(meta["width"]),
        "height": str(meta["height"]),
    }
    if meta["duration"] > 0:
        video_data["duration"] = str(meta["duration"])

    resp = _post_with_retries(f"{base_url}/sendVideo", video_data, "video", ready_mp4)
    if resp.status_code == 200:
        print("Sent video via sendVideo successfully")
        return

    doc_resp = _post_with_retries(
        f"{base_url}/sendDocument",
        {"chat_id": chat_id, "caption": caption},
        "document",
        ready_mp4,
    )
    if doc_resp.status_code == 200:
        print("Sent video via sendDocument fallback successfully")
        return

    raise RuntimeError(
        f"Telegram send failed. sendVideo ({resp.status_code}): {resp.text} | "
        f"sendDocument ({doc_resp.status_code}): {doc_resp.text}"
    )


if __name__ == "__main__":
    main()
