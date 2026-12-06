import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _run_cmd(cmd: list[str], label: str = "ffmpeg") -> None:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"{label} failed ({res.returncode}): {' '.join(cmd)}\nSTDERR: {res.stderr[-800:]}")


def _clean_text(text: str) -> str:
    s = str(text or "")
    s = re.sub(r"[{}\[\]`]", " ", s)
    s = re.sub(r"\b(scene_number|visual_prompt|voiceover|caption|title|role|duration_sec)\s*:\s*", " ", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _wrap_caption_fallback(text: str, max_chars: int = 22, max_lines: int = 2) -> str:
    words = _clean_text(text).split()
    if not words:
        return ""
    lines = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if len(cand) <= max_chars:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            if len(lines) >= max_lines:
                break
            cur = w[:max_chars]
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return "\n".join(lines)


def _escape_drawtext_fallback(text: str) -> str:
    t = str(text or "").replace("\\", "\\\\")
    t = t.replace(":", "\\:").replace("'", "").replace('"', "").replace("%", "\\%")
    t = t.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return t.strip()


def _probe_duration_fallback(path: str, fallback: float = 6.0) -> float:
    try:
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            val = float(r.stdout.strip())
            if val > 0.2:
                return val
    except Exception:
        pass
    return float(fallback)


async def _synth_edge_fallback(text: str, out_mp3: str, voice: str = "ru-RU-DmitryNeural") -> None:
    import edge_tts

    comm = edge_tts.Communicate(text=text, voice=voice)
    await comm.save(out_mp3)


def _make_scene_audio_fallback(text: str, out_wav: str, min_dur_sec: float) -> tuple[float, str]:
    clean = _clean_text(text) or "Смотрите детали"
    mp3_path = out_wav + ".mp3"
    try:
        asyncio.run(_synth_edge_fallback(clean, mp3_path, "ru-RU-DmitryNeural"))
        if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 500:
            tts_dur = _probe_duration_fallback(mp3_path, fallback=min_dur_sec)
            dur = max(float(min_dur_sec), round(tts_dur + 0.4, 2))
            _run_cmd(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    mp3_path,
                    "-af",
                    f"apad=whole_dur={dur:.2f},aresample=44100",
                    "-ac",
                    "2",
                    "-t",
                    f"{dur:.2f}",
                    out_wav,
                ],
                "ffmpeg audio",
            )
            return dur, "edge_tts:ru-RU-DmitryNeural"
    except Exception as exc:
        print(f"[render_video] TTS fallback to silence: {exc}")

    dur = max(3.5, float(min_dur_sec))
    _run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            f"{dur:.2f}",
            out_wav,
        ],
        "ffmpeg silence",
    )
    return dur, "silent_fallback"


def _make_solid_image(dest_jpg: Path, idx: int) -> str:
    colors = ["#0f2027", "#141e30", "#1f1c2c", "#182848"]
    bg = colors[idx % len(colors)]
    _run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={bg}:s=1080x1920:d=1",
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(dest_jpg),
        ],
        "ffmpeg bg",
    )
    return str(dest_jpg)


def _normalize_assets(scenes: list[dict], media_urls: list[str], work_dir: Path, mode: str) -> list[dict]:
    try:
        from media_fetcher import prepare_scene_assets

        prepared = prepare_scene_assets(scenes, media_urls, work_dir, mode=mode)
        if isinstance(prepared, list) and len(prepared) >= len(scenes):
            ok_items = []
            for item in prepared:
                if isinstance(item, dict) and item.get("path") and os.path.exists(str(item["path"])):
                    kind = str(item.get("kind") or item.get("type") or "image").lower()
                    ok_items.append(
                        {
                            "kind": kind,
                            "type": kind,
                            "path": str(item["path"]),
                            "source": item.get("source", "prepared"),
                        }
                    )
            if len(ok_items) >= len(scenes):
                return ok_items
    except Exception as exc:
        print(f"[render_video] prepare_scene_assets fallback: {exc}")

    assets_dir = work_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for idx in range(len(scenes)):
        img_p = assets_dir / f"fallback_{idx}.jpg"
        _make_solid_image(img_p, idx)
        out.append({"kind": "image", "type": "image", "path": str(img_p), "source": "fallback"})
    return out


