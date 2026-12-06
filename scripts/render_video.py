import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

from audio_mixer import mix_background_ambience
from media_fetcher import prepare_scene_assets
from voice_and_subs import (
    clean_speech_text,
    escape_drawtext,
    make_scene_audio,
    probe_duration,
    wrap_caption,
)

WORK_DIR = Path("work")
OUT_DIR = Path("output")
MIN_VIDEO_SEC = 42.0
MAX_VIDEO_SEC = 58.0
FPS = 30
WIDTH = 1080
HEIGHT = 1920


def _is_promo_mode(mode: str) -> bool:
    return str(mode or "").strip().lower() in {"promo", "promo_link", "commercial", "ad"}


def _normalize_mode(payload: Dict[str, Any], scenario: Dict[str, Any]) -> str:
    raw_mode = (
        payload.get("mode")
        or payload.get("video_mode")
        or scenario.get("mode")
        or scenario.get("video_mode")
        or ""
    )
    m = str(raw_mode).strip().lower()
    if m in {"promo", "promo_link", "commercial", "ad", "product"}:
        return "promo_link"
    if m in {"cinema", "cinema_photo", "photo", "image"}:
        return "cinema_photo"
    return "cinema_story"


def _extract_scenes(data: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]], List[str]]:
    scenario = data.get("scenario") if isinstance(data.get("scenario"), dict) else data
    if not isinstance(scenario, dict):
        scenario = {}

    mode = _normalize_mode(data, scenario)
    raw_scenes = scenario.get("scenes") or data.get("scenes") or []
    scenes: List[Dict[str, Any]] = []

    if isinstance(raw_scenes, list):
        for idx, item in enumerate(raw_scenes, start=1):
            if isinstance(item, dict):
                sc = dict(item)
            else:
                sc = {"voiceover": str(item), "caption": str(item)}
            sc.setdefault("scene_number", idx)
            scenes.append(sc)

    if not scenes:
        fallback_text = (
            data.get("topic")
            or data.get("prompt")
            or data.get("text")
            or "Смотрите подробности"
        )
        cleaned = clean_speech_text(str(fallback_text))
        parts = [p.strip() for p in re.split(r"[.!?]+", cleaned) if len(p.strip()) > 3]
        if not parts:
            parts = [cleaned or "Смотрите подробности"]
        while len(parts) < 6:
            parts.append(parts[len(parts) % len(parts)])
        for i, chunk in enumerate(parts[:6], start=1):
            scenes.append(
                {
                    "scene_number": i,
                    "role": "hook" if i == 1 else ("cta" if i == 6 else "scene"),
                    "voiceover": chunk,
                    "caption": chunk,
                    "visual_prompt": f"{chunk}, vertical 9:16 composition",
                }
            )

    media_urls: List[str] = []
    for key in ("media_urls", "images", "image_urls", "photo_urls"):
        val = data.get(key) or scenario.get(key)
        if isinstance(val, list):
            for u in val:
                if isinstance(u, str) and u.strip().startswith(("http://", "https://")):
                    media_urls.append(u.strip())
        elif isinstance(val, str) and val.strip():
            for part in re.split(r"[\s,;]+", val.strip()):
                if part.startswith(("http://", "https://")):
                    media_urls.append(part)

    return mode, scenes, media_urls


def _fit_durations_to_window(
    durations: List[float],
    min_total: float = MIN_VIDEO_SEC,
    max_total: float = MAX_VIDEO_SEC,
    transition_sec: float = 0.35,
) -> List[float]:
    """
    Корректирует длительности сцен без дублирования повторяющихся фраз так,
    чтобы итоговый ролик попадал в коридор 42–58 секунд.
    """
    n = len(durations)
    if n == 0:
        return []

    durs = [max(2.5, float(d)) for d in durations]
    overlap_total = max(0.0, (n - 1) * transition_sec)
    target_min_raw = min_total + overlap_total
    target_max_raw = max_total + overlap_total

    cur_sum = sum(durs)
    if cur_sum < target_min_raw:
        scale = target_min_raw / max(0.1, cur_sum)
        durs = [round(d * scale, 2) for d in durs]
    elif cur_sum > target_max_raw:
        scale = target_max_raw / max(0.1, cur_sum)
        durs = [max(2.2, round(d * scale, 2)) for d in durs]

    return durs


def _find_font_path() -> str:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return ""


