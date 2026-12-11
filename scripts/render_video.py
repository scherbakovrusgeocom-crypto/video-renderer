import argparse
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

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


def _load_local_module(filename: str, module_name: str):
    file_path = SCRIPTS_DIR / filename
    if not file_path.exists():
        logger.warning("Module file not found: %s", file_path)
        return None
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if not spec or not spec.loader:
        return None
    mod = importlib.util.module_from_spec(spec)
    # КЛЮЧЕВОЕ ИСПРАВЛЕНИЕ: регистрируем модуль в sys.modules
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
        return mod
    except Exception as exc:
        logger.warning("Failed to load %s: %s", filename, exc)
        # Удаляем модуль из sys.modules при ошибке, чтобы не было "полу-инициализированных" состояний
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


def get_audio_duration_sec(audio_path: str, fallback: float = 0.0) -> float:
    fn = _find_callable(MOD_VOICE, ["get_audio_duration_sec", "get_audio_duration", "probe_duration"])
    if fn and audio_path:
        try:
            val = fn(audio_path)
            if isinstance(val, (int, float)) and val > 0:
                return float(val)
        except Exception:
            pass

    if not audio_path or not os.path.exists(audio_path):
        return float(fallback)
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                audio_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            val = float(res.stdout.strip())
            if val > 0:
                return val
    except Exception as exc:
        logger.warning("ffprobe duration check failed for %s: %s", audio_path, exc)
    return float(fallback)


def make_silent_audio(out_path: str, duration_sec: float = 4.0) -> str:
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.5, float(duration_sec))
    subprocess.run(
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
            "aac",
            "-b:a",
            "128k",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=25,
    )
    return out_path


def synthesize_voiceover(text: str, out_path: str, min_duration_sec: float = 3.5) -> Tuple[str, float, str]:
    fn = _find_callable(MOD_VOICE, ["synthesize_voiceover", "generate_voiceover", "text_to_speech"])
    if fn:
        try:
            result = fn(text, out_path, min_duration_sec=min_duration_sec)
            if isinstance(result, tuple) and len(result) >= 2:
                p = str(result[0] or out_path)
                dur = get_audio_duration_sec(p, float(result[1] or min_duration_sec))
                eng = str(result[2]) if len(result) > 2 else "voice_module"
                if os.path.exists(p) and os.path.getsize(p) > 100:
                    return p, dur, eng
        except Exception as exc:
            logger.warning("Voice module call failed, using silent fallback: %s", exc)

    make_silent_audio(out_path, duration_sec=max(float(min_duration_sec), 4.0))
    return out_path, get_audio_duration_sec(out_path, max(float(min_duration_sec), 4.0)), "silent_fallback"