def _render_scene_clip(
    scene: dict,
    idx: int,
    asset: dict,
    work_dir: Path,
    fallback_title: str,
    mode: str,
    make_audio_fn,
    wrap_fn,
    escape_fn,
    probe_fn,
) -> tuple[str, float]:
    target_dur = int(scene.get("duration_sec") or 7)
    target_dur = max(3, min(target_dur, 15))

    voice_text = _clean_text(scene.get("voiceover") or scene.get("caption") or fallback_title or f"Сцена {idx + 1}")
    raw_cap = scene.get("caption") or voice_text or f"СЦЕНА {idx + 1}"
    wrapped_cap = wrap_fn(raw_cap, max_chars=22, max_lines=2)
    single_line_cap = " ".join(str(wrapped_cap or "").splitlines()).strip()
    cap_esc = escape_fn(single_line_cap)

    audio_wav = str(work_dir / f"scene_{idx}_audio.wav")
    role = str(scene.get("role") or "")
    try:
        audio_raw = make_audio_fn(
            voice_text,
            audio_wav,
            float(target_dur),
            mode=mode,
            role=role,
            scene_index=idx + 1,
        )
    except TypeError:
        audio_raw = make_audio_fn(voice_text, audio_wav, float(target_dur))

    if isinstance(audio_raw, (tuple, list)):
        dur_val = audio_raw[0] if len(audio_raw) > 0 else target_dur
        audio_src = audio_raw[1] if len(audio_raw) > 1 else "unknown"
    else:
        dur_val = audio_raw
        audio_src = "unknown"

    dur = max(3.0, min(float(dur_val or target_dur), 16.0))
    asset_src = str((asset or {}).get("source") or "unknown")
    print(f"[render_video] Scene {idx + 1}: dur={dur:.2f}s, voice={audio_src}, asset={asset_src}")

    clip_mp4 = str(work_dir / f"scene_{idx}.mp4")
    asset_type = str((asset or {}).get("kind") or (asset or {}).get("type") or "image").lower()
    asset_path = str((asset or {}).get("path") or "")

    if not asset_path or not os.path.exists(asset_path) or os.path.getsize(asset_path) < 500:
        asset_path = _make_solid_image(work_dir / f"emergency_{idx}.jpg", idx)
        asset_type = "image"

    vf_parts = [
        "scale=1080:1920:force_original_aspect_ratio=increase",
        "crop=1080:1920",
        "setsar=1",
        "fps=30",
        "format=yuv420p",
    ]
    if cap_esc:
        vf_parts.append(
            f"drawtext=text='{cap_esc}':fontcolor=white:fontsize=54:"
            f"box=1:boxcolor=black@0.65:boxborderw=18:x=(w-text_w)/2:y=h*0.74"
        )
    vf = ",".join(vf_parts)

    cmd = [
        "ffmpeg",
        "-y",
        "-stream_loop",
        "-1",
        "-i",
        asset_path,
        "-i",
        audio_wav,
        "-vf",
        vf,
        "-t",
        f"{dur:.2f}",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "23",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        clip_mp4,
    ] if asset_type == "video" else [
        "ffmpeg",
        "-y",
        "-loop",
        "1",
        "-i",
        asset_path,
        "-i",
        audio_wav,
        "-vf",
        vf,
        "-t",
        f"{dur:.2f}",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "23",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        clip_mp4,
    ]

    _run_cmd(cmd, f"render scene {idx}")
    actual_dur = probe_fn(clip_mp4, fallback=dur)
    return clip_mp4, actual_dur


def _concat_clips(clips: list[str], raw_merged_mp4: str, work_dir: Path) -> None:
    concat_txt = work_dir / "concat.txt"
    lines = []
    for c in clips:
        abs_p = str(Path(c).resolve()).replace("'", "'\\''")
        lines.append(f"file '{abs_p}'")
    concat_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

    _run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_txt),
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            raw_merged_mp4,
        ],
        "concat clips",
    )


