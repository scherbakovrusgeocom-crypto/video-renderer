import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("render_video")

WIDTH = 1080
HEIGHT = 1920
FPS = 30
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".mkv")

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _load_local_module(filename: str, module_name: str) -> Any:
    file_path = SCRIPTS_DIR / filename
    if not file_path.exists():
        return None
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if not spec or not spec.loader:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
        return mod
    except Exception as exc:
        logger.warning("Failed loading %s: %s", filename, exc)
        sys.modules.pop(module_name, None)
        return None


MOD_VOICE = _load_local_module("voice_and_subs.py", "voice_and_subs")
MOD_MEDIA = _load_local_module("media_fetcher.py", "media_fetcher")
MOD_AUDIO = _load_local_module("audio_mixer.py", "audio_mixer")


def _find_callable(mod: Any, names: List[str]) -> Optional[Callable[..., Any]]:
    if not mod:
        return None
    for name in names:
        fn = getattr(mod, name, None)
        if callable(fn):
            return fn
    return None


def _run_cmd(cmd: List[str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _probe_duration(path: str, fallback: float = 5.0) -> float:
    fn = _find_callable(MOD_VOICE, ["get_audio_duration_sec", "get_audio_duration", "probe_duration"])
    if fn and path and os.path.exists(path):
        try:
            val = fn(path)
            if isinstance(val, (int, float)) and val > 0.1:
                return float(val)
        except Exception:
            pass

    if path and os.path.exists(path):
        try:
            res = _run_cmd(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    path,
                ],
                timeout=15,
            )
            if res.returncode == 0 and res.stdout.strip():
                return max(0.2, float(res.stdout.strip()))
        except Exception:
            pass
    return float(fallback)


def _clean_voice_text(raw: str) -> str:
    fn = _find_callable(MOD_VOICE, ["clean_spoken_text"])
    if fn:
        try:
            res = fn(raw)
            if isinstance(res, str) and res.strip():
                return res.strip()
        except Exception:
            pass
    s = re.sub(r"\s+", " ", str(raw or "")).strip()
    return s or "Продолжаем обзор"


def _wrap_caption(raw: str) -> str:
    fn = _find_callable(MOD_VOICE, ["wrap_subtitle_lines"])
    if fn:
        try:
            res = fn(raw, max_chars_per_line=24, max_lines=2)
            if isinstance(res, str):
                return res
        except Exception:
            pass
    s = re.sub(r"\s+", " ", str(raw or "")).strip()
    return s[:48]


def _escape_drawtext(text: str) -> str:
    fn = _find_callable(MOD_VOICE, ["escape_drawtext"])
    if fn:
        try:
            res = fn(text)
            if isinstance(res, str):
                return res
        except Exception:
            pass
    s = str(text or "").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "’").replace("%", "\\%")
    s = s.replace("[", "\\[").replace("]", "\\]")
    return s


def _find_font_path() -> str:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return ""


def _synthesize_scene_voice(
    text: str,
    out_wav: Path,
    min_dur: float,
    is_first_scene: bool,
) -> Tuple[str, float, str]:
    spoken = _clean_voice_text(text)
    fn_make = _find_callable(MOD_VOICE, ["make_scene_audio"])
    if fn_make:
        try:
            res = fn_make(spoken, str(out_wav), duration_sec=min_dur, is_first_scene=is_first_scene)
            if isinstance(res, tuple) and len(res) >= 2:
                p = str(res[0] or out_wav)
                d = float(res[1] or min_dur)
                eng = str(res[2]) if len(res) > 2 else "make_scene_audio"
                if os.path.exists(p) and os.path.getsize(p) > 100:
                    return p, max(1.0, d), eng
        except Exception as exc:
            logger.warning("make_scene_audio failed: %s", exc)

    fn_synth = _find_callable(MOD_VOICE, ["synthesize_voiceover"])
    if fn_synth:
        try:
            res = fn_synth(spoken, str(out_wav), min_duration_sec=min_dur)
            if isinstance(res, tuple) and len(res) >= 2:
                p = str(res[0] or out_wav)
                d = float(res[1] or min_dur)
                eng = str(res[2]) if len(res) > 2 else "synthesize_voiceover"
                if os.path.exists(p) and os.path.getsize(p) > 100:
                    return p, max(1.0, d), eng
        except Exception as exc:
            logger.warning("synthesize_voiceover failed: %s", exc)

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    dur = max(1.0, float(min_dur))
    _run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            f"{dur:.2f}",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        timeout=25,
    )
    return str(out_wav), dur, "silent_fallback"


