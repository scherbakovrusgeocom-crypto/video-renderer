import json
import os
import re
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    from audio_mixer import mix_background_ambience
except Exception as exc:
    print(f"[render_video] audio_mixer unavailable ({exc}), continuing without extra mix")
    mix_background_ambience = None

from media_fetcher import expand_raw_topic_via_ranvik, prepare_scene_assets
from voice_and_subs import (
    clean_speech_text,
    escape_drawtext,
    make_scene_audio,
    probe_duration,
    sanitize_subtitle_text,
    wrap_caption,
)

MIN_TARGET_SEC = 42.0
MAX_TARGET_SEC = 58.0


def run_cmd(cmd: list[str]):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\nSTDERR: {res.stderr}")


def _build_scenes_40_59s(payload: dict) -> tuple[list[dict], str]:
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    raw_scenes = scenario.get("scenes") if isinstance(scenario.get("scenes"), list) else []
    title = clean_speech_text(scenario.get("title") or payload.get("source_input") or "Разбор")
    body = clean_speech_text(payload.get("telegram_post") or payload.get("source_input") or title)

    if len(raw_scenes) < 3 and body:
        expanded_llm = expand_raw_topic_via_ranvik(body)
        if expanded_llm:
            raw_scenes = expanded_llm.get("scenes") or raw_scenes
            title = clean_speech_text(expanded_llm.get("title") or title)

    scenes = []
    seen_vo = set()
    for sc in raw_scenes:
        if not isinstance(sc, dict):
            continue
        vo = clean_speech_text(sc.get("voiceover") or sc.get("caption") or "")
        cap = sanitize_subtitle_text(sc.get("caption") or vo, fallback=title)
        vp = clean_speech_text(sc.get("visual_prompt") or cap or vo)
        norm_vo = re.sub(r"\W+", " ", vo.lower()).strip()
        if norm_vo and norm_vo in seen_vo:
            continue
        if norm_vo:
            seen_vo.add(norm_vo)
        try:
            dur = float(sc.get("duration_sec")) if sc.get("duration_sec") is not None else 8.0
        except Exception:
            dur = 8.0
        dur = max(5.5, min(dur, 13.0))
        if vo or cap:
            scenes.append({
                "duration_sec": dur,
                "caption": cap[:70],
                "voiceover": (vo or cap)[:280],
                "visual_prompt": vp[:300],
            })

    if not scenes:
        parts = [p.strip() for p in re.split(r"[.!?]+", body) if len(p.strip()) > 5]
        if not parts:
            parts = [title]
        for p in parts[:6]:
            norm_p = re.sub(r"\W+", " ", p.lower()).strip()
            if norm_p and norm_p in seen_vo:
                continue
            if norm_p:
                seen_vo.add(norm_p)
            scenes.append({
                "duration_sec": 8.0,
                "caption": sanitize_subtitle_text(p[:60], fallback=title),
                "voiceover": p[:260],
                "visual_prompt": p[:260],
            })

    total = sum(float(s["duration_sec"]) for s in scenes)
    if total < MIN_TARGET_SEC and scenes:
        add_each = (MIN_TARGET_SEC - total) / len(scenes)
        for s in scenes:
            s["duration_sec"] = min(14.0, round(float(s["duration_sec"]) + add_each, 1))
    elif total > MAX_TARGET_SEC and scenes:
        scale = (MAX_TARGET_SEC - 2.0) / total
        for s in scenes:
            s["duration_sec"] = max(5.0, round(float(s["duration_sec"]) * scale, 1))

    return scenes[:8], title


