import argparse
import importlib.util
import json
import logging
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path: sys.path.insert(0, str(SCRIPTS_DIR))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("render_video")

WIDTH, HEIGHT, FPS = 1080, 1920, 30
MIN_TOTAL_SEC, MAX_TOTAL_SEC = 35.0, 60.0

def _load_local_module(filename: str, module_name: str):
    file_path = SCRIPTS_DIR / filename
    if not file_path.exists(): return None
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if not spec or not spec.loader: return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
        return mod
    except Exception as exc:
        logger.warning("Failed to load %s: %s", filename, exc)
        sys.modules.pop(module_name, None)
        return None

MOD_VOICE = _load_local_module("voice_and_subs.py", "voice_and_subs")
MOD_MEDIA = _load_local_module("media_fetcher.py", "media_fetcher")
MOD_AUDIO = _load_local_module("audio_mixer.py", "audio_mixer")
MOD_AUDIO_FETCH = _load_local_module("audio_fetcher.py", "audio_fetcher")

def _find_callable(mod: Any, names: List[str]) -> Optional[Callable[..., Any]]:
    if not mod: return None
    for name in names:
        fn = getattr(mod, name, None)
        if callable(fn): return fn
    return None

def get_audio_duration_sec(audio_path: str, fallback: float = 0.0) -> float:
    fn = _find_callable(MOD_VOICE, ["get_audio_duration_sec", "get_audio_duration"])
    if fn and audio_path:
        try:
            val = fn(audio_path)
            if isinstance(val, (int, float)) and val > 0: return float(val)
        except Exception: pass
    return float(fallback)

def synthesize_voiceover(text: str, out_path: str, min_duration_sec: float = 3.5) -> Tuple[str, float, str]:
    fn = _find_callable(MOD_VOICE, ["synthesize_voiceover"])
    if fn:
        try:
            result = fn(text, out_path, min_duration_sec=min_duration_sec)
            if isinstance(result, tuple) and len(result) >= 2:
                p = str(result[0] or out_path)
                dur = get_audio_duration_sec(p, float(result[1] or min_duration_sec))
                eng = str(result[2]) if len(result) > 2 else "voice_module"
                if os.path.exists(p) and os.path.getsize(p) > 100: return p, dur, eng
        except Exception as exc: logger.warning("Voice module failed: %s", exc)
    return out_path, 4.0, "silent_fallback"

def wrap_subtitle_lines(text: str, max_chars: int = 24, max_lines: int = 2) -> str:
    fn = _find_callable(MOD_VOICE, ["wrap_subtitle_lines"])
    if fn:
        try:
            res = fn(text, max_chars_per_line=max_chars, max_lines=max_lines)
            if isinstance(res, str): return res
        except Exception: pass
    return text[:max_chars]

def fetch_scene_media(scene: Dict[str, Any], idx: int, work_dir: Path) -> str:
    fn = _find_callable(MOD_MEDIA, ["fetch_scene_media"])
    if fn:
        try:
            media = fn(scene, idx, str(work_dir))
            if media and os.path.exists(str(media)) and os.path.getsize(str(media)) > 500: return str(media)
        except Exception: pass
    return str(work_dir / "fallback.jpg")

def _escape_drawtext(text: str) -> str:
    if not text: return ""
    s = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "’").replace("%", "\\%").replace("[", "\\[").replace("]", "\\]")
    return s

def _find_font_path() -> str:
    for p in ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]:
        if os.path.exists(p): return p
    return ""

