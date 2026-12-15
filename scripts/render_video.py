import argparse
import importlib.util
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("render_video")

WIDTH, HEIGHT, FPS = 1080, 1920, 30
MIN_TOTAL_SEC, MAX_TOTAL_SEC = 35.0, 60.0

# Опциональные прямые raw-ссылки на открытые CC0/Unlicense треки и короткие SFX.
# Если списки пусты, берутся локальные файлы из assets/music/ и assets/sfx/ или чистый голос.
DEFAULT_MUSIC_URLS: Dict[str, List[str]] = {
    "calm": [],
    "tension": [],
    "upbeat": [],
    "tech": [],
}

DEFAULT_SFX_URLS: List[str] = []


def _load_local_module(filename: str, module_name: str):
    file_path = SCRIPTS_DIR / filename
    if not file_path.exists():
        logger.warning("Module not found: %s", file_path)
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
        logger.warning("Failed to load %s: %s", filename, exc)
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


def measure_duration_sec(media_path: str, fallback: float = 0.0) -> float:
    fn = _find_callable(MOD_VOICE, ["get_audio_duration_sec", "get_audio_duration", "probe_duration"])
    if fn and media_path:
        try:
            val = fn(media_path)
            if isinstance(val, (int, float)) and val > 0:
                return float(val)
        except Exception:
            pass

    if not media_path or not os.path.exists(media_path):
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
                media_path,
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
        logger.warning("ffprobe failed for %s: %s", media_path, exc)
    return float(fallback)


def _create_silent_audio(out_path: str, duration_sec: float = 4.0) -> str:
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            f"{max(0.5, float(duration_sec)):.2f}",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    return out_path


def synthesize_voiceover(text: str, out_path: str, min_duration_sec: float = 3.5) -> Tuple[str, float, str]:
    fn = _find_callable(MOD_VOICE, ["synthesize_voiceover"])
    if fn:
        try:
            result = fn(text, out_path, min_duration_sec=min_duration_sec)
            if isinstance(result, tuple) and len(result) >= 2:
                p = str(result[0] or out_path)
                dur = measure_duration_sec(p, float(result[1] or min_duration_sec))
                eng = str(result[2]) if len(result) > 2 else "voice_module"
                if os.path.exists(p) and os.path.getsize(p) > 100:
                    return p, dur, eng
        except Exception as exc:
            logger.warning("Voice module failed: %s", exc)

    dur = max(float(min_duration_sec), 4.0)
    _create_silent_audio(out_path, duration_sec=dur)
    return out_path, measure_duration_sec(out_path, dur), "silent_fallback"


def wrap_subtitle_lines(text: str, max_chars: int = 24, max_lines: int = 2) -> str:
    fn = _find_callable(MOD_VOICE, ["wrap_subtitle_lines"])
    if fn:
        try:
            res = fn(text, max_chars_per_line=max_chars, max_lines=max_lines)
            if isinstance(res, str):
                return res
        except Exception:
            pass

    cleaned = re.sub(r"\s+", " ", str(text or "")).strip().upper()
    words = cleaned.split(" ")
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


