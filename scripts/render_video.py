import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from audio_mixer import mix_background_ambience
from voice_and_subs import (
    clean_speech_text,
    escape_drawtext,
    make_scene_audio,
    probe_duration,
    wrap_caption,
)

WIDTH = 1080
HEIGHT = 1920
FPS = 30
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _find_font() -> str:
    candidates = [
        FONT_PATH,
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for p in candidates:
        if os.path.exists(p) and os.path.getsize(p) > 1000:
            return p
    return ""


def _load_payload(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            if isinstance(obj.get("client_payload"), dict):
                return obj["client_payload"]
            return obj
    except Exception:
        pass
    return {}


def _extract_scenes(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    raw_scenes = (
        scenario.get("scenes")
        or payload.get("scenes")
        or []
    )
    scenes: List[Dict[str, Any]] = []
    if isinstance(raw_scenes, list):
        for idx, item in enumerate(raw_scenes, start=1):
            if isinstance(item, dict):
                scenes.append(
                    {
                        "scene_number": item.get("scene_number") or idx,
                        "role": str(item.get("role") or ""),
                        "voiceover": str(
                            item.get("voiceover")
                            or item.get("narration")
                            or item.get("text")
                            or ""
                        ),
                        "caption": str(
                            item.get("caption")
                            or item.get("subtitle")
                            or item.get("voiceover")
                            or ""
                        ),
                        "visual_prompt": str(
                            item.get("visual_prompt")
                            or item.get("prompt")
                            or item.get("visual")
                            or ""
                        ),
                        "duration_sec": float(item.get("duration_sec") or item.get("duration") or 6.0),
                    }
                )
            elif isinstance(item, str) and item.strip():
                scenes.append(
                    {
                        "scene_number": idx,
                        "role": "",
                        "voiceover": item.strip(),
                        "caption": item.strip(),
                        "visual_prompt": item.strip(),
                        "duration_sec": 6.0,
                    }
                )

    if not scenes:
        fallback_text = (
            str(scenario.get("hook") or "")
            + " "
            + str(scenario.get("body") or "")
            + " "
            + str(scenario.get("cta") or "")
            or str(payload.get("source_input") or "")
            or "Смотрите интересную историю и подробности."
        ).strip()
        chunks = [p.strip() for p in re.split(r"(?<=[.!?])\s+", fallback_text) if p.strip()]
        if not chunks:
            chunks = [fallback_text]
        for idx, ch in enumerate(chunks[:6], start=1):
            scenes.append(
                {
                    "scene_number": idx,
                    "role": "hook" if idx == 1 else ("cta" if idx == len(chunks[:6]) else "body"),
                    "voiceover": ch,
                    "caption": ch,
                    "visual_prompt": f"{payload.get('source_input') or 'story scene'} — {ch}",
                    "duration_sec": 6.0,
                }
            )
    return scenes


def _fetch_assets(payload: Dict[str, Any], scenes: List[Dict[str, Any]], work_dir: Path) -> List[Dict[str, Any]]:
    try:
        import media_fetcher  # type: ignore

        for fn_name in ("prepare_scene_assets", "fetch_media_for_scenes", "build_scene_assets"):
            fn = getattr(media_fetcher, fn_name, None)
            if callable(fn):
                for call_args, call_kwargs in (
                    ((scenes, payload, work_dir), {}),
                    ((scenes, work_dir), {}),
                    ((payload, work_dir), {}),
                ):
                    try:
                        res = fn(*call_args, **call_kwargs)
                        if isinstance(res, list) and res:
                            return res
                    except TypeError:
                        continue
    except Exception as exc:
        print(f"[render_video] media_fetcher notice: {exc}")

    assets: List[Dict[str, Any]] = []
    img_path = work_dir / "fallback_bg.png"
    if not img_path.exists():
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=0x141923:s={WIDTH}x{HEIGHT}:d=2",
                "-frames:v",
                "1",
                str(img_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    for _ in scenes:
        assets.append({"type": "image", "kind": "image", "path": str(img_path)})
    return assets


def _split_subtitle_chunks(text: str, total_dur: float) -> List[Tuple[float, float, str]]:
    cleaned = clean_speech_text(text)
    if not cleaned:
        return []

    words = cleaned.split()
    groups: List[str] = []
    cur: List[str] = []
    for w in words:
        cur.append(w)
        if len(cur) >= 4 or len(" ".join(cur)) >= 26:
            groups.append(" ".join(cur))
            cur = []
    if cur:
        if groups and len(cur) == 1 and len(groups[-1]) + len(cur[0]) <= 28:
            groups[-1] = f"{groups[-1]} {cur[0]}"
        else:
            groups.append(" ".join(cur))

    n = max(1, len(groups))
    step = max(0.8, float(total_dur) / n)
    out: List[Tuple[float, float, str]] = []
    for i, g in enumerate(groups):
        wrapped = wrap_caption(g, max_chars=20, max_lines=2)
        if not wrapped:
            continue
        start = round(i * step, 2)
        end = round(min(float(total_dur), (i + 1) * step), 2)
        if end <= start:
            end = round(min(float(total_dur), start + 0.8), 2)
        out.append((start, end, wrapped))
    return out


def _build_subtitle_filter(text: str, total_dur: float, font_path: str) -> str:
    if not font_path:
        return ""
    chunks = _split_subtitle_chunks(text, total_dur)
    if not chunks:
        return ""

    filters: List[str] = []
    for start, end, chunk in chunks:
        esc = escape_drawtext(chunk)
        if not esc:
            continue
        draw = (
            f"drawtext=fontfile='{font_path}':text='{esc}':"
            f"fontcolor=white:fontsize=54:line_spacing=10:"
            f"borderw=4:bordercolor=black@0.85:"
            f"box=1:boxcolor=black@0.42:boxborderw=16:"
            f"x=(w-text_w)/2:y=h-430:"
            f"enable='between(t,{start:.2f},{end:.2f})'"
        )
        filters.append(draw)
    return ",".join(filters)


def _render_single_scene(
    idx: int,
    scene: Dict[str, Any],
    asset: Dict[str, Any],
    payload: Dict[str, Any],
    work_dir: Path,
    font_path: str,
) -> Optional[Path]:
    mode = str(payload.get("mode") or payload.get("content_mode") or "cinema_story").strip()
    role = str(scene.get("role") or "")
    min_dur = float(scene.get("duration_sec") or 6.0)
    voice_text = str(scene.get("voiceover") or scene.get("caption") or "").strip()
    caption_text = str(scene.get("caption") or scene.get("voiceover") or "").strip()

    audio_wav = work_dir / f"scene_{idx:02d}.wav"
    dur, voice_src = make_scene_audio(
        text=voice_text,
        out_wav=str(audio_wav),
        min_dur_sec=min_dur,
        mode=mode,
        role=role,
        scene_index=idx,
    )
    dur = max(3.0, min(float(dur or min_dur), 16.0))
    total_frames = max(1, int(round(dur * FPS)))

    asset_path_str = str(asset.get("path") or asset.get("file_path") or "").strip()
    asset_path = Path(asset_path_str) if asset_path_str else None
    kind = str(asset.get("kind") or asset.get("type") or "").lower()

    is_video = bool(
        asset_path
        and asset_path.exists()
        and (kind == "video" or asset_path.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv"})
    )
    is_image = bool(
        asset_path
        and asset_path.exists()
        and not is_video
    )

    out_clip = work_dir / f"clip_{idx:02d}.mp4"
    sub_filter = _build_subtitle_filter(caption_text, dur, font_path)

    if is_video and asset_path is not None:
        v_chain = (
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={WIDTH}:{HEIGHT},fps={FPS},setsar=1,format=yuv420p"
        )
        if sub_filter:
            v_chain = f"{v_chain},{sub_filter}"
        cmd = [
            "ffmpeg",
            "-y",
            "-stream_loop",
            "-1",
            "-i",
            str(asset_path),
            "-i",
            str(audio_wav),
            "-t",
            f"{dur:.2f}",
            "-vf",
            v_chain,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-shortest",
            str(out_clip),
        ]
    elif is_image and asset_path is not None:
        if idx % 2 == 1:
            z_expr = "min(zoom+0.0012,1.12)"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = "ih/2-(ih/zoom/2)"
        else:
            z_expr = "if(eq(on,1),1.10,max(zoom-0.0010,1.0))"
            x_expr = f"((iw-iw/zoom)/2)*(1+sin(on/{max(1, total_frames)}*3.1415)*0.15)"
            y_expr = "ih/2-(ih/zoom/2)"
        v_chain = (
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={WIDTH}:{HEIGHT},setsar=1,"
            f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={total_frames}:s={WIDTH}x{HEIGHT}:fps={FPS},"
            f"setsar=1,format=yuv420p"
        )
        if sub_filter:
            v_chain = f"{v_chain},{sub_filter}"
        cmd = [
            "ffmpeg",
            "-y",
            "-loop",
            "1",
            "-i",
            str(asset_path),
            "-i",
            str(audio_wav),
            "-t",
            f"{dur:.2f}",
            "-vf",
            v_chain,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-shortest",
            str(out_clip),
        ]
    else:
        v_chain = f"color=c=0x121822:s={WIDTH}x{HEIGHT}:r={FPS},format=yuv420p"
        if sub_filter:
            v_chain = f"{v_chain},{sub_filter}"
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            v_chain,
            "-i",
            str(audio_wav),
            "-t",
            f"{dur:.2f}",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-shortest",
            str(out_clip),
        ]

    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0 or not out_clip.exists() or out_clip.stat().st_size < 1000:
        print(f"[render_video] Scene {idx} failed: {res.stderr[-600:]}")
        return None

    print(f"[render_video] Scene {idx}: dur={dur:.2f}s, voice={voice_src}, type={'video' if is_video else 'image'}")
    return out_clip


def _concat_clips(clips: List[Path], concat_out: Path, work_dir: Path) -> bool:
    list_file = work_dir / "clips.txt"
    lines = [f"file '{c.resolve()}'" for c in clips]
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    res = subprocess.run(
        [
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
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            str(concat_out),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.returncode == 0 and concat_out.exists() and concat_out.stat().st_size > 2000


def _parse_args(argv: List[str]) -> Tuple[Path, Path]:
    payload_path: Optional[Path] = None
    out_path: Optional[Path] = None
    for arg in argv[1:]:
        p = Path(arg)
        if p.suffix.lower() == ".json":
            payload_path = p
        elif p.suffix.lower() == ".mp4":
            out_path = p
    return (
        payload_path or Path("work/payload.json"),
        out_path or Path("work/output.mp4"),
    )


def main() -> None:
    payload_path, out_path = _parse_args(sys.argv)
    work_dir = Path("work")
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    payload = _load_payload(payload_path)
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    scenes = _extract_scenes(payload)
    assets = _fetch_assets(payload, scenes, work_dir)
    font_path = _find_font()

    clips: List[Path] = []
    for idx, sc in enumerate(scenes, start=1):
        asset = assets[idx - 1] if idx - 1 < len(assets) else {}
        clip = _render_single_scene(idx, sc, asset, payload, work_dir, font_path)
        if clip is not None:
            clips.append(clip)

    if not clips:
        raise RuntimeError("No scene clips were rendered.")

    raw_merged = work_dir / "merged_raw.mp4"
    if not _concat_clips(clips, raw_merged, work_dir):
        raise RuntimeError("Failed to concatenate scene clips.")

    mode = str(
        payload.get("mode")
        or payload.get("content_mode")
        or scenario.get("mode")
        or "cinema_story"
    ).strip()
    ambience_prompt = (
        scenario.get("ambience_prompt")
        or scenario.get("sfx_prompt")
        or payload.get("ambience_prompt")
    )
    enable_sfx = str(os.getenv("ENABLE_SFX", "1")).strip().lower() not in {"0", "false", "no"}

    mix_background_ambience(
        video_in=raw_merged,
        video_out=out_path,
        work_dir=work_dir,
        mode=mode,
        ambience_prompt=ambience_prompt,
        enable_sfx=enable_sfx,
    )

    if not out_path.exists() or out_path.stat().st_size < 2000:
        shutil.copy2(raw_merged, out_path)

    final_mirror = Path("output/final_9x16.mp4")
    final_mirror.parent.mkdir(parents=True, exist_ok=True)
    if out_path.resolve() != final_mirror.resolve():
        shutil.copy2(out_path, final_mirror)

    total_dur = probe_duration(str(out_path), fallback=0.0)
    print(f"[render_video] Done: {out_path.resolve()} ({total_dur:.1f}s)")


if __name__ == "__main__":
    main()
