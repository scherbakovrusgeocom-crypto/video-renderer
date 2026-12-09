import logging
import os
import subprocess
from pathlib import Path
from typing import List, Optional

import requests

logger = logging.getLogger("audio_mixer")


def _get_duration(path: str) -> float:
    if not path or not os.path.exists(path):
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
            path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode == 0 and res.stdout.strip():
            return max(0.5, float(res.stdout.strip()))
    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", path, exc)
    return 0.0


def _try_fetch_sfx(prompt: str, out_path: Path, duration_sec: float) -> bool:
    """Опциональный запрос звукового эффекта/атмосферы, если заданы ключ и URL."""
    api_key = (os.getenv("RANVIK_API_KEY") or os.getenv("AUDIO_API_KEY") or "").strip()
    sfx_url = (os.getenv("SFX_GEN_URL") or "").strip()
    if not api_key or not sfx_url or not prompt:
        return False

    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "prompt": prompt[:300],
            "duration_seconds": min(max(2.0, duration_sec), 15.0),
        }
        resp = requests.post(sfx_url, json=payload, headers=headers, timeout=40)
        if resp.status_code != 200:
            logger.warning("SFX API status %s: %s", resp.status_code, resp.text[:180])
            return False

        ctype = (resp.headers.get("Content-Type") or "").lower()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if "audio" in ctype or "mpeg" in ctype or "wav" in ctype:
            out_path.write_bytes(resp.content)
            return out_path.exists() and out_path.stat().st_size > 500

        data = resp.json()
        audio_url = data.get("url") or data.get("audio_url")
        if audio_url:
            r2 = requests.get(audio_url, timeout=40)
            if r2.status_code == 200 and len(r2.content) > 500:
                out_path.write_bytes(r2.content)
                return True
    except Exception as exc:
        logger.warning("SFX API failed: %s", exc)
    return False


def _generate_ambient_bed(out_path: Path, duration_sec: float, mood: str = "promo") -> str:
    """Создаёт мягкий фоновый саунд/подложку через FFmpeg без резких частот."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = max(1.0, duration_sec)
    fade_out_start = max(0.0, dur - 1.5)

    freq = 110 if "cinema" in (mood or "").lower() else 130
    filter_chain = (
        f"sine=frequency={freq}:duration={dur:.2f},"
        f"lowpass=f=320,"
        f"volume=0.06,"
        f"afade=t=in:st=0:d=1.0,"
        f"afade=t=out:st={fade_out_start:.2f}:d=1.5"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        filter_chain,
        "-ar",
        "44100",
        "-ac",
        "2",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(out_path),
    ]
    subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return str(out_path)


def mix_voice_and_music(
    voice_path: str,
    out_path: str,
    music_path: Optional[str] = None,
    sfx_prompts: Optional[List[str]] = None,
    mode: str = "promo_link",
) -> str:
    """
    Сводит голос диктора с музыкой/атмосферой и автоприглушением фона под речью.
    Возвращает путь к итоговому аудиофайлу (.m4a/.aac).
    """
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    voice_dur = max(1.0, _get_duration(voice_path))

    bed_path = Path(out_path).with_name(Path(out_path).stem + "_bed.m4a")
    used_bed = ""

    if music_path and os.path.exists(music_path) and os.path.getsize(music_path) > 500:
        used_bed = music_path
    else:
        first_prompt = (sfx_prompts or [""])[0]
        if _try_fetch_sfx(first_prompt, bed_path, min(voice_dur, 10.0)):
            used_bed = str(bed_path)
        else:
            used_bed = _generate_ambient_bed(bed_path, voice_dur, mood=mode)

    voice_fmt = "[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,volume=1.15[voice];"
    bg_fmt = (
        f"[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
        f"aloop=loop=-1:size=2147483647,atrim=0:{voice_dur:.2f},volume=0.22[bg_raw];"
    )
    mix_fmt = (
        "[bg_raw][voice]sidechaincompress=threshold=0.04:ratio=6:attack=30:release=250:level_sc=1[bg_ducked];"
        "[voice][bg_ducked]amix=inputs=2:duration=first:dropout_transition=2[outa]"
    )
    filter_complex = voice_fmt + bg_fmt + mix_fmt

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        voice_path,
        "-i",
        used_bed,
        "-filter_complex",
        filter_complex,
        "-map",
        "[outa]",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-t",
        f"{voice_dur:.2f}",
        str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) < 500:
        logger.warning("Audio mix fallback to voice only. stderr: %s", (res.stderr or "")[-300:])
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                voice_path,
                "-ar",
                "44100",
                "-ac",
                "2",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )

    return str(out_path)