def _render_scene(scene: dict, idx: int, asset: dict, work_dir: Path, fallback_title: str) -> tuple[str, float]:
    min_dur = max(5.0, float(scene.get("duration_sec") or 7.0))
    voice_wav = str(work_dir / f"scene_{idx}_voice.wav")
    actual_dur = make_scene_audio(scene.get("voiceover") or fallback_title, voice_wav, min_dur)
    actual_dur = min(actual_dur, 15.0)

    clean_cap = sanitize_subtitle_text(
        scene.get("caption") or scene.get("voiceover") or fallback_title,
        fallback=fallback_title,
    )
    cap_wrapped = wrap_caption(clean_cap, max_chars=23, max_lines=2)
    cap_esc = escape_drawtext(cap_wrapped)
    fps = 30
    out_clip = str(work_dir / f"scene_{idx}.mp4")

    if asset.get("type") == "video":
        vf = (
            "scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,"
            "setsar=1,"
            f"drawtext=text='{cap_esc}':fontcolor=white:fontsize=48:line_spacing=12:"
            "box=1:boxcolor=black@0.68:boxborderw=20:x=(w-text_w)/2:y=h*0.72"
        )
        run_cmd([
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", asset["path"],
            "-i", voice_wav,
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "fast", "-crf", "21",
            "-pix_fmt", "yuv420p", "-r", str(fps),
            "-c:a", "aac", "-b:a", "128k",
            "-t", f"{actual_dur:.2f}",
            out_clip,
        ])
        return out_clip, round(actual_dur, 2)

    frames = max(60, int(round(actual_dur * fps)))
    mode = idx % 3
    if mode == 0:
        z_expr = "min(zoom+0.0007,1.12)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif mode == 1:
        z_expr = "if(eq(on,1),1.12,max(zoom-0.0007,1.0))"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    else:
        z_expr = "1.08"
        x_expr = f"(iw-iw/zoom)*(0.5+0.4*sin(on/{max(1, frames)}*3.14159))"
        y_expr = "ih/2-(ih/zoom/2)"

    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,"
        "scale=1620:2880,"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s=1080x1920:fps={fps},"
        "setsar=1,"
        f"drawtext=text='{cap_esc}':fontcolor=white:fontsize=48:line_spacing=12:"
        "box=1:boxcolor=black@0.68:boxborderw=20:x=(w-text_w)/2:y=h*0.72"
    )
    run_cmd([
        "ffmpeg", "-y",
        "-loop", "1", "-i", asset["path"],
        "-i", voice_wav,
        "-vf", vf,
        "-c:v", "libx264", "-preset", "fast", "-crf", "21",
        "-pix_fmt", "yuv420p", "-r", str(fps),
        "-c:a", "aac", "-b:a", "128k",
        "-t", f"{actual_dur:.2f}",
        out_clip,
    ])
    return out_clip, round(actual_dur, 2)


def _concat_clips(entries: list[tuple[str, float]], output_mp4: str, work_dir: Path):
    fade = 0.35
    if len(entries) == 1:
        run_cmd([
            "ffmpeg", "-y", "-i", entries[0][0],
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            output_mp4,
        ])
        return

    try:
        inputs = []
        for path, _ in entries:
            inputs.extend(["-i", path])

        filters = []
        v_prev = "[0:v]"
        a_prev = "[0:a]"
        offset = 0.0
        transitions = ["fade", "slideleft", "slideright", "smoothup"]

        for i in range(1, len(entries)):
            prev_dur = entries[i - 1][1]
            offset = max(0.5, offset + prev_dur - fade)
            tr = transitions[(i - 1) % len(transitions)]
            v_next = f"[v{i}]" if i < len(entries) - 1 else "[vout]"
            a_next = f"[a{i}]" if i < len(entries) - 1 else "[aout]"
            filters.append(f"{v_prev}[{i}:v]xfade=transition={tr}:duration={fade:.2f}:offset={offset:.2f}{v_next}")
            filters.append(f"{a_prev}[{i}:a]acrossfade=d={fade:.2f}{a_next}")
            v_prev = v_next
            a_prev = a_next

        run_cmd([
            "ffmpeg", "-y",
            *inputs,
            "-filter_complex", ";".join(filters),
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "21",
            "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            output_mp4,
        ])
        return
    except Exception as exc:
        print(f"[render_video] xfade fallback to concat: {exc}")

    concat_list = work_dir / "concat.txt"
    concat_list.write_text("\n".join(f"file '{os.path.abspath(p)}'" for p, _ in entries), encoding="utf-8")
    run_cmd([
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0", "-i", str(concat_list),
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        output_mp4,
    ])


def main():
    if len(sys.argv) < 3:
        raise RuntimeError("Usage: python3 scripts/render_video.py <payload.json> <output.mp4>")

    payload_path = sys.argv[1]
    output_mp4 = sys.argv[2]
    work_dir = Path(os.path.dirname(os.path.abspath(output_mp4)) or "work")
    work_dir.mkdir(parents=True, exist_ok=True)

    with open(payload_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    scenes, title = _build_scenes_40_59s(payload)
    assets = prepare_scene_assets(scenes, payload.get("media_urls") or [], work_dir)
    print("Scene sources:", [a.get("source") for a in assets])

    entries = []
    for i, sc in enumerate(scenes):
        clip, dur = _render_scene(sc, i, assets[i], work_dir, title)
        entries.append((clip, dur))

    raw_merged = str(work_dir / "merged_raw.mp4")
    _concat_clips(entries, raw_merged, work_dir)
    final_dur = probe_duration(raw_merged, fallback=sum(d for _, d in entries))

    if callable(mix_background_ambience):
        bg_audio = str(payload.get("bg_audio_path") or os.getenv("BG_AUDIO_PATH") or "").strip()
        mixed_path = mix_background_ambience(raw_merged, output_mp4, final_dur, work_dir, bg_audio_path=bg_audio)
        if mixed_path != output_mp4 and os.path.exists(mixed_path):
            os.replace(mixed_path, output_mp4)
    elif os.path.exists(raw_merged):
        os.replace(raw_merged, output_mp4)

    actual_out_dur = probe_duration(output_mp4, fallback=final_dur)
    print(f"Rendered successfully: {output_mp4} (duration={actual_out_dur:.2f}s, scenes={len(entries)})")


if __name__ == "__main__":
    main()