import argparse
import json
import logging
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

from audio_mixer import mix_voice_and_music
from media_fetcher import fetch_scene_media
from voice_and_subs import get_audio_duration_sec, synthesize_voiceover, wrap_subtitle_lines

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("render_video")

WIDTH = 1080
HEIGHT = 1920
FPS = 30
MIN_TOTAL_SEC = 42.0
MAX_TOTAL_SEC = 58.0


def _escape_drawtext(text: str) -> str:
    if not text:
        return ""
    s = text.replace("\\", "\\\\")
    s = s.replace(":", "\\:")
    s = s.replace("'", "’")
    s = s.replace("%", "\\%")
    s = s.replace("[", "\\[").replace("]", "\\]")
    return s


def _find_font_path() -> str:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return ""


def _render_single_scene(
    scene_idx: int,
    media_path: str,
    voice_path: str,
    subtitle_text: str,
    target_dur: float,
    work_dir: Path,
) -> Path:
    """Рендерит одну сцену 1080x1920 из картинки (.jpg/.png) или видео (.mp4) + голос + титры."""
    out_scene = work_dir / f"clip_{scene_idx + 1:02d}.mp4"
    dur = max(2.5, min(float(target_dur), 20.0))
    is_video = str(media_path).lower().endswith(".mp4")

    font_path = _find_font_path()
    escaped_sub = _escape_drawtext(subtitle_text)
    font_opt = f":fontfile='{_escape_drawtext(font_path)}'" if font_path else ""

    sub_filters: List[str] = []
    if escaped_sub:
        sub_filters.append(
            f"drawbox=x=70:y={HEIGHT - 410}:w={WIDTH - 140}:h=170:color=black@0.65:t=fill"
        )
        sub_filters.append(
            f"drawtext=text='{escaped_sub}'{font_opt}:fontsize=44:fontcolor=white:"
            f"x=(w-text_w)/2:y={HEIGHT - 365}:line_spacing=12:shadowcolor=black@0.8:shadowx=2:shadowy=2"
        )

    if is_video:
        vf_parts = [
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase",
            f"crop={WIDTH}:{HEIGHT}",
            f"fps={FPS}",
            "setsar=1",
            "format=yuv420p",
        ] + sub_filters
        input_args = ["-stream_loop", "-1", "-i", media_path]
    else:
        total_frames = max(1, int(math.ceil(dur * FPS)))
        zoom_expr = (
            "min(zoom+0.0008,1.14)"
            if scene_idx % 2 == 0
            else "if(eq(on,1),1.12,max(zoom-0.0007,1.0))"
        )
        vf_parts = [
            f"scale={WIDTH * 2}:{HEIGHT * 2}:force_original_aspect_ratio=decrease",
            f"pad={WIDTH * 2}:{HEIGHT * 2}:(ow-iw)/2:(oh-ih)/2:color=black",
            f"zoompan=z='{zoom_expr}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d={total_frames}:s={WIDTH}x{HEIGHT}:fps={FPS}",
            "setsar=1",
            "format=yuv420p",
        ] + sub_filters
        input_args = ["-loop", "1", "-i", media_path]

    cmd = (
        ["ffmpeg", "-y"]
        + input_args
        + [
            "-i",
            voice_path,
            "-vf",
            ",".join(vf_parts),
            "-t",
            f"{dur:.2f}",
            "-r",
            str(FPS),
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "22",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-shortest",
            str(out_scene),
        ]
    )

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0 or not out_scene.exists() or out_scene.stat().st_size < 1000:
        logger.error("Scene %d render failed:\n%s", scene_idx + 1, (res.stderr or "")[-800:])
        raise RuntimeError(f"Failed to render scene {scene_idx + 1}")

    return out_scene


def _concat_clips(clips: List[Path], out_video: Path) -> Path:
    list_file = out_video.parent / "concat_list.txt"
    with list_file.open("w", encoding="utf-8") as f:
        for clip in clips:
            f.write(f"file '{clip.resolve()}'\n")

    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_file),
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "22",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        str(out_video),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if res.returncode != 0 or not out_video.exists() or out_video.stat().st_size < 1000:
        logger.error("Concat failed:\n%s", (res.stderr or "")[-800:])
        raise RuntimeError("Failed to concatenate scenes")
    return out_video


def _adjust_durations(raw_durations: List[float]) -> List[float]:
    if not raw_durations:
        return [6.0] * 8

    durations = [max(3.0, float(d)) for d in raw_durations]
    total = sum(durations)

    if total < MIN_TOTAL_SEC:
        scale = MIN_TOTAL_SEC / total
        durations = [min(16.0, d * scale) for d in durations]
        while sum(durations) < MIN_TOTAL_SEC:
            for i in range(len(durations)):
                if sum(durations) >= MIN_TOTAL_SEC:
                    break
                durations[i] += 0.5
    elif total > MAX_TOTAL_SEC:
        scale = MAX_TOTAL_SEC / total
        durations = [max(2.5, d * scale) for d in durations]

    return durations


