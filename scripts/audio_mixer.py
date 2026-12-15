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
    sfx_volume: float = 0.35,
) -> str:
    """Сводит голос, тихую фоновую музыку и короткие SFX без падения при отсутствии доп. дорожек."""
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    if not voice_path or not os.path.exists(voice_path) or os.path.getsize(voice_path) < 100:
        return voice_path

    valid_music = music_path if (music_path and os.path.exists(music_path) and os.path.getsize(music_path) > 500) else None
    valid_sfx = _existing_files(sfx_paths)[:4]

    if not valid_music and not valid_sfx:
        res_voice = subprocess.run(
            ["ffmpeg", "-y", "-i", voice_path, "-c:a", "aac", "-b:a", "160k", str(out_file)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res_voice.returncode == 0 and out_file.exists() and out_file.stat().st_size > 200:
            return str(out_file)
        shutil.copy2(voice_path, out_file)
        return str(out_file)

    cmd: List[str] = ["ffmpeg", "-y", "-i", voice_path]
    filters: List[str] = []
    mix_labels: List[str] = ["[0:a]"]
    idx = 1

    if valid_music:
        cmd.extend(["-stream_loop", "-1", "-i", valid_music])
        safe_vol = max(0.02, min(float(music_volume), 0.4))
        filters.append(f"[{idx}:a]volume={safe_vol}[m]")
        mix_labels.append("[m]")
        idx += 1

    for s_idx, sfx in enumerate(valid_sfx):
        cmd.extend(["-i", sfx])
        safe_sfx_vol = max(0.05, min(float(sfx_volume), 0.8))
        label = f"[s{s_idx}]"
        filters.append(f"[{idx}:a]volume={safe_sfx_vol}{label}")
        mix_labels.append(label)
        idx += 1

    inputs_count = len(mix_labels)
    filters.append(f"{''.join(mix_labels)}amix=inputs={inputs_count}:duration=first:dropout_transition=2[outa]")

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

    logger.warning("Audio mix failed, fallback to voice track: %s", (res.stderr or "")[-300:])
    fallback_res = subprocess.run(
        ["ffmpeg", "-y", "-i", voice_path, "-c:a", "aac", "-b:a", "160k", str(out_file)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if fallback_res.returncode != 0 or not out_file.exists():
        shutil.copy2(voice_path, out_file)
    return str(out_file)
