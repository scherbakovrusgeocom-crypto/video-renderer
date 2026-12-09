import asyncio
import subprocess
from pathlib import Path

import edge_tts

WORK_DIR = Path("build_job")
WORK_DIR.mkdir(parents=True, exist_ok=True)


async def tts_scene(text: str, out_mp3: Path, voice: str = "ru-RU-DmitryNeural") -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice)
    await communicate.save(str(out_mp3))


def get_duration(file_path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(file_path),
    ]
    return float(subprocess.check_output(cmd).decode().strip())


def make_scene_clip(
    media_path: Path,
    audio_path: Path,
    title: str,
    out_mp4: Path,
    use_nvenc: bool = False,
) -> None:
    dur = get_duration(audio_path)
    safe_title = title.replace(":", "\\:").replace("'", "")
    vf = (
        f"scale=1080:1920:force_original_aspect_ratio=increase,"
        f"crop=1080:1920,setsar=1,fps=30,"
        f"drawtext=text='{safe_title}':fontcolor=white:fontsize=54:"
        f"box=1:boxcolor=black@0.65:boxborderw=18:x=(w-text_w)/2:y=220"
    )
    vcodec = "h264_nvenc" if use_nvenc else "libx264"
    input_loop = (
        ["-loop", "1"]
        if media_path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
        else ["-stream_loop", "-1"]
    )
    cmd = [
        "ffmpeg",
        "-y",
        *input_loop,
        "-i",
        str(media_path),
        "-i",
        str(audio_path),
        "-t",
        f"{dur:.2f}",
        "-vf",
        vf,
        "-c:v",
        vcodec,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True)


def concat_scenes(scene_files: list[Path], final_mp4: Path) -> None:
    list_txt = WORK_DIR / "scenes.txt"
    list_txt.write_text(
        "\n".join(f"file '{p.resolve()}'" for p in scene_files),
        encoding="utf-8",
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_txt),
        "-c",
        "copy",
        str(final_mp4),
    ]
    subprocess.run(cmd, check=True)


async def run_pipeline(script_data: dict, use_nvenc: bool = False) -> Path:
    clips: list[Path] = []
    for idx, scene in enumerate(script_data["scenes"], start=1):
        audio_file = WORK_DIR / f"scene_{idx}.mp3"
        clip_file = WORK_DIR / f"scene_{idx}.mp4"
        await tts_scene(scene["voiceover"], audio_file)
        make_scene_clip(
            Path(scene["media"]),
            audio_file,
            scene["caption"],
            clip_file,
            use_nvenc=use_nvenc,
        )
        clips.append(clip_file)

    output_video = Path("output_vertical.mp4")
    concat_scenes(clips, output_video)
    return output_video


if __name__ == "__main__":
    sample_script = {
        "scenes": [
            {
                "caption": "ПОРЯДОК В ЯЩИКЕ РЫБАКА",
                "voiceover": "Обычная мелочь, но на рыбалке экономит кучу времени и нервов.",
                "media": "assets/photo1.jpg",
            },
            {
                "caption": "ЧТО ПРОВЕРИТЬ ДО ЗАКАЗА",
                "voiceover": "Главное — заранее прикинуть размер под свои приманки и снасти.",
                "media": "assets/photo2.jpg",
            },
        ]
    }
    result = asyncio.run(run_pipeline(sample_script, use_nvenc=False))
    print("Готово:", result.resolve())