def _format_ass_time(seconds: float) -> str:
    sec = max(0.0, float(seconds))
    hours = int(sec // 3600)
    minutes = int((sec % 3600) // 60)
    whole_sec = int(sec % 60)
    centis = int(round((sec - int(sec)) * 100))
    if centis >= 100:
        centis = 0
        whole_sec += 1
    if whole_sec >= 60:
        whole_sec = 0
        minutes += 1
    if minutes >= 60:
        minutes = 0
        hours += 1
    return f"{hours}:{minutes:02d}:{whole_sec:02d}.{centis:02d}"


def _escape_ass_text(text: str) -> str:
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("{", "(").replace("}", ")")
    lines = [line.strip() for line in s.split("\n") if line.strip()]
    return "\\N".join(lines)


def build_ass_subtitles(items: List[Dict[str, Any]], durations: List[float], out_ass_path: Path) -> Path:
    fn = _find_callable(MOD_VOICE, ["write_ass_subtitles"])
    if fn:
        try:
            res = fn(items, durations, out_ass_path)
            if res and Path(res).exists():
                return Path(res)
        except Exception as exc:
            logger.warning("External write_ass_subtitles failed, using built-in: %s", exc)

    out_ass_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,DejaVu Sans,56,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,3,2,2,70,70,320,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events: List[str] = []
    cursor = 0.0
    for idx, item in enumerate(items):
        dur = float(durations[idx]) if idx < len(durations) else 4.0
        start_sec = cursor
        end_sec = max(start_sec + 0.5, cursor + dur - 0.05)
        cursor += dur

        raw_sub = item.get("subtitle_text") or item.get("caption") or ""
        wrapped = wrap_subtitle_lines(str(raw_sub), max_chars=24, max_lines=2)
        ass_text = _escape_ass_text(wrapped)
        if not ass_text:
            continue

        events.append(
            f"Dialogue: 0,{_format_ass_time(start_sec)},{_format_ass_time(end_sec)},Default,,0,0,0,,{ass_text}"
        )

    out_ass_path.write_text(header + "\n".join(events) + ("\n" if events else ""), encoding="utf-8")
    return out_ass_path


def fetch_scene_media_item(
    scene: Dict[str, Any],
    idx: int,
    work_dir: Path,
    payload: Dict[str, Any],
    ai_video_used: int,
) -> Tuple[str, bool]:
    fn_ctx = _find_callable(MOD_MEDIA, ["fetch_scene_media_with_context"])
    if fn_ctx:
        try:
            res = fn_ctx(scene, idx, str(work_dir), payload=payload, ai_video_used=ai_video_used)
            if isinstance(res, dict):
                m_path = str(res.get("path") or "")
                used_ai = bool(res.get("used_ai_video"))
                if m_path and os.path.exists(m_path) and os.path.getsize(m_path) > 500:
                    return m_path, used_ai
        except Exception as exc:
            logger.warning("fetch_scene_media_with_context failed on scene %d: %s", idx + 1, exc)

    fn_basic = _find_callable(MOD_MEDIA, ["fetch_scene_media"])
    if fn_basic:
        try:
            media = fn_basic(scene, idx, str(work_dir))
            if media and os.path.exists(str(media)) and os.path.getsize(str(media)) > 500:
                return str(media), False
        except Exception as exc:
            logger.warning("fetch_scene_media failed on scene %d: %s", idx + 1, exc)

    fallback_img = work_dir / f"fallback_{idx + 1:02d}.jpg"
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
        timeout=20,
    )
    return str(fallback_img), False


def _build_vf(is_video: bool, target_dur: float) -> str:
    if not is_video:
        total_frames = max(int(round(target_dur * FPS)), 60)
        zoom = f"zoompan=z='min(zoom+0.0012,1.35)':d={total_frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
        return ",".join([zoom, "setsar=1", "format=yuv420p"])
    return ",".join(
        [
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase",
            f"crop={WIDTH}:{HEIGHT}",
            f"fps={FPS}",
            "setsar=1",
            "format=yuv420p",
        ]
    )


def _render_single_scene(
    scene_idx: int,
    media_path: str,
    voice_path: str,
    target_dur: float,
    work_dir: Path,
) -> Path:
    out_clip = work_dir / f"clip_{scene_idx + 1:02d}.mp4"
    dur = max(2.5, min(float(target_dur), 20.0))
    is_video = str(media_path).lower().endswith((".mp4", ".mov", ".webm"))
    input_args = ["-stream_loop", "-1", "-i", media_path] if is_video else ["-loop", "1", "-i", media_path]

    vf = _build_vf(is_video=is_video, target_dur=dur)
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

    logger.warning("Scene %d zoompan retry with plain scale: %s", scene_idx + 1, (res.stderr or "")[-300:])
    simple_vf = (
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={WIDTH}:{HEIGHT},fps={FPS},setsar=1,format=yuv420p"
    )
    cmd_fallback = (
        ["ffmpeg", "-y"]
        + input_args
        + [
            "-i",
            voice_path,
            "-vf",
            simple_vf,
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
    res2 = subprocess.run(cmd_fallback, capture_output=True, text=True, timeout=180)
    if res2.returncode == 0 and out_clip.exists() and out_clip.stat().st_size > 1000:
        return out_clip

    raise RuntimeError(f"Failed to render scene {scene_idx + 1}: {(res2.stderr or '')[-400:]}")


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
    if res.returncode != 0:
        raise RuntimeError(f"Concat failed: {(res.stderr or '')[-500:]}")
    return out_video


def _pick_local_music(music_dir: Path, mood: str) -> Optional[Path]:
    if not music_dir.exists() or not music_dir.is_dir():
        return None
    tracks = [
        p
        for p in list(music_dir.glob("*.mp3")) + list(music_dir.glob("*.m4a")) + list(music_dir.glob("*.wav"))
        if p.stat().st_size > 500
    ]
    if not tracks:
        return None
    m_key = (mood or "").strip().lower()
    if m_key:
        matched = [t for t in tracks if m_key in t.stem.lower()]
        if matched:
            return random.choice(matched)
    return random.choice(tracks)


def _collect_local_sfx(scene_count: int, work_dir: Path) -> List[str]:
    dirs = [SCRIPTS_DIR.parent / "assets" / "sfx", work_dir / "assets" / "sfx"]
    pool: List[Path] = []
    for d in dirs:
        if d.exists() and d.is_dir():
            for ext in ("*.mp3", "*.wav", "*.ogg", "*.m4a"):
                pool.extend([p for p in d.glob(ext) if p.stat().st_size > 200])
    if not pool:
        return []
    count = min(len(pool), max(1, min(scene_count, 3)))
    return [str(p) for p in random.sample(pool, count)]


def _download_audio_cached(url: str, dest_base: Path) -> Optional[Path]:
    if not url or not url.startswith(("http://", "https://")):
        return None
    ext = Path(url.split("?")[0]).suffix.lower()
    if ext not in {".mp3", ".wav", ".ogg", ".m4a"}:
        ext = ".mp3"
    dest = dest_base.with_suffix(ext)
    if dest.exists() and dest.stat().st_size > 500:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        if data and len(data) > 500:
            dest.write_bytes(data)
            return dest
    except Exception as exc:
        logger.warning("Audio download failed (%s): %s", url, exc)
    return None


def _resolve_music_auto(music_dir: Path, mood: str, work_dir: Path) -> Optional[Path]:
    local_track = _pick_local_music(music_dir, mood)
    if local_track:
        return local_track

    mood_l = (mood or "").strip().lower()
    if "tension" in mood_l or "story" in mood_l or "mystery" in mood_l:
        key = "tension"
    elif "upbeat" in mood_l or "humor" in mood_l or "promo" in mood_l:
        key = "upbeat"
    elif "tech" in mood_l or "info" in mood_l or "drive" in mood_l:
        key = "tech"
    else:
        key = "calm"

    candidates = list(DEFAULT_MUSIC_URLS.get(key) or [])
    if not candidates:
        for group in DEFAULT_MUSIC_URLS.values():
            candidates.extend(group)
    if candidates:
        return _download_audio_cached(random.choice(candidates), work_dir / "assets" / "music" / f"auto_{key}")
    return None


def _resolve_sfx_auto(scene_count: int, work_dir: Path) -> List[str]:
    local_sfx = _collect_local_sfx(scene_count, work_dir)
    if local_sfx:
        return local_sfx
    if not DEFAULT_SFX_URLS:
        return []
    wanted = max(1, min(scene_count, len(DEFAULT_SFX_URLS), 2))
    picked = random.sample(DEFAULT_SFX_URLS, wanted)
    out: List[str] = []
    for i, u in enumerate(picked):
        dl = _download_audio_cached(u, work_dir / "assets" / "sfx" / f"auto_sfx_{i + 1}")
        if dl:
            out.append(str(dl))
    return out


def _mix_final_audio(
    concat_video: Path,
    voice_tracks: List[Path],
    final_out: Path,
    work_dir: Path,
    payload: Dict[str, Any],
) -> Path:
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
    if res_v.returncode != 0:
        shutil.copy2(concat_video, final_out)
        return final_out

    audio_input = combined_voice
    mix_fn = _find_callable(MOD_AUDIO, ["mix_voice_and_music"])
    if mix_fn:
        mixed_target = work_dir / "mixed_audio.m4a"
        music_dir = SCRIPTS_DIR.parent / "assets" / "music"
        mood = str(payload.get("music_mood") or payload.get("mode") or "")
        selected_music = _resolve_music_auto(music_dir, mood, work_dir)
        music_path = str(selected_music) if selected_music else None
        sfx_paths = _resolve_sfx_auto(len(voice_tracks), work_dir)
        try:
            mixed = mix_fn(
                str(combined_voice),
                str(mixed_target),
                music_path=music_path,
                music_volume=0.12,
                sfx_paths=sfx_paths,
                sfx_volume=0.32,
            )
            if mixed and os.path.exists(str(mixed)) and os.path.getsize(str(mixed)) > 500:
                audio_input = Path(str(mixed))
        except Exception as exc:
            logger.warning("Audio mixer skipped: %s", exc)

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
    if res_mux.returncode != 0:
        shutil.copy2(concat_video, final_out)
    return final_out


def _burn_ass_subtitles(video_in: Path, ass_path: Path, video_out: Path) -> Path:
    if not ass_path.exists() or ass_path.stat().st_size == 0:
        shutil.copy2(video_in, video_out)
        return video_out

    escaped_ass = str(ass_path.resolve()).replace("\\", "/").replace(":", "\\:")
    fonts_dir = "/usr/share/fonts/truetype/dejavu"
    vf_arg = (
        f"ass='{escaped_ass}':fontsdir='{fonts_dir}'"
        if os.path.isdir(fonts_dir)
        else f"ass='{escaped_ass}'"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_in),
        "-vf",
        vf_arg,
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "22",
        "-c:a",
        "copy",
        str(video_out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if res.returncode == 0 and video_out.exists() and video_out.stat().st_size > 1000:
        return video_out

    logger.warning("ASS burn-in fallback to video without subtitles: %s", (res.stderr or "")[-300:])
    shutil.copy2(video_in, video_out)
    return video_out


def _adjust_durations(raw_durations: List[float]) -> List[float]:
    if not raw_durations:
        return [6.0] * 6
    durations = [max(3.0, float(d)) for d in raw_durations]
    total = sum(durations)
    if total < MIN_TOTAL_SEC:
        scale = MIN_TOTAL_SEC / total
        durations = [min(16.0, d * scale) for d in durations]
    elif total > MAX_TOTAL_SEC:
        durations = [max(2.5, d * (MAX_TOTAL_SEC / total)) for d in durations]
    return durations


def _load_payload(payload_path: str) -> Dict[str, Any]:
    if not payload_path or not os.path.exists(payload_path):
        return {}
    with open(payload_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("payload", data) if isinstance(data, dict) else {}


def _extract_scene_field(scene: Dict[str, Any], field_options: List[str], default: str = "") -> str:
    for field in field_options:
        val = scene.get(field)
        if val and isinstance(val, str) and val.strip():
            return val.strip()
    return default


def _build_default_scenes(payload: Dict[str, Any], scenario: Dict[str, Any]) -> List[Dict[str, Any]]:
    topic = str(payload.get("idea") or payload.get("topic") or scenario.get("title") or "Разбор темы")
    mode = str(payload.get("mode") or "story").strip().lower()
    if mode == "promo":
        return [
            {
                "role": "hook",
                "voiceover": f"Показываю {topic}: как работает на практике и кому подойдёт.",
                "caption": "ГЛАВНЫЙ ПЛЮС",
                "visual_prompt": f"product showcase {topic}, clean studio lighting, vertical 9:16",
            },
            {
                "role": "detail",
                "voiceover": "Сценарий использования в жизни: быстро, удобно и без лишней возни.",
                "caption": "В ДЕЛЕ",
                "visual_prompt": f"person using {topic} in everyday life, natural light",
            },
            {
                "role": "finale",
                "voiceover": "Итог по ссылке: смотрите детали и решайте, нужен ли вам такой вариант.",
                "caption": "СТОИТ БРАТЬ?",
                "visual_prompt": f"minimal product composition {topic}, crisp focus",
            },
        ]
    if mode == "info":
        return [
            {
                "role": "hook",
                "voiceover": f"Факты и цифры по теме: {topic}. Разбираем без мифов.",
                "caption": "ФАКТЫ И ЦИФРЫ",
                "visual_prompt": f"editorial visual for {topic}, structured modern aesthetic",
            },
            {
                "role": "fact",
                "voiceover": "Сначала посмотрим на реальную историю вопроса и ключевые данные.",
                "caption": "КАК ЭТО УСТРОЕНО",
                "visual_prompt": f"historical and statistical context of {topic}, clean composition",
            },
            {
                "role": "finale",
                "voiceover": "Главный вывод из фактов: детали решают всё.",
                "caption": "ИТОГ",
                "visual_prompt": f"calm summary scene for {topic}, vertical framing",
            },
        ]
    return [
        {
            "role": "hook",
            "voiceover": f"История начинается так: {topic}. Сразу к главному моменту.",
            "caption": "НАЧАЛО ИСТОРИИ",
            "visual_prompt": f"cinematic vertical scene {topic}, dramatic lighting",
        },
        {
            "role": "detail",
            "voiceover": "Постепенно всплывают детали, которые меняют представление о происходящем.",
            "caption": "ПОВОРОТ",
            "visual_prompt": f"atmospheric detail shot for {topic}, moody light",
        },
        {
            "role": "climax",
            "voiceover": "Наступает решающий момент, где всё становится на свои места.",
            "caption": "КУЛЬМИНАЦИЯ",
            "visual_prompt": f"high tension vertical shot for {topic}, cinematic contrast",
        },
        {
            "role": "finale",
            "voiceover": "Финал этой истории оставляет чёткий смысл. Напишите, что думаете вы.",
            "caption": "ФИНАЛ",
            "visual_prompt": f"reflective ending scene for {topic}, atmospheric lighting",
        },
    ]


def run_render(payload_path: str, output_path: str) -> str:
    payload = _load_payload(payload_path)
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    scenes = payload.get("scenes") or scenario.get("scenes") or []

    if not isinstance(scenes, list) or not scenes:
        scenes = _build_default_scenes(payload, scenario)

    work_dir = Path("work/render_scenes")
    work_dir.mkdir(parents=True, exist_ok=True)

    prepared: List[Dict[str, str]] = []
    raw_durations: List[float] = []
    ai_video_used = 0

    for idx, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            scene = {"voiceover": str(scene), "caption": str(scene), "visual_prompt": str(scene)}

        voice_txt = _extract_scene_field(scene, ["voiceover", "narration", "text", "caption"], "Продолжаем обзор")
        cap_txt = _extract_scene_field(scene, ["caption", "title", "text"], voice_txt)
        visual_prompt = _extract_scene_field(scene, ["visual_prompt", "visual", "visual_description"], cap_txt)
        sub_txt = wrap_subtitle_lines(cap_txt)

        voice_file = work_dir / f"voice_{idx + 1:02d}.mp3"
        actual_voice, v_dur, engine = synthesize_voiceover(voice_txt, str(voice_file), min_duration_sec=3.5)
        logger.info("Scene %d voice via %s (%.2fs)", idx + 1, engine, v_dur)

        scene_for_media = dict(scene)
        scene_for_media["visual_prompt"] = visual_prompt

        media_file, used_ai = fetch_scene_media_item(
            scene_for_media,
            idx,
            work_dir,
            payload=payload,
            ai_video_used=ai_video_used,
        )
        if used_ai:
            ai_video_used += 1

        prepared.append({"media_path": media_file, "voice_path": actual_voice, "subtitle_text": sub_txt})
        raw_durations.append(max(3.0, v_dur + 0.4))

    target_durations = _adjust_durations(raw_durations)
    clips: List[Path] = []
    voice_tracks: List[Path] = []

    for idx, item in enumerate(prepared):
        clip = _render_single_scene(
            idx,
            item["media_path"],
            item["voice_path"],
            target_durations[idx],
            work_dir,
        )
        clips.append(clip)
        voice_tracks.append(Path(item["voice_path"]))

    concat_video = work_dir / "concat_raw.mp4"
    _concat_clips(clips, concat_video)

    muxed_video = work_dir / "muxed_no_subs.mp4"
    _mix_final_audio(concat_video, voice_tracks, muxed_video, work_dir, payload)

    ass_file = work_dir / "subtitles.ass"
    build_ass_subtitles(prepared, target_durations, ass_file)

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    _burn_ass_subtitles(muxed_video, ass_file, out_file)

    mirror_file = Path("output/final_9x16.mp4")
    mirror_file.parent.mkdir(parents=True, exist_ok=True)
    if out_file.resolve() != mirror_file.resolve():
        shutil.copy2(out_file, mirror_file)

    final_dur = measure_duration_sec(str(out_file), 0.0)
    logger.info("Render finished: %s (%.2fs)", out_file, final_dur)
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