def _build_vf(subtitle_text: str, is_video: bool, include_subs: bool = True) -> str:
    if not is_video:
        zoom = "zoompan=z='min(zoom+0.0015,1.5)':d=125:s=1080x1920"
        parts = [zoom, f"fps={FPS}", "setsar=1", "format=yuv420p"]
    else:
        parts = [f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase", f"crop={WIDTH}:{HEIGHT}", f"fps={FPS}", "setsar=1", "format=yuv420p"]

    if include_subs and subtitle_text:
        font_path = _find_font_path()
        escaped_sub = _escape_drawtext(subtitle_text)
        font_opt = f":fontfile='{_escape_drawtext(font_path)}'" if font_path else ""
        parts.append(f"drawbox=x=70:y={HEIGHT - 410}:w={WIDTH - 140}:h=170:color=black@0.65:t=fill")
        parts.append(f"drawtext=text='{escaped_sub}'{font_opt}:fontsize=44:fontcolor=white:x=(w-text_w)/2:y={HEIGHT - 365}:line_spacing=12:shadowcolor=black@0.8:shadowx=2:shadowy=2")
    return ",".join(parts)

def _render_single_scene(scene_idx: int, media_path: str, voice_path: str, subtitle_text: str, target_dur: float, work_dir: Path) -> Path:
    out_clip = work_dir / f"clip_{scene_idx + 1:02d}.mp4"
    dur = max(2.5, min(float(target_dur), 20.0))
    is_video = str(media_path).lower().endswith((".mp4", ".mov", ".webm"))
    input_args = ["-stream_loop", "-1", "-i", media_path] if is_video else ["-loop", "1", "-i", media_path]

    for include_subs in (True, False):
        vf = _build_vf(subtitle_text, is_video=is_video, include_subs=include_subs)
        cmd = ["ffmpeg", "-y"] + input_args + ["-i", voice_path, "-vf", vf, "-t", f"{dur:.2f}", "-r", str(FPS), "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", "-shortest", str(out_clip)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode == 0 and out_clip.exists() and out_clip.stat().st_size > 1000: return out_clip
        logger.warning("Scene %d retry: %s", scene_idx + 1, (res.stderr or "")[-300:])
    raise RuntimeError(f"Failed to render scene {scene_idx + 1}")

def _concat_clips(clips: List[Path], out_video: Path) -> Path:
    list_file = out_video.parent / "concat_list.txt"
    with list_file.open("w", encoding="utf-8") as f:
        for c in clips: f.write(f"file '{c.resolve()}'\n")
    res = subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", str(out_video)], capture_output=True, text=True, timeout=240)
    if res.returncode != 0: raise RuntimeError(f"Concat failed: {(res.stderr or '')[-500:]}")
    return out_video

def _mix_final_audio(concat_video: Path, voice_tracks: List[Path], final_out: Path, work_dir: Path, payload: Dict[str, Any]) -> Path:
    if not voice_tracks:
        shutil.copy2(concat_video, final_out)
        return final_out

    voice_list = work_dir / "voice_list.txt"
    combined_voice = work_dir / "combined_voice.wav"
    with voice_list.open("w", encoding="utf-8") as f:
        for vp in voice_tracks: f.write(f"file '{vp.resolve()}'\n")

    res_v = subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(voice_list), "-ar", "44100", "-ac", "2", str(combined_voice)], capture_output=True, text=True, timeout=120)
    if res_v.returncode != 0:
        shutil.copy2(concat_video, final_out)
        return final_out

    audio_input = combined_voice
    mix_fn = _find_callable(MOD_AUDIO, ["mix_voice_and_music"])
    
    if mix_fn:
        mixed_target = work_dir / "mixed_audio.m4a"
        
        # 1. Генерируем музыку
        music_path = None
        fetch_music_fn = _find_callable(MOD_AUDIO_FETCH, ["generate_music"])
        if fetch_music_fn:
            mood = payload.get("music_mood") or "cinematic ambient background"
            music_path = fetch_music_fn(mood, str(work_dir / "generated_music.mp3"))
        
        # 2. Генерируем SFX для первой сцены (для примера)
        sfx_paths = []
        fetch_sfx_fn = _find_callable(MOD_AUDIO_FETCH, ["generate_sfx"])
        if fetch_sfx_fn:
            scenes = payload.get("scenes", [])
            if scenes and isinstance(scenes[0], dict):
                sfx_prompt = scenes[0].get("sound") or scenes[0].get("ambience_prompt")
                if sfx_prompt:
                    sfx_file = fetch_sfx_fn(sfx_prompt, str(work_dir / "sfx_1.mp3"))
                    if sfx_file: sfx_paths.append(sfx_file)

        try:
            mixed = mix_fn(str(combined_voice), str(mixed_target), music_path=music_path, sfx_paths=sfx_paths)
            if mixed and os.path.exists(str(mixed)) and os.path.getsize(str(mixed)) > 500: audio_input = Path(str(mixed))
        except Exception as exc: logger.warning("Audio mixer skipped: %s", exc)

    res_mux = subprocess.run(["ffmpeg", "-y", "-i", str(concat_video), "-i", str(audio_input), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest", str(final_out)], capture_output=True, text=True, timeout=180)
    if res_mux.returncode != 0: shutil.copy2(concat_video, final_out)
    return final_out

def _adjust_durations(raw_durations: List[float]) -> List[float]:
    if not raw_durations: return [6.0] * 6
    durations = [max(3.0, float(d)) for d in raw_durations]
    total = sum(durations)
    if total < MIN_TOTAL_SEC:
        scale = MIN_TOTAL_SEC / total
        durations = [min(16.0, d * scale) for d in durations]
    elif total > MAX_TOTAL_SEC:
        durations = [max(2.5, d * (MAX_TOTAL_SEC / total)) for d in durations]
    return durations

def _load_payload(payload_path: str) -> Dict[str, Any]:
    if not payload_path or not os.path.exists(payload_path): return {}
    with open(payload_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("payload", data) if isinstance(data, dict) else {}

def _extract_scene_field(scene: Dict[str, Any], field_options: List[str], default: str = "") -> str:
    for field in field_options:
        val = scene.get(field)
        if val and isinstance(val, str) and val.strip(): return val.strip()
    return default

def run_render(payload_path: str, output_path: str) -> str:
    payload = _load_payload(payload_path)
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    scenes = payload.get("scenes") or scenario.get("scenes") or []

    if not isinstance(scenes, list) or not scenes:
        topic = str(payload.get("idea") or payload.get("topic") or scenario.get("title") or "Обзор")
        scenes = [{"voiceover": topic, "caption": topic, "visual_prompt": topic}]

    work_dir = Path("work/render_scenes")
    work_dir.mkdir(parents=True, exist_ok=True)

    prepared, raw_durations = [], []
    for idx, scene in enumerate(scenes):
        if not isinstance(scene, dict): scene = {"voiceover": str(scene), "caption": str(scene), "visual_prompt": str(scene)}
        
        voice_txt = _extract_scene_field(scene, ["voiceover", "narration", "text", "caption"], "Продолжаем обзор")
        cap_txt = _extract_scene_field(scene, ["caption", "title", "text"], voice_txt)
        visual_prompt = _extract_scene_field(scene, ["visual_prompt", "visual", "visual_description"], cap_txt)
        
        sub_txt = wrap_subtitle_lines(cap_txt)

        voice_file = work_dir / f"voice_{idx + 1:02d}.m4a"
        actual_voice, v_dur, engine = synthesize_voiceover(voice_txt, str(voice_file), min_duration_sec=3.5)
        logger.info("Scene %d voice via %s (%.2fs)", idx + 1, engine, v_dur)

        scene_for_media = dict(scene)
        scene_for_media["visual_prompt"] = visual_prompt
        
        media_file = fetch_scene_media(scene_for_media, idx, work_dir)
        prepared.append({"media_path": media_file, "voice_path": actual_voice, "subtitle_text": sub_txt})
        raw_durations.append(max(3.0, v_dur + 0.4))

    target_durations = _adjust_durations(raw_durations)
    clips, voice_tracks = [], []

    for idx, item in enumerate(prepared):
        clip = _render_single_scene(idx, item["media_path"], item["voice_path"], item["subtitle_text"], target_durations[idx], work_dir)
        clips.append(clip)
        voice_tracks.append(Path(item["voice_path"]))

    concat_video = work_dir / "concat_raw.mp4"
    _concat_clips(clips, concat_video)

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    _mix_final_audio(concat_video, voice_tracks, out_file, work_dir, payload)

    mirror_file = Path("output/final_9x16.mp4")
    mirror_file.parent.mkdir(parents=True, exist_ok=True)
    if out_file.resolve() != mirror_file.resolve(): shutil.copy2(out_file, mirror_file)
    logger.info("Render finished: %s", out_file)
    return str(out_file)

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Render vertical 9:16 video")
    parser.add_argument("payload_path", nargs="?", default="work/payload.json")
    parser.add_argument("output_path", nargs="?", default="work/output.mp4")
    args = parser.parse_args(argv)
    run_render(args.payload_path, args.output_path)
    return 0

if __name__ == "__main__":
    sys.exit(main())