def wrap_subtitle_lines(text: str, max_chars: int = 24, max_lines: int = 2) -> str:
    fn = _find_callable(MOD_VOICE, ["wrap_subtitle_lines", "format_subtitles", "wrap_lines"])
    if fn:
        try:
            res = fn(text, max_chars_per_line=max_chars, max_lines=max_lines)
            if isinstance(res, str):
                return res
        except Exception:
            pass

    words = str(text or "").upper().split()
    lines: List[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip() if cur else w
        if len(cand) <= max_chars:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return "\n".join(lines[:max_lines])


def fetch_scene_media(scene: Dict[str, Any], idx: int, work_dir: Path) -> str:
    fn = _find_callable(MOD_MEDIA, ["fetch_scene_media", "get_scene_media", "resolve_scene_media"])
    if fn:
        try:
            media = fn(scene, idx, str(work_dir))
            if media and os.path.exists(str(media)) and os.path.getsize(str(media)) > 500:
                return str(media)
        except Exception as exc:
            logger.warning("Media fetcher failed for scene %d: %s", idx + 1, exc)

    fallback_img = work_dir / f"bg_{idx + 1:02d}.png"
    colors = ["0x1b263b", "0x2b2d42", "0x1d3557", "0x264653", "0x3d405b", "0x22223b"]
    color = colors[idx % len(colors)]
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={WIDTH}x{HEIGHT}:d=5",
            "-frames:v",
            "1",
            str(fallback_img),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    return str(fallback_img)


def _escape_drawtext(text: str) -> str:
    if not text:
        return ""
    s = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace("\\", "\\\\")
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


def _build_vf(subtitle_text: str, is_video: bool, include_subs: bool = True) -> str:
    parts = [
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase",
        f"crop={WIDTH}:{HEIGHT}",
        f"fps={FPS}",
        "setsar=1",
        "format=yuv420p",
    ]
    if not is_video:
        parts.insert(0, "setpts=PTS-STARTPTS")

    if include_subs and subtitle_text:
        font_path = _find_font_path()
        escaped_sub = _escape_drawtext(subtitle_text)
        font_opt = f":fontfile='{_escape_drawtext(font_path)}'" if font_path else ""
        parts.append(f"drawbox=x=70:y={HEIGHT - 410}:w={WIDTH - 140}:h=170:color=black@0.65:t=fill")
        parts.append(
            f"drawtext=text='{escaped_sub}'{font_opt}:fontsize=44:fontcolor=white:"
            f"x=(w-text_w)/2:y={HEIGHT - 365}:line_spacing=12:shadowcolor=black@0.8:shadowx=2:shadowy=2"
        )
    return ",".join(parts)


def _render_single_scene(
    scene_idx: int,
    media_path: str,
    voice_path: str,
    subtitle_text: str,
    target_dur: float,
    work_dir: Path,
) -> Path:
    out_clip = work_dir / f"clip_{scene_idx + 1:02d}.mp4"
    dur = max(2.5, min(float(target_dur), 20.0))
    is_video = str(media_path).lower().endswith((".mp4", ".mov", ".webm"))
    input_args = ["-stream_loop", "-1", "-i", media_path] if is_video else ["-loop", "1", "-i", media_path]

    for include_subs in (True, False):
        vf = _build_vf(subtitle_text, is_video=is_video, include_subs=include_subs)
        cmd = (
            ["ffmpeg", "-y"]
            + input_args
            + [
                "-i",
                voice_path,
                "-vf",
                vf,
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
                str(out_clip),
            ]
        )
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode == 0 and out_clip.exists() and out_clip.stat().st_size > 1000:
            return out_clip
        logger.warning("Scene %d (subs=%s) retry: %s", scene_idx + 1, include_subs, (res.stderr or "")[-300:])

    raise RuntimeError(f"Failed to render scene {scene_idx + 1}")


def _concat_clips(clips: List[Path], out_video: Path) -> Path:
    list_file = out_video.parent / "concat_list.txt"
    with list_file.open("w", encoding="utf-8") as f:
        for c in clips:
            f.write(f"file '{c.resolve()}'\n")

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
        ],
        capture_output=True,
        text=True,
        timeout=240,
    )
    if res.returncode != 0 or not out_video.exists() or out_video.stat().st_size < 1000:
        raise RuntimeError(f"Failed to concat clips: {(res.stderr or '')[-500:]}")
    return out_video


def _mix_final_audio(concat_video: Path, voice_tracks: List[Path], final_out: Path, work_dir: Path) -> Path:
    if not voice_tracks:
        shutil.copy2(concat_video, final_out)
        return final_out

    voice_list = work_dir / "voice_list.txt"
    combined_voice = work_dir / "combined_voice.wav"
    with voice_list.open("w", encoding="utf-8") as f:
        for vp in voice_tracks:
            f.write(f"file '{vp.resolve()}'\n")

    res_v = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(voice_list),
            "-ar",
            "44100",
            "-ac",
            "2",
            str(combined_voice),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res_v.returncode != 0 or not combined_voice.exists():
        shutil.copy2(concat_video, final_out)
        return final_out

    audio_input = combined_voice
    mix_fn = _find_callable(MOD_AUDIO, ["mix_voice_and_music", "mix_audio"])
    if mix_fn:
        mixed_target = work_dir / "mixed_audio.m4a"
        try:
            mixed = mix_fn(str(combined_voice), str(mixed_target))
            if mixed and os.path.exists(str(mixed)) and os.path.getsize(str(mixed)) > 500:
                audio_input = Path(str(mixed))
        except Exception as exc:
            logger.warning("Audio mixer skipped, using voice track: %s", exc)

    res_mux = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(concat_video),
            "-i",
            str(audio_input),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-shortest",
            str(final_out),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if res_mux.returncode != 0 or not final_out.exists():
        shutil.copy2(concat_video, final_out)
    return final_out