def _build_subtitle_filter(caption_raw: str, font_path: str) -> str:
    wrapped = wrap_caption(caption_raw, max_chars=24, max_lines=2)
    escaped = escape_drawtext(wrapped)
    if not escaped:
        return ""
    font_opt = f":fontfile='{escape_drawtext(font_path)}'" if font_path else ""
    return (
        f"drawtext=text='{escaped}'{font_opt}:"
        "fontcolor=white:fontsize=50:line_spacing=12:"
        "box=1:boxcolor=black@0.68:boxborderw=22:"
        "x=(w-text_w)/2:y=h-h*0.20"
    )


def _render_image_scene(
    img_path: Path,
    wav_path: Path,
    caption_text: str,
    duration_sec: float,
    out_mp4: Path,
    scene_index: int,
    mode: str,
    font_path: str,
) -> None:
    promo = _is_promo_mode(mode)
    total_frames = max(30, int(round(duration_sec * FPS)))

    # Плавное движение камеры без рывков на увеличенном холсте
    if promo:
        if scene_index % 2 == 1:
            motion = f"zoompan=z='1.0+0.08*on/{total_frames}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d={total_frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
        else:
            motion = f"zoompan=z='1.06':x='(iw-iw/zoom)*(0.5+0.25*sin(2*PI*on/{total_frames}))':y='(ih-ih/zoom)/2':d={total_frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
    else:
        if scene_index % 2 == 1:
            motion = f"zoompan=z='1.0+0.10*on/{total_frames}':x='(iw-iw/zoom)*(0.5+0.2*cos(PI*on/{total_frames}))':y='(ih-ih/zoom)*(0.5+0.15*sin(PI*on/{total_frames}))':d={total_frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
        else:
            motion = f"zoompan=z='1.10-0.08*on/{total_frames}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)*(0.5+0.2*sin(PI*on/{total_frames}))':d={total_frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"

    vf_parts = [
        f"scale={WIDTH * 2}:{HEIGHT * 2}:force_original_aspect_ratio=increase",
        f"crop={WIDTH * 2}:{HEIGHT * 2}",
        motion,
        "setsar=1",
        f"format=yuv420p",
    ]
    sub_filter = _build_subtitle_filter(caption_text, font_path)
    if sub_filter:
        vf_parts.append(sub_filter)

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loop",
            "1",
            "-i",
            str(img_path),
            "-i",
            str(wav_path),
            "-t",
            f"{duration_sec:.2f}",
            "-vf",
            ",".join(vf_parts),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "21",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-shortest",
            str(out_mp4),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _render_video_scene(
    src_video: Path,
    wav_path: Path,
    caption_text: str,
    duration_sec: float,
    out_mp4: Path,
    font_path: str,
) -> None:
    vf_parts = [
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase",
        f"crop={WIDTH}:{HEIGHT}",
        f"fps={FPS}",
        "setsar=1",
        "format=yuv420p",
    ]
    sub_filter = _build_subtitle_filter(caption_text, font_path)
    if sub_filter:
        vf_parts.append(sub_filter)

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-stream_loop",
            "-1",
            "-i",
            str(src_video),
            "-i",
            str(wav_path),
            "-t",
            f"{duration_sec:.2f}",
            "-vf",
            ",".join(vf_parts),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "21",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-shortest",
            str(out_mp4),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _concat_with_transitions(
    clips: List[Path],
    durations: List[float],
    out_path: Path,
    transition_sec: float = 0.35,
) -> None:
    if len(clips) == 1:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(clips[0]), "-c", "copy", str(out_path)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return

    inputs: List[str] = []
    for c in clips:
        inputs.extend(["-i", str(c)])

    filter_lines: List[str] = []
    for i in range(len(clips)):
        filter_lines.append(f"[{i}:v]fps={FPS},format=yuv420p,setsar=1[v{i}];")
        filter_lines.append(
            f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}];"
        )

    cur_v = "[v0]"
    cur_a = "[a0]"
    elapsed = float(durations[0])
    transitions = ["fade", "dissolve", "wipeleft", "wiperight"]

    for i in range(1, len(clips)):
        offset = max(0.2, round(elapsed - transition_sec, 2))
        tr_name = transitions[(i - 1) % len(transitions)]
        nxt_v = f"[vf{i}]"
        nxt_a = f"[af{i}]"
        filter_lines.append(
            f"{cur_v}[v{i}]xfade=transition={tr_name}:duration={transition_sec:.2f}:offset={offset:.2f}{nxt_v};"
        )
        filter_lines.append(f"{cur_a}[a{i}]acrossfade=d={transition_sec:.2f}{nxt_a};")
        cur_v = nxt_v
        cur_a = nxt_a
        elapsed += float(durations[i]) - transition_sec

    filter_complex = "\n".join(filter_lines)
    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            *inputs,
            "-filter_complex",
            filter_complex,
            "-map",
            cur_v,
            "-map",
            cur_a,
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "21",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            str(out_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    if res.returncode != 0 or not out_path.exists():
        print(f"[render_video] xfade fallback to concat demuxer: {res.stderr[-300:]}")
        concat_list = WORK_DIR / "concat.txt"
        concat_list.write_text(
            "\n".join(f"file '{p.resolve()}'" for p in clips),
            encoding="utf-8",
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "21",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                str(out_path),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


async def main() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    payload_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("payload.json")
    if not payload_path.exists():
        raise FileNotFoundError(f"Payload file not found: {payload_path}")

    data = json.loads(payload_path.read_text(encoding="utf-8"))
    mode, scenes, media_urls = _extract_scenes(data)
    font_path = _find_font_path()

    print(f"[render_video] Mode={mode}, scenes={len(scenes)}, media_urls={len(media_urls)}")

    # 1. Подготавливаем визуал (ваши фото -> точечный AI-видеоакцент -> ideogram-4-6 -> атмосферный фон)
    assets = prepare_scene_assets(
        scenes=scenes,
        media_urls=media_urls,
        work_dir=WORK_DIR,
        mode=mode,
    )

    # 2. Озвучиваем каждую сцену по её уникальному тексту без дублирования одной и той же строки
    wav_paths: List[Path] = []
    raw_durations: List[float] = []
    captions: List[str] = []
    roles: List[str] = []

    for idx, sc in enumerate(scenes, start=1):
        voice_raw = (
            sc.get("voiceover")
            or sc.get("narration")
            or sc.get("text")
            or sc.get("caption")
            or "Смотрите подробности"
        )
        caption_raw = sc.get("caption") or sc.get("title") or voice_raw
        role = str(sc.get("role") or "")
        base_min = float(sc.get("duration_sec") or sc.get("duration") or 6.5)

        wav_file = WORK_DIR / f"scene_{idx}.wav"
        dur_sec, voice_src = make_scene_audio(
            text=str(voice_raw),
            out_wav=str(wav_file),
            min_dur_sec=base_min,
            mode=mode,
            role=role,
            scene_index=idx,
        )
        print(f"[render_video] Scene {idx}: dur={dur_sec:.2f}s, voice={voice_src}, asset={assets[idx-1]['source']}")
        wav_paths.append(wav_file)
        raw_durations.append(dur_sec)
        captions.append(str(caption_raw))
        roles.append(role)

    # 3. Выравниваем суммарную длительность в коридор 42–58 секунд
    final_durations = _fit_durations_to_window(
        raw_durations,
        min_total=MIN_VIDEO_SEC,
        max_total=MAX_VIDEO_SEC,
    )

    scene_clips: List[Path] = []
    for idx, (asset, wav_file, cap_text, dur) in enumerate(
        zip(assets, wav_paths, captions, final_durations), start=1
    ):
        clip_path = WORK_DIR / f"clip_{idx}.mp4"
        if asset["kind"] == "video":
            _render_video_scene(
                src_video=Path(asset["path"]),
                wav_path=wav_file,
                caption_text=cap_text,
                duration_sec=dur,
                out_mp4=clip_path,
                font_path=font_path,
            )
        else:
            _render_image_scene(
                img_path=Path(asset["path"]),
                wav_path=wav_file,
                caption_text=cap_text,
                duration_sec=dur,
                out_mp4=clip_path,
                scene_index=idx,
                mode=mode,
                font_path=font_path,
            )
        scene_clips.append(clip_path)

    raw_assembled = WORK_DIR / "assembled_no_ambience.mp4"
    _concat_with_transitions(scene_clips, final_durations, raw_assembled)

    # 4. Сводим с фоновым звуком / эффектами через elevenlabs-sound-effects-v3 (в audio_mixer.py)
    scenario_obj = data.get("scenario") if isinstance(data.get("scenario"), dict) else data
    ambience_prompt = (
        scenario_obj.get("ambience_prompt")
        or scenario_obj.get("sfx_prompt")
        or data.get("ambience_prompt")
    )
    final_video = OUT_DIR / "final_9x16.mp4"
    mix_background_ambience(
        video_in=raw_assembled,
        video_out=final_video,
        work_dir=WORK_DIR,
        mode=mode,
        ambience_prompt=ambience_prompt,
    )

    actual_dur = probe_duration(str(final_video), fallback=sum(final_durations))
    print(f"[render_video] Done: {final_video.resolve()} ({actual_dur:.1f}s)")


if __name__ == "__main__":
    asyncio.run(main())
