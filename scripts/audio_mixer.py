import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional, List

logger = logging.getLogger("audio_mixer")

def mix_voice_and_music(
    voice_path: str,
    out_path: str,
    music_path: Optional[str] = None,
    music_volume: float = 0.12,
    sfx_paths: Optional[List[str]] = None,
) -> str:
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    if not voice_path or not os.path.exists(voice_path):
        return voice_path

    # Если нет ни музыки, ни звуков - просто копируем/конвертируем голос
    if not music_path and not sfx_paths:
        subprocess.run(["ffmpeg", "-y", "-i", voice_path, "-c:a", "aac", "-b:a", "160k", str(out_file)], capture_output=True, timeout=60)
        return str(out_file)

    # Сложное микширование (голос + музыка + SFX)
    cmd = ["ffmpeg", "-y", "-i", voice_path]
    filter_complex = ""
    amix_inputs = "[0:a]"
    input_count = 1

    if music_path and os.path.exists(music_path):
        cmd.extend(["-stream_loop", "-1", "-i", music_path])
        filter_complex += f"[{input_count}:a]volume={music_volume}[m];"
        amix_inputs += "[m]"
        input_count += 1

    if sfx_paths:
        for sfx in sfx_paths:
            if os.path.exists(sfx):
                cmd.extend(["-i", sfx])
                filter_complex += f"[{input_count}:a]volume=0.5[sfx{input_count}];"
                amix_inputs += f"[sfx{input_count}]"
                input_count += 1

    if input_count > 1:
        filter_complex += f"{amix_inputs}amix=inputs={input_count}:duration=first:dropout_transition=2[outa]"
        cmd.extend(["-filter_complex", filter_complex, "-map", "[outa]", "-c:a", "aac", "-b:a", "160k", str(out_file)])
    else:
        cmd.extend(["-c:a", "aac", "-b:a", "160k", str(out_file)])

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if res.returncode != 0 or not out_file.exists():
        logger.warning("Mix failed, fallback to voice only.")
        shutil.copy2(voice_path, out_file)
    return str(out_file)