def _adjust_durations(raw_durations: List[float]) -> List[float]:
    if not raw_durations:
        return [6.0] * 6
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
    if not payload_path or not os.path.exists(payload_path):
        return {}
    with open(payload_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and isinstance(data.get("payload"), dict):
        return data["payload"]
    return data if isinstance(data, dict) else {}


def run_render(payload_path: str, output_path: str) -> str:
    payload = _load_payload(payload_path)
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

    work_dir = Path("work/render_scenes")
    work_dir.mkdir(parents=True, exist_ok=True)

    prepared: List[Dict[str, str]] = []
    raw_durations: List[float] = []

    for idx, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            scene = {"voiceover": str(scene), "caption": str(scene), "visual_prompt": str(scene)}

        voice_txt = str(
            scene.get("voiceover")
            or scene.get("narration")
            or scene.get("text")
            or scene.get("caption")
            or "Продолжаем обзор"
        )
        cap_txt = str(scene.get("caption") or scene.get("title") or voice_txt)
        sub_txt = wrap_subtitle_lines(cap_txt)

        voice_file = work_dir / f"voice_{idx + 1:02d}.m4a"
        actual_voice, v_dur, engine = synthesize_voiceover(voice_txt, str(voice_file), min_duration_sec=3.5)
        logger.info("Scene %d voice via %s (%.2fs)", idx + 1, engine, v_dur)

        media_file = fetch_scene_media(scene, idx, work_dir)
        prepared.append(
            {
                "media_path": media_file,
                "voice_path": actual_voice,
                "subtitle_text": sub_txt,
            }
        )
        raw_durations.append(max(3.0, v_dur + 0.4))

    target_durations = _adjust_durations(raw_durations)
    clips: List[Path] = []
    voice_tracks: List[Path] = []

    for idx, item in enumerate(prepared):
        clip = _render_single_scene(
            scene_idx=idx,
            media_path=item["media_path"],
            voice_path=item["voice_path"],
            subtitle_text=item["subtitle_text"],
            target_dur=target_durations[idx],
            work_dir=work_dir,
        )
        clips.append(clip)
        voice_tracks.append(Path(item["voice_path"]))

    concat_video = work_dir / "concat_raw.mp4"
    _concat_clips(clips, concat_video)

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    _mix_final_audio(concat_video, voice_tracks, out_file, work_dir)

    mirror_file = Path("output/final_9x16.mp4")
    mirror_file.parent.mkdir(parents=True, exist_ok=True)
    if out_file.resolve() != mirror_file.resolve():
        shutil.copy2(out_file, mirror_file)

    final_dur = get_audio_duration_sec(str(out_file), 0.0)
    logger.info("Render finished: %s (%.2fs)", out_file, final_dur)
    return str(out_file)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Render vertical 9:16 video")
    parser.add_argument("payload_path", nargs="?", default="work/payload.json")
    parser.add_argument("output_path", nargs="?", default="work/output.mp4")
    parser.add_argument("--payload", dest="payload_opt", default=None)
    parser.add_argument("--output", dest="output_opt", default=None)
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    payload_path = args.payload_opt or args.payload_path
    output_path = args.output_opt or args.output_path
    run_render(payload_path, output_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