def _fetch_media_for_scene(
    scene: Dict[str, Any],
    idx: int,
    work_dir: Path,
    payload: Dict[str, Any],
    ai_video_used: int,
) -> str:
    fn_fetch = _find_callable(MOD_MEDIA, ["fetch_scene_media"])
    if fn_fetch:
        try:
            res = fn_fetch(scene, idx, work_dir, payload=payload, ai_video_used=ai_video_used)
            if res and os.path.exists(str(res)) and os.path.getsize(str(res)) > 500:
                return str(res)
        except TypeError:
            try:
                res = fn_fetch(scene, idx, str(work_dir))
                if res and os.path.exists(str(res)) and os.path.getsize(str(res)) > 500:
                    return str(res)
            except Exception as exc:
                logger.warning("fetch_scene_media fallback failed for scene %d: %s", idx + 1, exc)
        except Exception as exc:
            logger.warning("fetch_scene_media failed for scene %d: %s", idx + 1, exc)

    fb = work_dir / "fallback_frame.jpg"
    if not fb.exists():
        _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=#1b2833:s={WIDTH}x{HEIGHT}:d=1",
                "-frames:v",
                "1",
                str(fb),
            ],
            timeout=20,
        )
    return str(fb)


def _build_scene_vf(caption_wrapped: str, is_video: bool, duration_sec: float, scene_idx: int) -> str:
    frames_needed = max(30, int(round(duration_sec * FPS)))
    if is_video:
        base_filters = [
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase",
            f"crop={WIDTH}:{HEIGHT}",
            f"fps={FPS}",
            "setsar=1",
            "format=yuv420p",
        ]
    else:
        if scene_idx % 2 == 0:
            motion = (
                f"zoompan=z='min(zoom+0.0012,1.25)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"d={frames_needed}:s={WIDTH}x{HEIGHT}:fps={FPS}"
            )
        else:
            motion = (
                f"zoompan=z='1.15':x='(iw-iw/zoom)*(0.5+0.35*on/{max(1, frames_needed)})':y='ih/2-(ih/zoom/2)':"
                f"d={frames_needed}:s={WIDTH}x{HEIGHT}:fps={FPS}"
            )
        base_filters = [
            f"scale={WIDTH * 2}:{HEIGHT * 2}:force_original_aspect_ratio=increase",
            motion,
            "setsar=1",
            "format=yuv420p",
        ]

    clean_sub = _escape_drawtext(caption_wrapped)
    if clean_sub:
        font_path = _find_font_path()
        font_opt = f":fontfile='{_escape_drawtext(font_path)}'" if font_path else ""
        box_y = HEIGHT - 420
        box_h = 175
        text_y = HEIGHT - 372
        base_filters.append(f"drawbox=x=70:y={box_y}:w={WIDTH - 140}:h={box_h}:color=black@0.62:t=fill")
        base_filters.append(
            f"drawtext=text='{clean_sub}'{font_opt}:fontsize=44:fontcolor=white:"
            f"x=(w-text_w)/2:y={text_y}:line_spacing=12:shadowcolor=black@0.85:shadowx=2:shadowy=2"
        )

    return ",".join(base_filters)


