import asyncio
import os
import re
import subprocess
import unicodedata
from typing import Optional, Tuple


def sanitize_caption_glyphs(text: str) -> str:
    """
    Убирает символы, эмодзи и нестандартные знаки, из-за которых в drawtext / шрифтах
    появляется символ '□' или ломается строка.
    """
    s = str(text or "")
    s = unicodedata.normalize("NFKC", s)

    replacements = {
        "\u2014": "-",  # —
        "\u2013": "-",  # –
        "\u2212": "-",  # −
        "\u00ab": '"',  # «
        "\u00bb": '"',  # »
        "\u201c": '"',  # “
        "\u201d": '"',  # ”
        "\u2018": "'",  # ‘
        "\u2019": "'",  # ’
        "\u2026": "...",  # …
        "\u00a0": " ",  # неразрывный пробел
    }
    for src, dst in replacements.items():
        s = s.replace(src, dst)

    cleaned_chars = []
    for ch in s:
        cat = unicodedata.category(ch)
        code = ord(ch)
        if cat.startswith(("C", "S")):
            if ch in {"\n", "\r", "\t"}:
                cleaned_chars.append(" ")
            continue
        if code > 0xFFFF and cat != "L":
            continue
        cleaned_chars.append(ch)

    s = "".join(cleaned_chars)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def clean_speech_text(text: str) -> str:
    """
    Очищает текст от JSON-структур, служебных полей сценария и мусорных символов,
    чтобы озвучка и титры не читали разметку.
    """
    s = str(text or "")
    s = re.sub(r"```(?:json|text)?|```", " ", s, flags=re.I)
    s = re.sub(r"[{}\[\]`]", " ", s)
    s = re.sub(
        r"\b(?:scene_number|scene|visual_prompt|voiceover|caption|title|mode|role|cta)\s*:\s*",
        " ",
        s,
        flags=re.I,
    )
    return sanitize_caption_glyphs(s)


def wrap_caption(text: str, max_chars: int = 24, max_lines: int = 2) -> str:
    """
    Разбивает текст субтитров на короткие строки под вертикальный кадр 1080x1920.
    """
    words = clean_speech_text(text).split()
    if not words:
        return ""

    lines = []
    cur = ""
    truncated = False

    for idx, word in enumerate(words):
        if len(word) > max_chars:
            part = word[:max_chars]
            if cur:
                lines.append(cur)
                cur = ""
                if len(lines) >= max_lines:
                    truncated = True
                    break
            lines.append(part)
            if len(lines) >= max_lines:
                truncated = len(word) > max_chars or idx < len(words) - 1
                break
            continue

        cand = f"{cur} {word}".strip() if cur else word
        if len(cand) <= max_chars:
            cur = cand
        else:
            lines.append(cur)
            if len(lines) >= max_lines:
                truncated = True
                cur = ""
                break
            cur = word

    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif cur and len(lines) >= max_lines:
        truncated = True

    if truncated and lines:
        last = lines[-1].rstrip(".!?,;:- ")
        if len(last) >= max_chars:
            last = last[: max(1, max_chars - 1)].rstrip()
        lines[-1] = f"{last}..."

    return "\n".join(lines[:max_lines])


def escape_drawtext(text: str) -> str:
    """
    Экранирует строку для фильтра drawtext в FFmpeg.
    """
    t = sanitize_caption_glyphs(text)
    t = t.replace("\\", "\\\\")
    t = t.replace(":", "\\:")
    t = t.replace("'", "\\'")
    t = t.replace("%", "\\%")
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    return t.strip()


def probe_duration(path: str, fallback: float = 6.0) -> float:
    """
    Измеряет длительность аудио/видео файла через ffprobe.
    """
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
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            val = float(r.stdout.strip())
            if val > 0.2:
                return val
    except Exception:
        pass
    return float(fallback)


def choose_voice_and_rate(
    mode: str = "cinema_story",
    role: str = "",
    scene_index: int = 1,
) -> Tuple[str, str]:
    """
    Автоматически подбирает голос и темп речи под тип ролика (промо vs кино)
    и роль сцены (хук, развитие/кульминация, финал).
    """
    m = str(mode or "").strip().lower()
    r = str(role or "").strip().lower()
    is_promo = m in {"promo", "promo_link", "commercial", "ad"}

    if is_promo:
        if r in {"cta", "outro", "hook"}:
            return "ru-RU-SvetlanaNeural", "+8%"
        return "ru-RU-DmitryNeural", "+6%"

    # Художественный / кино-режим
    if r in {"climax", "twist", "hook"} or scene_index == 1:
        return "ru-RU-DmitryNeural", "-1%"
    if r in {"reflection", "atmosphere", "outro"}:
        return "ru-RU-SvetlanaNeural", "-3%"
    return "ru-RU-DmitryNeural", "-2%"


async def _synth_edge(text: str, out_mp3: str, voice: str, rate: str):
    import edge_tts

    comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await comm.save(out_mp3)


def _synth_gtts(text: str, out_mp3: str, lang: str = "ru") -> bool:
    try:
        from gtts import gTTS

        tts = gTTS(text=text, lang=lang, slow=False)
        tts.save(out_mp3)
        return os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 300
    except Exception as exc:
        print(f"[voice_and_subs] gTTS fallback failed: {exc}")
        return False


def _normalize_mp3_to_wav(mp3_path: str, out_wav: str, target_dur: float) -> bool:
    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            mp3_path,
            "-af",
            f"apad=whole_dur={target_dur:.2f},aresample=44100",
            "-ac",
            "2",
            "-t",
            f"{target_dur:.2f}",
            out_wav,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.returncode == 0 and os.path.exists(out_wav) and os.path.getsize(out_wav) > 500


def make_scene_audio(
    text: str,
    out_wav: str,
    min_dur_sec: float,
    mode: str = "cinema_story",
    role: str = "",
    scene_index: int = 1,
    preferred_voice: Optional[str] = None,
) -> Tuple[float, str]:
    """
    Генерирует звуковую дорожку сцены и возвращает (итоговая_длительность_сек, источник_озвучки).
    """
    spoken = clean_speech_text(text) or "Смотрите подробности"
    mp3_path = out_wav + ".mp3"
    auto_voice, rate = choose_voice_and_rate(mode=mode, role=role, scene_index=scene_index)

    candidates = []
    if preferred_voice:
        candidates.append(preferred_voice)
    for v in (auto_voice, "ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural"):
        if v not in candidates:
            candidates.append(v)

    for voice in candidates:
        try:
            asyncio.run(_synth_edge(spoken, mp3_path, voice=voice, rate=rate))
            if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 400:
                speech_dur = probe_duration(mp3_path, fallback=min_dur_sec)
                target_dur = max(float(min_dur_sec), round(speech_dur + 0.45, 2))
                if _normalize_mp3_to_wav(mp3_path, out_wav, target_dur):
                    return target_dur, f"edge_tts:{voice}"
        except Exception as exc:
            print(f"[voice_and_subs] edge-tts ({voice}) failed: {exc}")

    if _synth_gtts(spoken, mp3_path, lang="ru"):
        speech_dur = probe_duration(mp3_path, fallback=min_dur_sec)
        target_dur = max(float(min_dur_sec), round(speech_dur + 0.45, 2))
        if _normalize_mp3_to_wav(mp3_path, out_wav, target_dur):
            return target_dur, "gtts_fallback"

    fallback_dur = max(3.5, float(min_dur_sec))
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            f"{fallback_dur:.2f}",
            out_wav,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return fallback_dur, "silent_fallback"
