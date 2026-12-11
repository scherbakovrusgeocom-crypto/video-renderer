import asyncio
import concurrent.futures
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

import requests

logger = logging.getLogger("voice_and_subs")

# --- Настройки Ranvik API / Fish Audio ---
RANVIK_API_KEY = os.environ.get("RANVIK_API_KEY", "")
RANVIK_BASE_URL = "https://api.ranvik.ru/v1"
# Голос по умолчанию из документации (b347db033a6549378b48d00acb0d06cd)
FISH_VOICE_ID = os.environ.get("FISH_VOICE_ID", "b347db033a6549378b48d00acb0d06cd")


def clean_spoken_text(raw_text: str) -> str:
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
    if not audio_path or not os.path.exists(audio_path):
        return 0.0
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                audio_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            return max(0.1, float(res.stdout.strip()))
    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", audio_path, exc)
    return 0.0


def get_audio_duration(path: str, fallback: float = 6.0) -> float:
    dur = get_audio_duration_sec(path)
    return dur if dur > 0 else float(fallback)


def _make_silent_wav(out_path: str, duration_sec: float = 4.0) -> str:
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


# --- Интеграция с Ranvik API (Fish Audio) ---

def _synth_fish_audio(text: str, out_path: str, voice_id: str) -> bool:
    if not RANVIK_API_KEY:
        logger.warning("RANVIK_API_KEY is not set. Skipping Fish Audio.")
        return False

    url = f"{RANVIK_BASE_URL}/audio/speech"
    headers = {
        "Authorization": f"Bearer {RANVIK_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "fish-audio-s2-1-pro",
        "outputFormat": "MP3",
        "deliveryMethod": "sync",
        "speech": {
            "text": text,
            "voice": voice_id,
            "speed": 1.0,
        },
    }

    try:
        logger.info("Requesting Fish Audio TTS for text: %s...", text[:30])
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        
        if resp.status_code != 200:
            logger.warning("Fish Audio API error %d: %s", resp.status_code, resp.text[:200])
            return False

        # Ranvik (OpenAI-compatible) возвращает бинарный MP3 в теле ответа
        with open(out_path, "wb") as f:
            f.write(resp.content)

        if os.path.exists(out_path) and os.path.getsize(out_path) > 500:
            return True
            
    except Exception as exc:
        logger.warning("Fish Audio request failed: %s", exc)
    
    return False


# --- Fallback на Edge-TTS ---

def _normalize_rate(rate: str) -> str:
    if not isinstance(rate, str):
        return "+0%"
    r = rate.strip()
    if not r:
        return "+0%"
    if r.startswith(("+", "-")):
        return r if r.endswith("%") else f"{r}%"
    try:
        val = int(float(r))
        return f"{val:+d}%"
    except ValueError:
        return "+0%"


async def _synth_edge_tts_async(text: str, out_path: str, voices: List[str], rate: str) -> bool:
    try:
        import edge_tts
    except ImportError:
        logger.warning("edge-tts package is not installed")
        return False

    safe_rate = _normalize_rate(rate)
    for voice in voices:
        try:
            communicate = edge_tts.Communicate(text=text, voice=voice, rate=safe_rate)
            await communicate.save(out_path)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 200:
                return True
        except Exception as exc:
            logger.warning("edge-tts failed for voice=%s: %s", voice, exc)
    return False


def _synth_edge_tts(text: str, out_path: str, voices: List[str], rate: str = "+0%") -> bool:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(
                asyncio.run,
                _synth_edge_tts_async(text, out_path, voices, rate),
            ).result()

    return asyncio.run(_synth_edge_tts_async(text, out_path, voices, rate))


def _synth_gtts(text: str, out_path: str, lang: str = "ru") -> bool:
    try:
        from gtts import gTTS
        tts = gTTS(text=text, lang=lang, slow=False)
        tts.save(out_path)
        return os.path.exists(out_path) and os.path.getsize(out_path) > 200
    except Exception as exc:
        logger.warning("gTTS fallback failed: %s", exc)
        return False


# --- Главная функция синтеза ---

def synthesize_voiceover(
    text: str,
    out_path: str,
    min_duration_sec: float = 3.5,
    voices: Optional[List[str]] = None,
    rate: str = "+0%",
) -> Tuple[str, float, str]:
    cleaned = clean_spoken_text(text) or "Продолжаем обзор"
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)

    # 1. Пробуем Fish Audio (Ranvik API)
    if _synth_fish_audio(cleaned, out_path, FISH_VOICE_ID):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            logger.info("Voice generated successfully via Fish Audio.")
            return out_path, dur, "fish-audio"

    # 2. Если Fish Audio не сработал, пробуем edge-tts
    logger.info("Falling back to edge-tts...")
    voice_list = voices or [
        os.environ.get("EDGE_TTS_VOICE", "ru-RU-DmitryNeural"),
        "ru-RU-SvetlanaNeural",
    ]
    if _synth_edge_tts(cleaned, out_path, voice_list, rate=rate):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            return out_path, dur, "edge-tts"

    # 3. Fallback на gTTS
    if _synth_gtts(cleaned, out_path, lang="ru"):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            return out_path, dur, "gTTS"

    # 4. Последний рубеж - тишина
    fallback_dur = max(float(min_duration_sec), 4.0)
    _make_silent_wav(out_path, duration_sec=fallback_dur)
    return out_path, get_audio_duration_sec(out_path) or fallback_dur, "silence_fallback"


def wrap_subtitle_lines(text: str, max_chars_per_line: int = 24, max_lines: int = 2) -> str:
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
