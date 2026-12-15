import asyncio
import concurrent.futures
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("voice_and_subs")

RANVIK_API_KEY = os.environ.get("RANVIK_API_KEY", "").strip()
RANVIK_BASE_URL = os.environ.get("RANVIK_BASE_URL", "https://api.ranvik.ru/v1").rstrip("/")
USE_FISH_AUDIO = os.environ.get("USE_FISH_AUDIO", "0").strip().lower() in {"1", "true", "yes"}
FISH_VOICE_ID = os.environ.get("FISH_VOICE_ID", "98655a12fa944e26b274c535e5e03842").strip()


def clean_spoken_text(raw_text: str) -> str:
    """Очищает текст озвучки и титров от разметки, JSON и служебных ключей."""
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
    """Совместимый алиас по имени функции длительности."""
    dur = get_audio_duration_sec(path)
    return dur if dur > 0 else float(fallback)


def _make_silent_wav(out_path: str, duration_sec: float = 4.0) -> str:
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            f"{max(0.5, float(duration_sec)):.2f}",
            "-c:a",
            "pcm_s16le",
            out_path,
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    return out_path


def _normalize_rate(rate: str) -> str:
    if not isinstance(rate, str):
        return "+6%"
    r = rate.strip()
    if not r:
        return "+6%"
    if r.startswith(("+", "-")):
        return r if r.endswith("%") else f"{r}%"
    try:
        val = int(float(r))
        return f"{val:+d}%"
    except ValueError:
        return "+6%"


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


def _synth_edge_tts(text: str, out_path: str, voices: List[str], rate: str = "+6%") -> bool:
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


def _synth_fish_audio(text: str, out_path: str, voice_id: str) -> bool:
    if not RANVIK_API_KEY:
        return False
    url = f"{RANVIK_BASE_URL}/audio/speech"
    headers = {"Authorization": f"Bearer {RANVIK_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": "fish-audio-s2-1-pro",
        "outputFormat": "MP3",
        "deliveryMethod": "sync",
        "speech": {"text": text, "voice": voice_id, "speed": 1.0},
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        if resp.status_code != 200:
            logger.warning("Fish Audio error %d: %s", resp.status_code, resp.text[:200])
            return False
        with open(out_path, "wb") as f:
            f.write(resp.content)
        return os.path.exists(out_path) and os.path.getsize(out_path) > 500
    except Exception as exc:
        logger.warning("Fish Audio request failed: %s", exc)
        return False


def synthesize_voiceover(
    text: str,
    out_path: str,
    min_duration_sec: float = 3.5,
    voices: Optional[List[str]] = None,
    rate: str = "+6%",
) -> Tuple[str, float, str]:
    cleaned = clean_spoken_text(text) or "Продолжаем обзор"
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)

    voice_list = voices or [
        os.environ.get("EDGE_TTS_VOICE", "ru-RU-DmitryNeural"),
        "ru-RU-SvetlanaNeural",
    ]
    if _synth_edge_tts(cleaned, out_path, voice_list, rate=rate):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            return out_path, dur, "edge-tts"

    if USE_FISH_AUDIO and _synth_fish_audio(cleaned, out_path, FISH_VOICE_ID):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            return out_path, dur, "fish-audio"

    if _synth_gtts(cleaned, out_path, lang="ru"):
        dur = get_audio_duration_sec(out_path)
        if dur > 0:
            return out_path, dur, "gTTS"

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


def _format_ass_time(seconds: float) -> str:
    sec = max(0.0, float(seconds))
    hours = int(sec // 3600)
    minutes = int((sec % 3600) // 60)
    whole_sec = int(sec % 60)
    centis = int(round((sec - int(sec)) * 100))
    if centis >= 100:
        centis = 0
        whole_sec += 1
    if whole_sec >= 60:
        whole_sec = 0
        minutes += 1
    if minutes >= 60:
        minutes = 0
        hours += 1
    return f"{hours}:{minutes:02d}:{whole_sec:02d}.{centis:02d}"


def _escape_ass_text(text: str) -> str:
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("{", "(").replace("}", ")")
    lines = [line.strip() for line in s.split("\n") if line.strip()]
    return "\\N".join(lines)


def write_ass_subtitles(
    items: List[Dict[str, Any]],
    durations: List[float],
    out_ass_path: Path,
    font_name: str = "DejaVu Sans",
) -> Path:
    """Создаёт ASS-файл субтитров под вертикальный кадр 1080x1920."""
    out_ass_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font_name},56,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,3,2,2,70,70,320,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events: List[str] = []
    cursor = 0.0
    for idx, item in enumerate(items):
        dur = float(durations[idx]) if idx < len(durations) else 4.0
        start_sec = cursor
        end_sec = max(start_sec + 0.5, cursor + dur - 0.05)
        cursor += dur

        raw_sub = item.get("subtitle_text") or item.get("caption") or ""
        wrapped = wrap_subtitle_lines(str(raw_sub), max_chars_per_line=24, max_lines=2)
        ass_text = _escape_ass_text(wrapped)
        if not ass_text:
            continue

        events.append(
            f"Dialogue: 0,{_format_ass_time(start_sec)},{_format_ass_time(end_sec)},Default,,0,0,0,,{ass_text}"
        )

    out_ass_path.write_text(header + "\n".join(events) + ("\n" if events else ""), encoding="utf-8")
    return out_ass_path