def main() -> None:
    if len(sys.argv) < 3:
        raise RuntimeError("Usage: python3 scripts/render_video.py <payload.json> <output.mp4>")

    payload_path = Path(sys.argv[1])
    output_mp4 = Path(sys.argv[2])
    work_dir = output_mp4.parent if str(output_mp4.parent) not in ("", ".") else Path("work")
    work_dir.mkdir(parents=True, exist_ok=True)
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    if not payload_path.exists():
        raise RuntimeError(f"Payload file not found: {payload_path}")

    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    scenes = scenario.get("scenes") if isinstance(scenario.get("scenes"), list) else []
    media_urls = payload.get("media_urls") if isinstance(payload.get("media_urls"), list) else []
    mode = str(scenario.get("mode") or payload.get("mode") or "cinema_story").strip()
    ambience_prompt = str(scenario.get("ambience_prompt") or "").strip() or None
    fallback_title = str(scenario.get("title") or payload.get("source_input") or "Склад Мужика").strip()

    print(f"[render_video] Mode={mode}, scenes={len(scenes)}, media_urls={len(media_urls)}")

    if not scenes:
        scenes = [
            {"scene_number": i + 1, "duration_sec": 7, "caption": fallback_title[:35], "voiceover": fallback_title}
            for i in range(7)
        ]

    try:
        from voice_and_subs import make_scene_audio as vs_make_audio
    except Exception:
        vs_make_audio = _make_scene_audio_fallback

    try:
        from voice_and_subs import wrap_caption as vs_wrap
    except Exception:
        vs_wrap = _wrap_caption_fallback

    try:
        from voice_and_subs import escape_drawtext as vs_escape
    except Exception:
        vs_escape = _escape_drawtext_fallback

    try:
        from voice_and_subs import probe_duration as vs_probe
    except Exception:
        vs_probe = _probe_duration_fallback

    assets = _normalize_assets(scenes, media_urls, work_dir, mode=mode)
    clips = []
    total_dur = 0.0

    for idx, sc in enumerate(scenes):
        asset = assets[idx % len(assets)] if assets else {"kind": "image", "type": "image", "path": ""}
        clip_path, clip_dur = _render_scene_clip(
            scene=sc,
            idx=idx,
            asset=asset,
            work_dir=work_dir,
            fallback_title=fallback_title,
            mode=mode,
            make_audio_fn=vs_make_audio,
            wrap_fn=vs_wrap,
            escape_fn=vs_escape,
            probe_fn=vs_probe,
        )
        clips.append(clip_path)
        total_dur += clip_dur

    if not clips:
        raise RuntimeError("No scene clips were rendered")

    merged_mp4 = work_dir / "merged_raw.mp4"
    _concat_clips(clips, str(merged_mp4), work_dir)

    final_candidate = merged_mp4
    try:
        from audio_mixer import mix_background_ambience

        mixed = mix_background_ambience(
            merged_mp4,
            output_mp4,
            work_dir,
            mode=mode,
            ambience_prompt=ambience_prompt,
            enable_sfx=True,
        )
        if mixed and Path(mixed).exists() and Path(mixed).stat().st_size >= 1024:
            final_candidate = Path(mixed)
    except Exception as exc:
        print(f"[render_video] mix_background_ambience skipped: {exc}")

    if final_candidate.resolve() != output_mp4.resolve():
        if final_candidate.exists():
            os.replace(str(final_candidate), str(output_mp4))

    if not output_mp4.exists() or output_mp4.stat().st_size < 1024:
        raise RuntimeError(f"Final output MP4 is missing or empty: {output_mp4}")

    mirror_mp4 = Path("output/final_9x16.mp4")
    mirror_mp4.parent.mkdir(parents=True, exist_ok=True)
    if mirror_mp4.resolve() != output_mp4.resolve():
        shutil.copy2(str(output_mp4), str(mirror_mp4))

    final_dur = _probe_duration_fallback(str(output_mp4), fallback=total_dur)
    print(f"[render_video] Done: {output_mp4.resolve()} ({final_dur:.1f}s)")


if __name__ == "__main__":
    main()
