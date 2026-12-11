import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger("audio_mixer")


def _create_silent_fallback(out_file: Path, duration_sec: float = 3.0) -> str:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=stereo",
        "-t",
        f"{max(0.5, float(duration_sec)):.2f}",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(out_file),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0 or not out_file.exists() or out_file.stat().st_size == 0:
        out_file.write_bytes(b"")
    return str(out_file)


def mix_voice_and_music(
    voice_path: str,
    out_path: str,
    music_path: Optional[str] = None,
    music_volume: float = 0.12,
) -> str:
    """Сводит дорожку голоса с опциональной фоновой музыкой и гарантированно возвращает путь к файлу."""
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    if not voice_path or not os.path.exists(voice_path) or os.path.getsize(voice_path) == 0:
        logger.warning("Voice file missing or empty (%s), generating silent audio fallback", voice_path)
        return _create_silent_fallback(out_file)

    bg = music_path or os.getenv("BG_MUSIC_PATH") or ""
    vol = max(0.0, min(float(music_volume), 1.0))

    if bg and os.path.exists(bg) and os.path.getsize(bg) > 0:
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            voice_path,
            "-stream_loop",
            "-1",
            "-i",
            bg,
            "-filter_complex",
            f"[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[v];"
            f"[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,volume={vol}[m];"
            f"[v][m]amix=inputs=2:duration=first:dropout_transition=2[outa]",
            "-map",
            "[outa]",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            str(out_file),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode == 0 and out_file.exists() and out_file.stat().st_size > 200:
            return str(out_file)
        logger.warning("Music mix fallback to voice only: %s", (res.stderr or "")[-300:])

    cmd_plain = [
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
        str(out_file),
    ]
    res_plain = subprocess.run(cmd_plain, capture_output=True, text=True, timeout=90)
    if res_plain.returncode == 0 and out_file.exists() and out_file.stat().st_size > 200:
        return str(out_file)

    if out_file.resolve() != Path(voice_path).resolve():
        shutil.copy2(voice_path, out_file)
    return str(out_file)
