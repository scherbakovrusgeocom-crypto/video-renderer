import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger("audio_mixer")


def _existing_files(paths: Optional[List[str]]) -> List[str]:
    if not paths:
        return []
    valid: List[str] = []
    for p in paths:
        if p and os.path.exists(p) and os.path.getsize(p) > 200:
            valid.append(str(p))
    return valid


def mix_voice_and_music(
    voice_path: str,
    out_path: str,
    music_path: Optional[str] = None,
    music_volume: float = 0.12,
    sfx_paths: Optional[List[str]] = None,
    sfx_volume: float = 0.32,
) -> str:
    """Сводит голос, опциональную фоновую музыку и короткие SFX без падения при отсутствии доп. дорожек."""
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    if not voice_path or not os.path.exists(voice_path) or os.path.getsize(voice_path) < 100:
        return str(out_file)

    bg = music_path or os.getenv("BG_MUSIC_PATH") or ""
    valid_music = bg if (bg and os.path.exists(bg) and os.path.getsize(bg) > 500) else None
    valid_sfx = _existing_files(sfx_paths)[:4]

    if not valid_music and not valid_sfx:
        res_plain = subprocess.run(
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
                str(out_file),
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
        if res_plain.returncode == 0 and out_file.exists() and out_file.stat().st_size > 200:
            return str(out_file)
        shutil.copy2(voice_path, out_file)
        return str(out_file)

    cmd: List[str] = ["ffmpeg", "-y", "-i", voice_path]
    filters: List[str] = ["[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[v]"]
    mix_labels: List[str] = ["[v]"]
    idx = 1

    if valid_music:
        cmd.extend(["-stream_loop", "-1", "-i", valid_music])
        safe_vol = max(0.02, min(float(music_volume), 0.45))
        filters.append(
            f"[{idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,volume={safe_vol}[m]"
        )
        mix_labels.append("[m]")
        idx += 1

    for s_idx, sfx in enumerate(valid_sfx):
        cmd.extend(["-i", sfx])
        safe_sfx_vol = max(0.05, min(float(sfx_volume), 0.8))
        label = f"[s{s_idx}]"
        filters.append(
            f"[{idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,volume={safe_sfx_vol}{label}"
        )
        mix_labels.append(label)
        idx += 1

    filters.append(
        f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=2[outa]"
    )
    cmd.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[outa]",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            str(out_file),
        ]
    )

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if res.returncode == 0 and out_file.exists() and out_file.stat().st_size > 200:
        return str(out_file)

    logger.warning("Audio mix failed, fallback to plain voice: %s", (res.stderr or "")[-300:])
    res_fb = subprocess.run(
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
            str(out_file),
        ],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if res_fb.returncode != 0 or not out_file.exists():
        shutil.copy2(voice_path, out_file)
    return str(out_file)