def _load_payload(payload_path: str) -> Dict[str, Any]:
    with open(payload_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and isinstance(data.get("payload"), dict):
        return data["payload"]
    return data if isinstance(data, dict) else {}


def run_render(payload_path: str, output_path: str) -> str:
    payload = _load_payload(payload_path)
    mode = str(payload.get("mode") or "promo_link")
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    scenes = payload.get("scenes") or scenario.get("scenes") or []

    if not isinstance(scenes, list) or not scenes:
        topic = str(
            payload.get("idea")
            or payload.get("topic")
            or scenario.get("title")
            or payload.get("title")
            or "Обзор"
        )
        scenes = [{"voiceover": topic, "caption": topic, "visual_prompt": topic}]

    work_dir = Path(output_path).resolve().parent / "work_render"
    work_dir.mkdir(parents=True, exist_ok=True)

    scene_assets: List[Dict[str, Any]] = []
    sfx_prompts: List[str] = []

    for idx, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            scene = {"voiceover": str(scene)}

        spoken_raw = (
            scene.get("voiceover")
            or scene.get("narration")
            or scene.get("text")
            or scene.get("caption")
            or ""
        )
        sub_raw = scene.get("caption") or scene.get("subtitle") or spoken_raw

        voice_file = str(work_dir / f"voice_{idx + 1:02d}.mp3")
        _, v_dur, engine = synthesize_voiceover(spoken_raw, voice_file, min_duration_sec=4.0)
        logger.info("Scene %d voice (%s): %.2fs", idx + 1, engine, v_dur)

        media_file = fetch_scene_media(scene, scene_index=idx, work_dir=work_dir, mode=mode)
        sub_lines = wrap_subtitle_lines(sub_raw, max_chars_per_line=22, max_lines=2)

        sfx_hint = scene.get("ambience_prompt") or scene.get("sfx_prompt") or scene.get("visual_prompt")
        if isinstance(sfx_hint, str) and sfx_hint.strip():
            sfx_prompts.append(sfx_hint.strip())

        scene_assets.append(
            {
                "media": media_file,
                "voice": voice_file,
                "sub": sub_lines,
                "dur": max(3.5, v_dur + 0.6),
            }
        )

    durations = _adjust_durations([item["dur"] for item in scene_assets])

    rendered_clips: List[Path] = []
    for idx, item in enumerate(scene_assets):
        clip = _render_single_scene(
            scene_idx=idx,
            media_path=item["media"],
            voice_path=item["voice"],
            subtitle_text=item["sub"],
            target_dur=durations[idx],
            work_dir=work_dir,
        )
        rendered_clips.append(clip)

    raw_video = work_dir / "merged_video.mp4"
    _concat_clips(rendered_clips, raw_video)

    voice_concat_list = work_dir / "voices_list.txt"
    with voice_concat_list.open("w", encoding="utf-8") as f:
        for item in scene_assets:
            f.write(f"file '{Path(item['voice']).resolve()}'\n")

    raw_voice_track = work_dir / "voice_all.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(voice_concat_list),
            "-ar",
            "44100",
            "-ac",
            "2",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            str(raw_voice_track),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )

    mixed_audio = work_dir / "final_audio.m4a"
    mix_voice_and_music(
        voice_path=str(raw_voice_track) if raw_voice_track.exists() else scene_assets[0]["voice"],
        out_path=str(mixed_audio),
        sfx_prompts=sfx_prompts,
        mode=mode,
    )

    out_file = Path(output_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)

    mux_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(raw_video),
        "-i",
        str(mixed_audio),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-shortest",
        str(out_file),
    ]
    res = subprocess.run(mux_cmd, capture_output=True, text=True, timeout=120)
    if res.returncode != 0 or not out_file.exists() or out_file.stat().st_size < 1000:
        logger.error("Final mux failed:\n%s", (res.stderr or "")[-800:])
        raise RuntimeError("Failed to mux final video")

    compat_out = Path("output/final_9x16.mp4").resolve()
    compat_out.parent.mkdir(parents=True, exist_ok=True)
    if compat_out != out_file:
        shutil.copy2(out_file, compat_out)

    final_dur = get_audio_duration_sec(str(out_file))
    logger.info("[render_video] Done: %s (%.1fs)", out_file, final_dur)
    return str(out_file)


def main() -> None:
    parser = argparse.ArgumentParser(description="Render vertical 9:16 video")
    parser.add_argument("output_mp4", help="Output MP4 path, e.g. work/output.mp4")
    parser.add_argument("payload_json", help="Payload JSON path, e.g. work/payload.json")
    args = parser.parse_args()
    run_render(args.payload_json, args.output_mp4)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        logger.exception("Render failed: %s", exc)
        sys.exit(1)