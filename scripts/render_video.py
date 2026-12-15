import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from voice_and_subs import (
    DEFAULT_HEIGHT,
    DEFAULT_VOICE,
    DEFAULT_VOICE_PITCH,
    DEFAULT_VOICE_RATE,
    DEFAULT_VOICE_START_DELAY_SEC,
    DEFAULT_WIDTH,
    build_voice_and_subtitles,
    get_media_duration,
    log,
    run_cmd,
)
from audio_mixer import mix_voice_music_and_sfx
from media_fetcher import (
    DEFAULT_FPS,
    MAX_PRUNA_VIDEO_SCENES,
    fetch_scene_clips,
    is_valid_video_file,
)


def extract_json_payload(raw_text: str) -> Dict[str, Any]:
    txt = (raw_text or "").strip()
    if not txt:
        raise ValueError("Пустой текст сценария/JSON.")
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", txt, flags=re.IGNORECASE)
    if fence_match:
        txt = fence_match.group(1).strip()
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end != -1 and end > start:
        txt = txt[start : end + 1]
    data = json.loads(txt)
    if not isinstance(data, dict):
        raise ValueError("Корневой JSON должен быть объектом.")
    return data


def normalize_scenes(payload: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str, str, str, Optional[str]]:
    raw_scenes = payload.get("scenes")
    if not isinstance(raw_scenes, list) or not raw_scenes:
        raise ValueError("В сценарии отсутствует непустой список 'scenes'.")

    visual_anchor = str(payload.get("visual_anchor") or "").strip()
    subject_lock = str(payload.get("subject_lock") or "").strip()
    ambience_prompt = str(payload.get("ambience_prompt") or "").strip()
    default_source_image = (
        payload.get("default_source_image")
        or payload.get("source_image")
        or payload.get("image_path")
        or payload.get("image_url")
    )
    if isinstance(default_source_image, str):
        default_source_image = default_source_image.strip() or None
    else:
        default_source_image = None

    scenes: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_scenes):
        if not isinstance(item, dict):
            continue
        sc = dict(item)
        sc["scene_number"] = int(sc.get("scene_number") or (idx + 1))
        dur = sc.get("duration_sec") if sc.get("duration_sec") is not None else sc.get("duration")
        try:
            dur_f = float(dur) if dur is not None else 6.0
        except (TypeError, ValueError):
            dur_f = 6.0
        sc["duration_sec"] = max(2.0, min(20.0, dur_f))
        scenes.append(sc)

    if not scenes:
        raise ValueError("Не удалось сформировать ни одной корректной сцены.")

    return scenes, visual_anchor, subject_lock, ambience_prompt, default_source_image


