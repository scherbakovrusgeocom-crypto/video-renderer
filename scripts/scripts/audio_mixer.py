import os
import subprocess
from pathlib import Path


def _run_ffmpeg(cmd: list[str]) -> bool:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        print(f"[audio_mixer] ffmpeg warning: {res.stderr[:300]}")
        return False
    return True


def _build_ambient_bed(duration_sec: float, out_wav: Path, bg_audio_path: str = "") -> bool:
    dur = max(2.0, float(duration_sec))
    if bg_audio_path and os.path.exists(bg_audio_path) and os.path.getsize(bg_audio_path) > 500:
        return _run_ffmpeg([
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", bg_audio_path,
            "-af", f"volume=0.14,afade=t=in:st=0:d=1.2,afade=t=out:st={max(0.0, dur - 1.5):.2f}:d=1.5,aresample=44100",
            "-ac", "2",
            "-t", f"{dur:.2f}",
            str(out_wav),
        ])

    # Мягкий низкочастотный эмбиент-фон без резких звуков, чтобы не мешать диктору
    filter_expr = (
        "anoisesrc=color=pink:amplitude=0.04,"
        "lowpass=f=240,"
        "aecho=0.6:0.4:180:0.25,"
        f"afade=t=in:st=0:d=1.5,afade=t=out:st={max(0.0, dur - 1.5):.2f}:d=1.5,"
        "aresample=44100"
    )
    return _run_ffmpeg([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", filter_expr,
        "-ac", "2",
        "-t", f"{dur:.2f}",
        str(out_wav),
    ])


def mix_background_ambience(
    video_in: str,
    video_out: str,
    duration_sec: float,
    work_dir: Path,
    bg_audio_path: str = "",
) -> str:
    """Подмешивает тихий эмбиент-фон к видеодорожке, сохраняя голосчёткой и читаемой."""
    if os.getenv("DISABLE_AUDIO_MIX", "").strip() in ("1", "true", "yes"):
        return video_in

    dur = max(2.0, float(duration_sec or 0.0))
    if dur <= 0:
        return video_in

    ambient_wav = work_dir / "ambient_bed.wav"
    if not _build_ambient_bed(dur, ambient_wav, bg_audio_path=bg_audio_path):
        return video_in

    mixed_mp4 = work_dir / "mixed_temp.mp4"
    ok = _run_ffmpeg([
        "ffmpeg", "-y",
        "-i", video_in,
        "-i", str(ambient_wav),
        "-filter_complex",
        "[0:a]volume=1.0[voice];[1:a]volume=0.85[amb];[voice][amb]amix=inputs=2:duration=first:dropout_transition=2[aout]",
        "-map", "0:v:0",
        "-map", "[aout]",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(mixed_mp4),
    ])

    if ok and mixed_mp4.exists() and mixed_mp4.stat().st_size > 1000:
        os.replace(str(mixed_mp4), video_out)
        return video_out

    return video_in
