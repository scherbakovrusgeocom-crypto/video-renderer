import json
import math
import os
import subprocess
import sys

from media_fetcher import prepare_scene_media
from voice_and_subs import escape_drawtext, make_scene_audio, probe_duration_sec, wrap_caption


def run_cmd(cmd):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\nSTDERR: {res.stderr}")


def _make_ambient_wav(duration_sec, out_wav):
    """Генерирует очень тихий атмосферный фон (pink/brown noise), чтобы не было мертвой тишины."""
    dur = max(3.0, float(duration_sec))
    af = (
        f"anoisesrc=color=brown:amplitude=0.025:r=44100:d={dur:.2f},"
        f"lowpass=f=420,highpass=f=60,"
        f"volume=0.14,aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    )
    run_cmd([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", af,
        "-t", f"{dur:.2f}",
        out_wav,
    ])
    return out_wav


def render_scene(scene, idx, work_dir, media_item, fallback_title):
    raw_duration = int(scene.get("duration_sec") or 5)
    raw_duration = max(3, min(raw_duration, 15))

    raw_caption = scene.get("caption") or scene.get("voiceover") or fallback_title or f"СЦЕНА {idx + 1}"
    caption_wrapped = wrap_caption(raw_caption, max_chars=22, max_lines=2)
    caption_esc = escape_drawtext(caption_wrapped)

    voiceover = str(scene.get("voiceover") or scene.get("caption") or fallback_title or "").strip()
    voice_wav = os.path.join(work_dir, f"scene_{idx}_voice.wav")
    _, duration = make_scene_audio(voiceover, voice_wav, raw_duration)

    # Подмешиваем легкий фоновый эмбиент под голос
    amb_wav = os.path.join(work_dir, f"scene_{idx}_amb.wav")
    _make_ambient_wav(duration, amb_wav)
    mixed_audio = os.path.join(work_dir, f"scene_{idx}_audio.wav")
    run_cmd([
        "ffmpeg", "-y",
        "-i", voice_wav,
        "-i", amb_wav,
        "-filter_complex",
        "[0:a]volume=1.0[v];[1:a]volume=0.85[a];[v][a]amix=inputs=2:duration=first:dropout_transition=1,loudnorm=I=-16:TP=-1.5:LRA=11[outa]",
        "-map", "[outa]",
        "-ar", "44100", "-ac", "2",
        "-t", f"{duration:.2f}",
        mixed_audio,
    ])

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
            "-i", mixed_audio,
            "-vf", vf,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "128k",
            "-t", f"{duration:.2f}",
            video_part,
        ])
    else:
        # Чередуем зум внутрь, отъезд и горизонтальную проводку
        mode = idx % 3
        frames_cnt = max(60, int(duration * 30))
        if mode == 0:
            z_expr = "min(zoom+0.0008,1.12)"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = "ih/2-(ih/zoom/2)"
        elif mode == 1:
            z_expr = "if(eq(on,1),1.12,max(zoom-0.0008,1.0))"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = "ih/2-(ih/zoom/2)"
        else:
            z_expr = "1.08"
            x_expr = f"(iw-iw/zoom)*(0.5+0.4*sin(on/{max(1, frames_cnt)}*3.14159))"
            y_expr = "ih/2-(ih/zoom/2)"

        vf = (
            f"scale=1200:2134:force_original_aspect_ratio=increase,"
            f"crop=1200:2134,"
            f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames_cnt}:s=1080x1920:fps=30,"
            f"setsar=1,{sub_filter}"
        )
        run_cmd([
            "ffmpeg", "-y",
            "-loop", "1", "-i", media_path,
            "-i", mixed_audio,
            "-vf", vf,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "128k",
            "-t", f"{duration:.2f}",
            video_part,
        ])

    return video_part, round(duration, 2)


def _concat_with_xfade(scene_entries, output_mp4, work_dir):
    """Склеивает сцены с плавным переходом xfade/acrossfade; при ошибке падает на обычный concat."""
    fade_sec = 0.35
    if len(scene_entries) == 1:
        run_cmd([
            "ffmpeg", "-y", "-i", scene_entries[0][0],
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            output_mp4,
        ])
        return

    try:
        inputs = []
        for path, _ in scene_entries:
            inputs.extend(["-i", path])

        filters = []
        v_prev = "[0:v]"
        a_prev = "[0:a]"
        offset = 0.0
        transitions = ["fade", "slideleft", "slideright", "smoothup"]

        for i in range(1, len(scene_entries)):
            prev_dur = scene_entries[i - 1][1]
            offset = max(0.5, offset + prev_dur - fade_sec)
            tr = transitions[(i - 1) % len(transitions)]
            v_next = f"[v{i}]" if i < len(scene_entries) - 1 else "[vout]"
            a_next = f"[a{i}]" if i < len(scene_entries) - 1 else "[aout]"
            filters.append(
                f"{v_prev}[{i}:v]xfade=transition={tr}:duration={fade_sec:.2f}:offset={offset:.2f}{v_next}"
            )
            filters.append(
                f"{a_prev}[{i}:a]acrossfade=d={fade_sec:.2f}{a_next}"
            )
            v_prev = v_next
            a_prev = a_next

        filter_complex = ";".join(filters)
        run_cmd([
            "ffmpeg", "-y",
            *inputs,
            "-filter_complex", filter_complex,
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            output_mp4,
        ])
        return
    except Exception as e:
        print(f"xfade fallback to concat: {e}")

    concat_list = os.path.join(work_dir, "concat.txt")
    with open(concat_list, "w", encoding="utf-8") as f:
        for sf, _ in scene_entries:
            f.write(f"file '{os.path.abspath(sf)}'\n")

    run_cmd([
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0", "-i", concat_list,
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        output_mp4,
    ])


def _verify_output_mp4(output_mp4):
    if not os.path.exists(output_mp4) or os.path.getsize(output_mp4) < 10000:
        raise RuntimeError(f"Output MP4 is missing or too small: {output_mp4}")
    dur = probe_duration_sec(output_mp4, fallback_sec=0.0)
    if dur <= 0.5:
        raise RuntimeError(f"Output MP4 has invalid duration: {dur}")
    res = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height",
            "-of", "json",
            output_mp4,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    info = json.loads(res.stdout or "{}")
    streams = info.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not v_streams or not a_streams:
        raise RuntimeError(f"Missing video or audio stream in {output_mp4}: {streams}")
    w = v_streams[0].get("width")
    h = v_streams[0].get("height")
    print(f"Verified MP4: {w}x{h}, duration={dur:.2f}s, size={os.path.getsize(output_mp4)}B, audio=OK")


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
    scene_entries = []
    for i, sc in enumerate(selected_scenes):
        sf, dur = render_scene(sc, i, work_dir, media_items[i], title)
        scene_entries.append((sf, dur))

    _concat_with_xfade(scene_entries, output_mp4, work_dir)
    _verify_output_mp4(output_mp4)
    print(f"Rendered successfully: {output_mp4}")


if __name__ == "__main__":
    main()