def apply_focus_and_framing(
    clip_path: Path,
    target_dur: float,
    scene_idx: int,
    out_path: Path,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
) -> Path:
    """
    Выравнивает длительность клипа, удерживает единый фокус на объекте
    (лёгкая стабилизация фокуса и мягкий контраст/виньетка)
    и добавляет плавный вход/выход для бесшовной склейки.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = max(1.0, float(target_dur))
    src_dur = get_media_duration(clip_path)

    input_args: List[str] = []
    if 0.05 < src_dur < dur:
        input_args = ["-stream_loop", "-1"]

    fade_out_st = max(0.0, dur - 0.25)
    focus_w = int(round(width * 1.03))
    focus_h = int(round(height * 1.03))

    vf = (
        f"scale={focus_w}:{focus_h}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},"
        f"fps={fps},"
        "eq=contrast=1.03:brightness=0.01:saturation=1.04,"
        "vignette=PI/6,"
        f"fade=t=in:st=0:d=0.22,fade=t=out:st={fade_out_st:.3f}:d=0.25,"
        "format=yuv420p"
    )
    run_cmd(
        [
            "ffmpeg",
            "-y",
            *input_args,
            "-i",
            str(clip_path),
            "-vf",
            vf,
            "-t",
            f"{dur:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "19",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(out_path),
        ],
        check=True,
    )
    return out_path


def concat_video_clips(
    prepared_clips: List[Path],
    work_dir: Path,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
) -> Path:
    """Склеивает подготовленные сцены в единую видеодорожку без звука."""
    if not prepared_clips:
        raise ValueError("Нет подготовленных клипов для сборки видео.")

    concat_file = work_dir / "video_concat.txt"
    with concat_file.open("w", encoding="utf-8") as f:
        for p in prepared_clips:
            f.write(f"file '{p.as_posix()}'\n")

    silent_video = work_dir / "silent_timeline.mp4"
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-vf",
            f"scale={width}:{height},fps={fps},format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "19",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(silent_video),
        ],
        check=True,
    )
    return silent_video


def escape_ffmpeg_filter_path(path: Path) -> str:
    s = path.resolve().as_posix()
    s = s.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    return s


def mux_video_audio_and_subtitles(
    silent_video: Path,
    mixed_audio: Path,
    ass_path: Path,
    out_mp4: Path,
) -> Path:
    """
    Соединяет видеодорожку, сведённый звук (голос + музыка + SFX) и ASS-субтитры
    в итоговый вертикальный MP4 (H.264 + AAC).
    """
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    vid_dur = get_media_duration(silent_video)
    aud_dur = get_media_duration(mixed_audio)
    total_dur = max(1.0, vid_dur, aud_dur)

    vf_parts: List[str] = ["format=yuv420p"]
    if ass_path.exists() and ass_path.stat().st_size > 0:
        esc_ass = escape_ffmpeg_filter_path(ass_path)
        vf_parts.append(f"ass='{esc_ass}'")

    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(silent_video),
            "-i",
            str(mixed_audio),
            "-vf",
            ",".join(vf_parts),
            "-t",
            f"{total_dur:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "19",
            "-pix_fmt",
            "yuv420p",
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
            str(out_mp4),
        ],
        check=True,
    )
    if not is_valid_video_file(out_mp4):
        raise RuntimeError(f"Итоговый файл не прошёл проверку целостности: {out_mp4}")
    return out_mp4


def render_from_payload(
    payload: Dict[str, Any],
    out_mp4: Path = Path("output/final_video.mp4"),
    work_dir: Path = Path("work"),
    ranvik_api_key: Optional[str] = None,
    max_video_scenes: int = MAX_PRUNA_VIDEO_SCENES,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
) -> Path:
    """Полный конвейер сборки ролика из словаря сценария."""
    t0 = time.monotonic()
    work_dir.mkdir(parents=True, exist_ok=True)

    scenes, visual_anchor, subject_lock, ambience_prompt, default_source_image = normalize_scenes(payload)
    music_mood = str(payload.get("music_mood") or "calm").strip()
    custom_music_raw = payload.get("music_path") or payload.get("custom_music_path")
    custom_music_path = Path(str(custom_music_raw)) if custom_music_raw else None

    api_key = (
        ranvik_api_key
        or os.getenv("RANVIK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()

    log(f"Шаг 1/4: голос ({DEFAULT_VOICE}) и субтитры для {len(scenes)} сцен...")
    voice_wav, ass_path, scene_durations = build_voice_and_subtitles(
        scenes=scenes,
        work_dir=work_dir,
        start_delay_sec=DEFAULT_VOICE_START_DELAY_SEC,
        voice=DEFAULT_VOICE,
        rate=DEFAULT_VOICE_RATE,
        pitch=DEFAULT_VOICE_PITCH,
        width=width,
        height=height,
    )

    log("Шаг 2/4: сведение голоса, фоновой музыки и чистых SFX...")
    mixed_audio = mix_voice_music_and_sfx(
        voice_wav=voice_wav,
        scenes=scenes,
        scene_durations=scene_durations,
        ambience_prompt=ambience_prompt,
        music_mood=music_mood,
        work_dir=work_dir,
        custom_music_path=custom_music_path,
    )

    log("Шаг 3/4: подготовка кадров и оживление сцен...")
    raw_clips, pruna_count = fetch_scene_clips(
        scenes=scenes,
        scene_durations=scene_durations,
        work_dir=work_dir,
        api_key=api_key,
        visual_anchor=visual_anchor,
        subject_lock=subject_lock,
        default_source_image=default_source_image,
        max_video_scenes=max_video_scenes,
        width=width,
        height=height,
        fps=fps,
    )
    log(f"Оживлено сцен через видео-модель: {pruna_count} из {len(scenes)}.")

    log("Шаг 4/4: плавная смена кадров, фокус на объекте и сборка MP4...")
    framed_dir = work_dir / "framed_clips"
    framed_dir.mkdir(parents=True, exist_ok=True)
    prepared_clips: List[Path] = []
    for idx, clip_path in enumerate(raw_clips):
        dur = scene_durations[idx] if idx < len(scene_durations) else 6.0
        f_out = framed_dir / f"framed_{idx + 1:02d}.mp4"
        apply_focus_and_framing(
            clip_path=clip_path,
            target_dur=dur,
            scene_idx=idx,
            out_path=f_out,
            width=width,
            height=height,
            fps=fps,
        )
        prepared_clips.append(f_out)

    silent_video = concat_video_clips(
        prepared_clips=prepared_clips,
        work_dir=work_dir,
        width=width,
        height=height,
        fps=fps,
    )
    final_path = mux_video_audio_and_subtitles(
        silent_video=silent_video,
        mixed_audio=mixed_audio,
        ass_path=ass_path,
        out_mp4=out_mp4,
    )
    elapsed = time.monotonic() - t0
    log(f"Готово! Итоговый файл: {final_path} ({elapsed:.1f}с)")
    return final_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Сборка вертикального видео из JSON-сценария.")
    parser.add_argument("--input", "-i", required=True, help="Путь к JSON-файлу сценария.")
    parser.add_argument("--output", "-o", default="output/final_video.mp4", help="Путь к итоговому MP4.")
    parser.add_argument("--work-dir", "-w", default="work", help="Рабочая директория для кэша и промежуточных файлов.")
    parser.add_argument("--ranvik-key", default=None, help="API-ключ Ranvik (если не задан в окружении).")
    parser.add_argument("--max-video-scenes", type=int, default=MAX_PRUNA_VIDEO_SCENES, help="Лимит сцен для AI-оживления.")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH, help="Ширина видео.")
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT, help="Высота видео.")
    parser.add_argument("--fps", type=int, default=DEFAULT_FPS, help="Частота кадров.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    raw_content = Path(args.input).read_text(encoding="utf-8")
    payload = extract_json_payload(raw_content)
    render_from_payload(
        payload=payload,
        out_mp4=Path(args.output),
        work_dir=Path(args.work_dir),
        ranvik_api_key=args.ranvik_key,
        max_video_scenes=args.max_video_scenes,
        width=args.width,
        height=args.height,
        fps=args.fps,
    )


if __name__ == "__main__":
    main()