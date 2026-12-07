import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
import requests


def _parse_args(argv: list[str]) -> Tuple[Path, Path]:
    video_path: Optional[Path] = None
    payload_path: Optional[Path] = None

    for arg in argv[1:]:
        p = Path(arg)
        if p.suffix.lower() == ".mp4":
            video_path = p
        elif p.suffix.lower() == ".json":
            payload_path = p

    if video_path is None:
        for candidate in (Path("work/output.mp4"), Path("output/final_9x16.mp4")):
            if candidate.exists():
                video_path = candidate
                break
    if payload_path is None:
        payload_path = Path("work/payload.json")

    return video_path or Path("work/output.mp4"), payload_path


def _load_payload(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        if isinstance(raw, dict):
            if isinstance(raw.get("client_payload"), dict):
                return raw["client_payload"]
            return raw
    except Exception:
        pass
    return {}


def _send_text(token: str, chat_id: str, text: str) -> None:
    if not text.strip():
        return
    requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={
            "chat_id": chat_id,
            "text": text[:3900],
            "disable_web_page_preview": "true",
        },
        timeout=60,
    ).raise_for_status()


def main() -> None:
    video_path, payload_path = _parse_args(sys.argv)

    if not video_path.exists() or video_path.stat().st_size < 1000:
        raise RuntimeError(f"Rendered video not found or empty: {video_path}")

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        print("[send_telegram] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set — skipping Telegram send.")
        return

    payload = _load_payload(payload_path)
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}

    row_num = payload.get("sheet_row") or payload.get("row_id") or "?"
    mode = str(payload.get("mode") or payload.get("content_mode") or scenario.get("mode") or "cinema_story").strip()
    title = str(scenario.get("title") or payload.get("source_input") or "Готовый материал").strip()
    scenes = scenario.get("scenes") if isinstance(scenario.get("scenes"), list) else []

    caption = (
        f"🎬 Видео готово (строка №{row_num} | режим: {mode})\n"
        f"📌 {title}\n"
        f"🎞 Сцен: {len(scenes) if scenes else 'авто'}"
    )[:1000]

    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "✅ Одобрить", "callback_data": f"APPROVE:{row_num}"},
                {"text": "🔄 Переделать", "callback_data": f"REWRITE:{row_num}"},
            ],
            [
                {"text": "📝 Описание и хэштеги", "callback_data": f"META:{row_num}"},
            ],
        ]
    }

    with video_path.open("rb") as vf:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendVideo",
            data={
                "chat_id": chat_id,
                "caption": caption,
                "reply_markup": json.dumps(reply_markup, ensure_ascii=False),
            },
            files={"video": (video_path.name, vf, "video/mp4")},
            timeout=180,
        )

    if resp.status_code != 200:
        raise RuntimeError(f"Telegram sendVideo failed ({resp.status_code}): {resp.text}")

    # Если SEO-описание/хэштеги уже пришли в payload, сразу вышлем удобным блоком следом
    meta_block = (
        payload.get("seo_pack")
        or scenario.get("seo_pack")
        or scenario.get("descriptions")
        or ""
    )
    if isinstance(meta_block, dict):
        lines = []
        for k, v in meta_block.items():
            if v:
                lines.append(f"[{k}]\n{v}")
        meta_text = "\n\n".join(lines)
    else:
        meta_text = str(meta_block or "").strip()

    if meta_text:
        _send_text(token, chat_id, f"📝 Описание и хэштеги (строка №{row_num}):\n\n{meta_text}")

    print("[send_telegram] Video sent to Telegram successfully.")


if __name__ == "__main__":
    main()