def _render_scene_clip(
    media_path: str,
    audio_path: str,
    duration_sec: float,
    caption_wrapped: str,
    out_mp4: Path,
    scene_idx: int,
) -> bool:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    dur = max(1.5, float(duration_sec))
    is_video = str(media_path).lower().endswith(VIDEO_EXTS)
    vf = _build_scene_vf(caption_wrapped, is_video=is_video, duration_sec=dur, scene_idx=scene_idx)

    if is_video:
        in_args = ["-stream_loop", "-1", "-i", media_path]
    else:
        in_args = ["-loop", "1", "-i", media_path]

    cmd = [
        "ffmpeg",
        "-y",
        *in_args,
        "-i",
        audio_path,
        "-vf",
        vf,
        "-t",
        f"{dur:.2f}",
        "-r",
        str(FPS),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "22",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    res = _run_cmd(cmd, timeout=180)
    return res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 1000


def _concat_clips_with_transitions(clip_paths: List[Path], out_concat: Path) -> bool:
    """Склеивает сцены с коротким кроссфейдом (xfade/acrossfade) и безопасным откатом на обычный concat."""
    if not clip_paths:
        return False
    if len(clip_paths) == 1:
        shutil.copy2(clip_paths[0], out_concat)
        return out_concat.exists() and out_concat.stat().st_size > 1000

    trans_dur = 0.35
    durations = [_probe_duration(str(p), fallback=5.0) for p in clip_paths]
    min_dur = min(durations) if durations else 5.0

    if min_dur > 2.2:
        try:
            inputs: List[str] = []
            for p in clip_paths:
                inputs.extend(["-i", str(p)])

            v_chain: List[str] = []
            a_chain: List[str] = []
            cur_v = "[0:v]"
            cur_a = "[0:a]"
            running_offset = max(0.5, durations[0] - trans_dur)

            for i in range(1, len(clip_paths)):
                nxt_v = f"[{i}:v]"
                nxt_a = f"[{i}:a]"
                out_v = f"[vout{i}]" if i < len(clip_paths) - 1 else "[vfinal]"
                out_a = f"[aout{i}]" if i < len(clip_paths) - 1 else "[afinal]"
                v_chain.append(
                    f"{cur_v}{nxt_v}xfade=transition=fade:duration={trans_dur:.2f}:offset={running_offset:.2f}{out_v}"
                )
                a_chain.append(f"{cur_a}{nxt_a}acrossfade=d={trans_dur:.2f}{out_a}")
                cur_v = out_v
                cur_a = out_a
                if i < len(clip_paths) - 1:
                    running_offset += max(0.5, durations[i] - trans_dur)

            fc = ";".join(v_chain + a_chain)
            cmd_xfade = [
                "ffmpeg",
                "-y",
                *inputs,
                "-filter_complex",
                fc,
                "-map",
                "[vfinal]",
                "-map",
                "[afinal]",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(FPS),
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                str(out_concat),
            ]
            res_xf = _run_cmd(cmd_xfade, timeout=240)
            if res_xf.returncode == 0 and out_concat.exists() and out_concat.stat().st_size > 1000:
                return True
            logger.warning("xfade transition fallback to standard concat: %s", (res_xf.stderr or "")[-250:])
        except Exception as exc:
            logger.warning("xfade error, fallback to concat: %s", exc)

    list_file = out_concat.parent / "concat_list.txt"
    lines = [f"file '{p.resolve()}'" for p in clip_paths]
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    cmd_concat = [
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
        "22",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(FPS),
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(out_concat),
    ]
    res_c = _run_cmd(cmd_concat, timeout=240)
    return res_c.returncode == 0 and out_concat.exists() and out_concat.stat().st_size > 1000


def _mix_final_audio_track(
    video_path: Path,
    mixed_audio_out: Path,
    payload: Dict[str, Any],
    scenes: List[Dict[str, Any]],
) -> Optional[Path]:
    """Извлекает голосовую дорожку из собранного видео и сводит её с музыкой/SFX через audio_mixer."""
    raw_voice = mixed_audio_out.parent / "raw_voice_track.m4a"
    ext = _run_cmd(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            str(raw_voice),
        ],
        timeout=90,
    )
    if ext.returncode != 0 or not raw_voice.exists() or raw_voice.stat().st_size < 200:
        return None

    fn_mix = _find_callable(MOD_AUDIO, ["mix_voice_and_music"])
    if not fn_mix:
        return raw_voice

    sfx_prompts: List[str] = []
    amb = str(payload.get("ambience_prompt") or "").strip()
    if amb:
        sfx_prompts.append(amb)
    for sc in scenes:
        vp = str(sc.get("visual_prompt") or "").strip()
        if vp:
            sfx_prompts.append(vp[:120])

    mode = str(payload.get("mode") or "promo_link")
    music_mood = str(payload.get("music_mood") or "")

    try:
        mixed = fn_mix(
            str(raw_voice),
            str(mixed_audio_out),
            music_volume=0.16,
            sfx_prompts=sfx_prompts,
            mode=mode,
            music_mood=music_mood,
        )
        if mixed and os.path.exists(str(mixed)) and os.path.getsize(str(mixed)) > 500:
            return Path(mixed)
    except TypeError:
        try:
            mixed = fn_mix(str(raw_voice), str(mixed_audio_out))
            if mixed and os.path.exists(str(mixed)) and os.path.getsize(str(mixed)) > 500:
                return Path(mixed)
        except Exception as exc:
            logger.warning("mix_voice_and_music fallback failed: %s", exc)
    except Exception as exc:
        logger.warning("mix_voice_and_music failed: %s", exc)

    return raw_voice


