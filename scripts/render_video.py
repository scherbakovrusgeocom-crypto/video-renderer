import asyncio
import json
import subprocess
import sys
from pathlib import Path
import edge_tts
import requests

WORK_DIR = Path("work")
OUT_DIR = Path("output")
WORK_DIR.mkdir(exist_ok=True)
OUT_DIR.mkdir(exist_ok=True)


def get_duration(path: Path) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path)
    ]).decode().strip()
    return max(1.0, float(out))


def download_image(url: str, dest: Path) -> bool:
    try:
        r = requests.get(url, timeout=20)
        r.raise_for_status()
        dest.write_bytes(r.content)
        return True
    except Exception as e:
        print(f"Не удалось скачать {url}: {e}")
        return False


def make_fallback_bg(dest: Path):
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", "color=c=#142129:s=1080x1920:d=1",
        "-frames:v", "1",
        str(dest)
    ], check=True)


async def synth_voice(text: str, out_mp3: Path):
    comm = edge_tts.Communicate(text=text, voice="ru-RU-DmitryNeural")
    await comm.save(str(out_mp3))


def escape_drawtext(txt: str) -> str:
    return (
        txt.replace("\\", "\\\\")
           .replace(":", "\\:")
           .replace("'", "")
           .replace("\n", " ")
    )


def render_scene(img_path: Path, mp3_path: Path, caption: str, out_mp4: Path):
    dur = get_duration(mp3_path)
    cap = escape_drawtext(caption[:60])
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,setsar=1,fps=30,"
        f"drawtext=text='{cap}':fontcolor=white:fontsize=52:"
        "box=1:boxcolor=black@0.65:boxborderw=18:x=(w-text_w)/2:y=240"
    )
    subprocess.run([
        "ffmpeg", "-y",
        "-loop", "1", "-i", str(img_path),
        "-i", str(mp3_path),
        "-t", f"{dur:.2f}",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "fast", "-crf", "22",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest",
        str(out_mp4)
    ], check=True)


def concat_clips(clips: list[Path], final_path: Path):
    concat_file = WORK_DIR / "concat.txt"
    concat_file.write_text("\n".join(f"file '{p.resolve()}'" for p in clips), encoding="utf-8")
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_file),
        "-c", "copy",
        str(final_path)
    ], check=True)


async def main():
    payload_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("payload.json")
    data = json.loads(payload_path.read_text(encoding="utf-8"))
    scenario = data.get("scenario", data)
    media_urls = data.get("media_urls", [])
    scenes = scenario.get("scenes", [])

    if not scenes:
        raise RuntimeError("В сценарии нет сцен")

    fallback_img = WORK_DIR / "fallback.png"
    make_fallback_bg(fallback_img)

    clips = []
    for idx, sc in enumerate(scenes, start=1):
        voice_text = sc.get("voiceover") or sc.get("caption") or "Смотри детали"
        caption_text = sc.get("caption") or ""
        mp3_path = WORK_DIR / f"s_{idx}.mp3"
        mp4_path = WORK_DIR / f"s_{idx}.mp4"

        await synth_voice(voice_text, mp3_path)

        img_path = fallback_img
        if media_urls:
            candidate_url = media_urls[(idx - 1) % len(media_urls)]
            candidate_file = WORK_DIR / f"img_{idx}.jpg"
            if download_image(candidate_url, candidate_file):
                img_path = candidate_file

        render_scene(img_path, mp3_path, caption_text, mp4_path)
        clips.append(mp4_path)

    final_video = OUT_DIR / "final_9x16.mp4"
    concat_clips(clips, final_video)
    print("Собран ролик:", final_video.resolve())


if __name__ == "__main__":
    asyncio.run(main())
