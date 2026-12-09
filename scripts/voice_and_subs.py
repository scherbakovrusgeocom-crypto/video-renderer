
import asyncio
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("voice_and_subs")

RANVIK_BASE_URL = (os.getenv("RANVIK_BASE_URL") or "https://api.ranvik.ru/v1").rstrip("/")


def clean_spoken_text(raw_text: str) -> str:
    """Очищает текст озвучки и титров от JSON, разметки и служебных ключей."""
    if not raw_text:
        return ""

    text = str(raw_text)
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"\{.*?\}", " ", text, flags=re.DOTALL)
    text = re.sub(
        r"\b(title|scene_number|scene|visual_prompt|voiceover|caption|hook|cta)\s*[:=]\s*",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"[*_`#\[\]<>|]", " ", text)
    text = re.sub(r"[\"«»„“”]+", " ", text)
    text = re.sub(r"([а-яёa-z])([А-ЯЁA-Z])", r"\1 \2", text)
    text = re.sub(r"\s*-\s*", " - ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def get_audio_duration_sec(audio_path: str) -> float:
    """Возвращает длительность аудио- или видеофайла в секундах через ffprobe."""
    if not audio_path or not os.path.exists(audio_path):
        return 0.0
    try:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            audio_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode == 0 and res.stdout.strip():
            return max(0.1, float(res.stdout.strip()))
    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", audio_path, exc)
    return 0.0


def _make_silent_wav(out_path: str, duration_sec: float = 4.0) -> str:
    """Создаёт тихий WAV-файл как крайний аварийный резерв."""
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=mono",
        "-t",
        f"{max(0.5, duration_sec):.2f}",
        "-c:a",
        "pcm_s16le",
        out_path,
    ]
    subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    return out_path


def _extract_audio_url(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    for key in ("audio_url", "url", "download_url"):
        val = data.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
    items = data.get("data")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        for key in ("url", "audio_url"):
            val = items[0].get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
    return None


def _synth_ranvik_tts(text: str, out_path: str) -> bool:
    """Опциональная озвучка через xai-tts-runware на Ranvik, если явно включена."""
    if (os.getenv("USE_RANVIK_TTS") or "0").strip().lower() not in ("1", "true", "yes", "on"):
        return False

    api_key = (os.getenv("RANVIK_API_KEY") or "").strip()
    if not api_key:
        return False

    model = (os.getenv("RANVIK_TTS_MODEL") or "xai-tts-runware").strip()
    voice = (os.getenv("RANVIK_TTS_VOICE") or "auto").strip()
    lang = (os.getenv("RANVIK_TTS_LANG") or "ru").strip()
    fmt = (os.getenv("RANVIK_TTS_FORMAT") or "MP3").strip().upper()
    url = (os.getenv("RANVIK_TTS_URL") or f"{RANVIK_BASE_URL}/audio/speech").strip()

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "numberResults": 1,
        "outputType": "URL",
        "outputFormat": fmt,
        "async": False,
        "speech": {
            "text": text[:1500],
            "voice": voice,
            "language": lang,
        },
        "audioSettings": {
            "bitrate": 128,
            "sampleRate": 44100,
            "channels": 1,
        },
    }

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=45)
        if resp.status_code != 200:
            logger.warning("Ranvik TTS status %s: %s", resp.status_code, resp.text[:200])
            return False

        ctype = (resp.headers.get("Content-Type") or "").lower()
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        if "audio/" in ctype or "application/octet-stream" in ctype:
            Path(out_path).write_bytes(resp.content)
            return os.path.exists(out_path) and os.path.getsize(out_path) > 500

        data = resp.json()
        audio_url = _extract_audio_url(data)
        if audio_url:
            r2 = requests.get(audio_url, timeout=45)
            if r2.status_code == 200 and len(r2.content) > 500:
                Path(out_path).write_bytes(r2.content)
                return True
    except Exception as exc:
        logger.warning("Ranvik TTS failed: %s", exc)

    return False


async def _synth_edge_tts_async(text: str, out_path: str, voices: List[str], rate: str) -> bool:
    try:
        import edge_tts  # type: ignore
    except ImportError:
        return False

    for voice in voices:
        try:
            communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
            await communicate.save(out_path)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 200:
                return True
        except Exception as exc:
            logger.warning("edge-tts failed for voice=%s: %s", voice, exc)
    return False


def _synth_edge_tts(text: str, out_path: str, voices: List[str], rate: str = "+0%") -> bool:
    """Запускает edge-tts безопасно даже при активном event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, _synth_edge_tts_async(text, out_path, voices, rate)).result()

    return asyncio.run(_synth_edge_tts_async(text, out_path, voices, rate))


def _synth_gtts(text: str, out_path: str, lang: str = "ru") -> bool:
    """Резервная озвучка через gTTS."""
    try:
        from gtts import gTTS  # type: ignore

        tts = gTTS(text=text, lang=lang, slow=False)
        tts.save(out_path)
        return os.path.exists(out_path) and os.path.getsize(out_path) > 200
    except Exception as exc:
        logger.warning("gTTS fallback failed: %s", exc)
        return False


def synthesize_voiceover(
    text: str,
    out_path: str,
    min_duration_sec: float = 3.5,
    voices: Optional[List[str]] = None,
    rate: str = "+0%",
) -> Tuple[str, float, str]:
    """Генерирует озвучку сцены и возвращает (путь_к_файлу, длительность_сек, движок)."""
    cleaned = clean_spoken_text(text) or "Продолжаем обзор"
    voice_list = voices or [
        os.environ.get("EDGE_TTS_VOICE", "ru-RU-DmitryNeural"),
        "ru-RU-SvetlanaNeural",
    ]
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)

    if _synth_ranvik_tts(cleaned, out_path):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            return out_path, dur, "ranvik_tts"

    if _synth_edge_tts(cleaned, out_path, voice_list, rate=rate):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            return out_path, dur, "edge-tts"

    if _synth_gtts(cleaned, out_path, lang="ru"):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            return out_path, dur, "gTTS"

    fallback_dur = max(float(min_duration_sec), 4.0)
    _make_silent_wav(out_path, duration_sec=fallback_dur)
    return out_path, get_audio_duration_sec(out_path) or fallback_dur, "silence_fallback"


def wrap_subtitle_lines(text: str, max_chars_per_line: int = 24, max_lines: int = 2) -> str:
    """Форматирует титры в короткие читаемые строки без склеек и лишних символов."""
    cleaned = clean_spoken_text(text).upper()
    if not cleaned:
        return ""

    words = cleaned.split()
    lines: List[str] = []
    current = ""

    for word in words:
        candidate = f"{current} {word}".strip() if current else word
        if len(candidate) <= max_chars_per_line:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
            if len(lines) >= max_lines:
                break

    if current and len(lines) < max_lines:
        lines.append(current)

    return "\n".join(lines[:max_lines])
    
    def get_audio_duration(path: str, fallback: float = 6.0) -> float:
    """Совместимость со старыми вызовами: возвращает длительность медиафайла в секундах."""
    dur = get_audio_duration_sec(path)
    if dur > 0:
        return dur
    return float(fallback)