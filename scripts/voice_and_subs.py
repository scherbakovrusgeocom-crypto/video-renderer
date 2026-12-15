import asyncio
import concurrent.futures
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger("voice_and_subs")


def clean_spoken_text(raw_text: str) -> str:
    """Очищает текст озвучки от служебных ключей, спецсимволов и переносов строк."""
    if not raw_text:
        return ""
    text = str(raw_text)
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\{[^}]*\}", " ", text)
    text = re.sub(
        r"\b(title|scene_number|scene|visual_prompt|voiceover|caption|hook|cta)\s*[:=]\s*",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"[*_`#~<>|]", " ", text)
    text = re.sub(r"[\"«»„“”]+", " ", text)
    text = re.sub(r"([а-яёa-z])([А-ЯЁA-Z])", r"\1 \2", text)
    text = re.sub(r"\s*[-–—]{2,}\s*", ", ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def sanitize_subtitle_text(raw_text: str) -> str:
    """Готовит короткий чистый текст для экранного титра/субтитра."""
    if not raw_text:
        return ""
    s = str(raw_text).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = re.sub(r"[*_`~<>|]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def wrap_subtitle_lines(
    text: str,
    max_chars_per_line: int = 24,
    max_lines: int = 2,
) -> str:
    """Разбивает текст субтитра на аккуратные строки заданной длины."""
    cleaned = sanitize_subtitle_text(text)
    if not cleaned:
        return ""

    words = cleaned.split(" ")
    lines: List[str] = []
    current = ""

    for w in words:
        if not w:
            continue
        candidate = (current + " " + w).strip() if current else w
        if len(candidate) <= max_chars_per_line or not current:
            current = candidate
        else:
            lines.append(current)
            current = w
            if len(lines) >= max_lines:
                break

    if current and len(lines) < max_lines:
        lines.append(current)

    return "\n".join(lines[:max_lines])


def escape_drawtext(text: str) -> str:
    """Экранирует спецсимволы для фильтра drawtext в FFmpeg."""
    if not text:
        return ""
    s = str(text).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace("\\", "\\\\")
    s = s.replace(":", "\\:")
    s = s.replace("'", "’")
    s = s.replace("%", "\\%")
    s = s.replace("[", "\\[")
    s = s.replace("]", "\\]")
    return s


def get_audio_duration_sec(audio_path: str) -> float:
    """Возвращает длительность аудиофайла в секундах через ffprobe."""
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


def get_audio_duration(path: str, fallback: float = 6.0) -> float:
    dur = get_audio_duration_sec(path)
    return dur if dur > 0 else float(fallback)


def probe_duration(path: str, fallback: float = 6.0) -> float:
    return get_audio_duration(path, fallback=fallback)


def _make_silent_wav(out_path: str, duration_sec: float = 4.0) -> str:
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.4, float(duration_sec))
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=mono",
        "-t",
        f"{dur:.2f}",
        "-c:a",
        "pcm_s16le",
        str(out_path),
    ]
    subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    return str(out_path)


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


def _apply_start_delay_and_min_duration(
    audio_path: str,
    delay_sec: float,
    min_duration_sec: float,
) -> bool:
    """Добавляет паузу в начале дорожки и при необходимости дотягивает тишиной до минимума."""
    if not audio_path or not os.path.exists(audio_path):
        return False

    delay = max(0.0, float(delay_sec or 0.0))
    target_min = max(0.5, float(min_duration_sec or 0.0))
    cur_dur = get_audio_duration_sec(audio_path)

    if delay <= 0.01 and cur_dur >= target_min - 0.05:
        return True

    tmp_out = str(Path(audio_path).with_name(Path(audio_path).stem + "_padded.wav"))
    delay_ms = int(round(delay * 1000.0))
    final_dur = max(target_min, cur_dur + delay)

    filters: List[str] = ["aformat=sample_fmts=s16:sample_rates=44100:channel_layouts=mono"]
    if delay_ms > 0:
        filters.append(f"adelay={delay_ms}|{delay_ms}")
    filters.append("apad")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        audio_path,
        "-af",
        ",".join(filters),
        "-t",
        f"{final_dur:.2f}",
        "-c:a",
        "pcm_s16le",
        tmp_out,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode == 0 and os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 200:
        os.replace(tmp_out, audio_path)
        return True

    if os.path.exists(tmp_out):
        try:
            os.remove(tmp_out)
        except Exception:
            pass
    return False


def synthesize_voiceover(
    text: str,
    out_path: str,
    min_duration_sec: float = 3.5,
    voices: Optional[List[str]] = None,
    rate: str = "+0%",
    start_delay_sec: Optional[float] = None,
) -> Tuple[str, float, str]:
    """
    Синтезирует озвучку сцены и возвращает (путь, длительность_сек, движок).
    """
    cleaned = clean_spoken_text(text) or "Продолжаем обзор"
    voice_list = voices or [
        os.environ.get("EDGE_TTS_VOICE", "ru-RU-DmitryNeural"),
        "ru-RU-SvetlanaNeural",
    ]
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    if start_delay_sec is None:
        env_delay = os.getenv("VOICE_START_DELAY_SEC", "1.0")
        try:
            delay_val = max(0.0, float(env_delay))
        except ValueError:
            delay_val = 1.0
    else:
        delay_val = max(0.0, float(start_delay_sec))

    engine = "silent_fallback"
    raw_mp3 = out_file.with_suffix(".mp3")

    if _synth_edge_tts(cleaned, str(raw_mp3), voice_list, rate=rate):
        engine = "edge_tts"
    elif _synth_gtts(cleaned, str(raw_mp3), lang="ru"):
        engine = "gtts_fallback"
    else:
        _make_silent_wav(str(out_file), duration_sec=max(min_duration_sec, delay_val + 2.5))
        dur = get_audio_duration(str(out_file), fallback=max(min_duration_sec, 4.0))
        return str(out_file), dur, engine

    wav_path = out_file if out_file.suffix.lower() == ".wav" else out_file.with_suffix(".wav")
    conv = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(raw_mp3),
            "-ar",
            "44100",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(wav_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    target_path = str(wav_path) if (conv.returncode == 0 and wav_path.exists() and wav_path.stat().st_size > 200) else str(raw_mp3)

    if target_path.lower().endswith(".wav"):
        _apply_start_delay_and_min_duration(target_path, delay_sec=delay_val, min_duration_sec=min_duration_sec)

    dur = get_audio_duration(target_path, fallback=max(min_duration_sec, 4.0))
    return target_path, dur, engine


def make_scene_audio(
    text: str,
    out_path: str,
    duration_sec: float = 6.0,
    is_first_scene: bool = False,
) -> Tuple[str, float, str]:
    """Удобная обёртка для генерации аудио одной сцены (с паузой на старте только в 1-й сцене)."""
    delay = None if is_first_scene else 0.0
    return synthesize_voiceover(
        text=text,
        out_path=out_path,
        min_duration_sec=duration_sec,
        start_delay_sec=delay,
    )
