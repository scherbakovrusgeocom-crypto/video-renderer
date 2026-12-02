import json
import os
import subprocess
import sys

from media_fetcher import prepare_scene_media
from voice_and_subs import escape_drawtext, make_scene_audio, wrap_caption


def run_cmd(cmd):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\nSTDERR: {res.stderr}")


def render_scene(scene, idx, work_dir, media_item, fallback_title):
    raw_duration = int(scene.get("duration_sec") or 5)
    raw_duration = max(3, min(raw_duration, 15))

    raw_caption = scene.get("caption") or scene.get("voiceover") or fallback_title or f"СЦЕНА {idx + 1}"
    caption_wrapped = wrap_caption(raw_caption, max_chars=22, max_lines=2)
    caption_esc = escape_drawtext(caption_wrapped)

    voiceover = str(scene.get("voiceover") or scene.get("caption") or fallback_title or "").strip()
    audio_wav = os.path.join(work_dir, f"scene_{idx}_audio.wav")
    _, duration = make_scene_audio(voiceover, audio_wav, raw_duration)

    video_part = os.path.join(work_dir, f"scene_{idx}.mp4")
    media_type = media_item.get("type") if isinstance(media_item, dict) else "image"
    media_path = media_item.get("path") if isinstance(media_item, dict) else str(media_item)

    sub_filter = (
        f"drawtext=text='{caption_esc}':fontcolor=white:fontsize=54:line_spacing=12:"
        f"box=1:boxcolor=black@0.72:boxborderw=22:x=(w-text_w)/2:y=h*0.73"
    )

    if media_type == "video":
        vf = (
            f"scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920,"
            f"fps=30,setsar=1,{sub_filter}"
        )
        run_cmd([
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", media_path,
            "-i", audio_wav,
            "-vf", vf,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "128k",
            "-t", f"{duration:.2f}",
            video_part,
        ])
    else:
        zoom_expr = "min(zoom+0.0008,1.12)" if idx % 2 == 0 else "if(eq(on,1),1.12,max(zoom-0.0008,1.0))"
        vf = (
            f"scale=1200:2134:force_original_aspect_ratio=increase,"
            f"crop=1200:2134,"
            f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={int(duration * 30)}:s=1080x1920:fps=30,"
            f"setsar=1,{sub_filter}"
        )
        run_cmd([
            "ffmpeg", "-y",
            "-loop", "1", "-i", media_path,
            "-i", audio_wav,
            "-vf", vf,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "128k",
            "-t", f"{duration:.2f}",
            video_part,
        ])

    return video_part


def main():
    if len(sys.argv) < 3:
        raise RuntimeError("Usage: python3 scripts/render_video.py <payload.json> <output.mp4>")

    payload_path = sys.argv[1]
    output_mp4 = sys.argv[2]
    work_dir = os.path.dirname(os.path.abspath(output_mp4)) or "work"
    os.makedirs(work_dir, exist_ok=True)

    with open(payload_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    scenes = scenario.get("scenes") if isinstance(scenario.get("scenes"), list) else []
    title = scenario.get("title") or payload.get("source_input") or "Склад Мужика"

    if not scenes:
        scenes = [
            {
                "scene_number": 1,
                "duration_sec": 5,
                "caption": title[:40],
                "voiceover": payload.get("source_input") or title,
            },
            {
                "scene_number": 2,
                "duration_sec": 6,
                "caption": "ГЛАВНЫЙ МОМЕНТ",
                "voiceover": payload.get("telegram_post") or title,
            },
        ]

    selected_scenes = scenes[:6]
    media_items = prepare_scene_media(payload, selected_scenes, os.path.join(work_dir, "media"))
    scene_files = []
    for i, sc in enumerate(selected_scenes):
        scene_files.append(render_scene(sc, i, work_dir, media_items[i], title))

    concat_list = os.path.join(work_dir, "concat.txt")
    with open(concat_list, "w", encoding="utf-8") as f:
        for sf in scene_files:
            f.write(f"file '{os.path.abspath(sf)}'\n")

    run_cmd([
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0", "-i", concat_list,
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        output_mp4,
    ])
    print(f"Rendered successfully: {output_mp4}")


if __name__ == "__main__":
    main()