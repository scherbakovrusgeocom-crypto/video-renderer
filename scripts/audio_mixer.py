import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger("audio_mixer")


def mix_voice_and_music(
    voice_path: str,
    out_path: str,
    music_path: Optional[str] = None,
    music_volume: float = 0.12,
) -> str:
    """Сводит дорожку голоса с опциональной фоновой музыкой и возвращает путь к файлу."""
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    if not voice_path or not os.path.exists(voice_path):
        return str(out_file)

    bg = music_path or os.getenv("BG_MUSIC_PATH") or ""
    vol = max(0.0, min(float(music_volume), 1.0))

    if bg and os.path.exists(bg):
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

    shutil.copy2(voice_path, out_file)
    return str(out_file)