def _extract_scenes_from_payload(payload: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    root = payload
    while isinstance(root.get("client_payload"), (dict, str)):
        cp = root["client_payload"]
        if isinstance(cp, str):
            try:
                cp = json.loads(cp)
            except Exception:
                break
        if isinstance(cp, dict):
            root = cp
        else:
            break

    scenario_raw = root.get("scenario")
    if isinstance(scenario_raw, str) and scenario_raw.strip():
        try:
            parsed_sc = json.loads(scenario_raw)
            if isinstance(parsed_sc, dict):
                scenario_raw = parsed_sc
        except Exception:
            pass
    scenario: Dict[str, Any] = scenario_raw if isinstance(scenario_raw, dict) else {}

    raw_scenes: Any = root.get("scenes")
    if isinstance(raw_scenes, str) and raw_scenes.strip():
        try:
            raw_scenes = json.loads(raw_scenes)
        except Exception:
            raw_scenes = []

    if not isinstance(raw_scenes, list) or not raw_scenes:
        sc_scenes: Any = scenario.get("scenes")
        if isinstance(sc_scenes, str) and sc_scenes.strip():
            try:
                sc_scenes = json.loads(sc_scenes)
            except Exception:
                sc_scenes = []
        if isinstance(sc_scenes, list) and sc_scenes:
            raw_scenes = sc_scenes

    scenes: List[Dict[str, Any]] = []
    if isinstance(raw_scenes, list):
        for i, item in enumerate(raw_scenes):
            if isinstance(item, dict):
                scenes.append(item)
            elif isinstance(item, str) and item.strip():
                scenes.append(
                    {
                        "scene_number": i + 1,
                        "voiceover": item.strip(),
                        "caption": item.strip(),
                        "duration_sec": 6.0,
                    }
                )

    if not scenes:
        fallback_txt = " ".join(
            str(x).strip()
            for x in (
                scenario.get("hook"),
                scenario.get("body"),
                scenario.get("cta"),
                root.get("hook_text"),
                root.get("source_input"),
                root.get("title"),
                root.get("voiceover"),
            )
            if x and str(x).strip()
        ).strip()
        if fallback_txt:
            parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", fallback_txt) if p.strip()] or [fallback_txt]
            for i, p in enumerate(parts[:6]):
                scenes.append(
                    {
                        "scene_number": i + 1,
                        "voiceover": p,
                        "caption": p,
                        "duration_sec": 6.0,
                    }
                )

    if not root.get("mode") and scenario.get("mode"):
        root["mode"] = scenario["mode"]
    if not root.get("ambience_prompt") and scenario.get("ambience_prompt"):
        root["ambience_prompt"] = scenario["ambience_prompt"]
    if not root.get("music_mood") and scenario.get("music_mood"):
        root["music_mood"] = scenario["music_mood"]

    return root, scenario, scenes


def render_pipeline(payload_path: Path, out_path: Path) -> Path:
    raw_text = payload_path.read_text(encoding="utf-8", errors="ignore").strip()
    if not raw_text:
        raise ValueError("Payload file is empty")

    loaded: Any = json.loads(raw_text)
    while isinstance(loaded, str) and loaded.strip():
        try:
            loaded = json.loads(loaded)
        except Exception:
            break

    if isinstance(loaded, list):
        first_dict = next((x for x in loaded if isinstance(x, dict)), None)
        if first_dict is not None:
            loaded = first_dict
        else:
            loaded = {"scenes": loaded}

    if not isinstance(loaded, dict):
        raise ValueError(f"Payload JSON must be an object, got {type(loaded).__name__}")

    payload, _scenario, scenes = _extract_scenes_from_payload(loaded)
    if not scenes:
        raise ValueError("Payload has no scenes to render")

    mode = str(payload.get("mode") or "promo_link")
    work_dir = out_path.parent
    scenes_dir = work_dir / "scenes_build"
    scenes_dir.mkdir(parents=True, exist_ok=True)

    logger.info(
        "[render_video] Mode=%s, scenes=%d, media_urls=%d",
        mode,
        len(scenes),
        len(payload.get("media_urls") or []),
    )

    rendered_clips: List[Path] = []
    ai_video_count = 0

    for idx, raw_scene in enumerate(scenes):
        sc = raw_scene if isinstance(raw_scene, dict) else {}
        sc_num = idx + 1
        target_dur = float(sc.get("duration_sec") or sc.get("duration") or 6.0)
        target_dur = max(3.0, min(target_dur, 15.0))

        voice_text = str(
            sc.get("voiceover")
            or sc.get("narration")
            or sc.get("text")
            or sc.get("caption")
            or payload.get("title")
            or "Склад Мужика"
        )
        caption_src = str(sc.get("caption") or sc.get("subtitle") or voice_text or "")
        caption_wrapped = _wrap_caption(caption_src)

        voice_wav = scenes_dir / f"voice_{sc_num:02d}.wav"
        voice_file, actual_dur, engine = _synthesize_scene_voice(
            voice_text,
            voice_wav,
            min_dur=target_dur,
            is_first_scene=(idx == 0),
        )
        scene_dur = max(target_dur, actual_dur)

        media_file = _fetch_media_for_scene(
            sc,
            idx,
            work_dir,
            payload=payload,
            ai_video_used=ai_video_count,
        )
        asset_kind = "video" if str(media_file).lower().endswith(VIDEO_EXTS) else "image"
        if asset_kind == "video":
            ai_video_count += 1

        clip_mp4 = scenes_dir / f"clip_{sc_num:02d}.mp4"
        ok = _render_scene_clip(
            media_path=media_file,
            audio_path=voice_file,
            duration_sec=scene_dur,
            caption_wrapped=caption_wrapped,
            out_mp4=clip_mp4,
            scene_idx=idx,
        )
        logger.info(
            "[render_video] Scene %d: dur=%.2fs, voice=%s, asset=%s (%s)",
            sc_num,
            scene_dur,
            engine,
            asset_kind,
            "ok" if ok else "failed",
        )
        if ok:
            rendered_clips.append(clip_mp4)

    if not rendered_clips:
        raise RuntimeError("No scene clips were rendered successfully")

    concat_mp4 = work_dir / "concat_video.mp4"
    if not _concat_clips_with_transitions(rendered_clips, concat_mp4):
        raise RuntimeError("Failed to concatenate rendered scenes")

    mixed_audio = _mix_final_audio_track(
        video_path=concat_mp4,
        mixed_audio_out=work_dir / "final_mixed_audio.m4a",
        payload=payload,
        scenes=scenes,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if mixed_audio and mixed_audio.exists() and mixed_audio.stat().st_size > 500:
        mux_res = _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(concat_mp4),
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
                "-ar",
                "44100",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                "-shortest",
                str(out_path),
            ],
            timeout=180,
        )
        if mux_res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 1000:
            return out_path

    shutil.copy2(concat_mp4, out_path)
    return out_path


def main() -> int:
    payload_arg = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("work/payload.json")
    out_arg = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("work/output.mp4")

    if not payload_arg.exists():
        logger.error("Payload file not found: %s", payload_arg)
        return 1

    try:
        final_file = render_pipeline(payload_arg, out_arg)
        if final_file.exists() and final_file.stat().st_size > 1000:
            alt_out = Path("output/final_9x16.mp4")
            if final_file.resolve() != alt_out.resolve():
                alt_out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(final_file, alt_out)
            logger.info("Final video rendered successfully: %s (%d bytes)", final_file, final_file.stat().st_size)
            return 0
    except Exception as exc:
        logger.exception("Render failed: %s", exc)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
