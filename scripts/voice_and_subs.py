import asyncio
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_VOICE = "ru-RU-DmitryNeural"
DEFAULT_VOICE_RATE = "+0%"
DEFAULT_VOICE_PITCH = "+0Hz"
DEFAULT_VOICE_START_DELAY_SEC = 0.35

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def run_cmd(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Команда завершилась с кодом {proc.returncode}: {' '.join(cmd)}\n"
            f"STDERR: {proc.stderr[-1200:]}"
        )
    return proc


def get_media_duration(path: Path) -> float:
    if not path.exists() or path.stat().st_size == 0:
        return 0.0
    proc = run_cmd(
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
        check=False,
    )
    try:
        val = float((proc.stdout or "").strip())
        return val if math.isfinite(val) and val > 0 else 0.0
    except ValueError:
        return 0.0


def enforce_male_voice(voice_name: Optional[str]) -> str:
    """Гарантирует использование только мужского голоса ru-RU-DmitryNeural."""
    candidate = (voice_name or "").strip()
    if not candidate:
        return DEFAULT_VOICE
    low = candidate.lower()
    forbidden_markers = (
        "female",
        "svetlana",
        "dariya",
        "irina",
        "anna",
        "elena",
        "olga",
        "maria",
    )
    if any(m in low for m in forbidden_markers):
        return DEFAULT_VOICE
    if candidate != DEFAULT_VOICE and low.startswith("ru-ru-"):
        return DEFAULT_VOICE
    return DEFAULT_VOICE


def synthesize_tts_edge(
    text: str,
    out_mp3: Path,
    voice: Optional[str] = None,
    rate: str = DEFAULT_VOICE_RATE,
    pitch: str = DEFAULT_VOICE_PITCH,
) -> bool:
    """Синтезирует речь строго голосом ru-RU-DmitryNeural через edge-tts / CLI."""
    clean_text = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean_text:
        return False

    active_voice = enforce_male_voice(voice)
    out_mp3.parent.mkdir(parents=True, exist_ok=True)

    try:
        import edge_tts

        async def _run_edge() -> None:
            communicate = edge_tts.Communicate(
                text=clean_text,
                voice=active_voice,
                rate=rate,
                pitch=pitch,
            )
            await communicate.save(str(out_mp3))

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            with tempfile.NamedTemporaryFile(
                suffix=".py", delete=False, mode="w", encoding="utf-8"
            ) as tmp_py:
                tmp_py.write(
                    "import asyncio, sys, edge_tts\n"
                    "async def main():\n"
                    "    c = edge_tts.Communicate(sys.argv[1], sys.argv[2], rate=sys.argv[3], pitch=sys.argv[4])\n"
                    "    await c.save(sys.argv[5])\n"
                    "asyncio.run(main())\n"
                )
                py_path = tmp_py.name
            try:
                run_cmd(
                    [sys.executable, py_path, clean_text, active_voice, rate, pitch, str(out_mp3)],
                    check=True,
                )
            finally:
                if os.path.exists(py_path):
                    os.remove(py_path)
        else:
            asyncio.run(_run_edge())

        if out_mp3.exists() and out_mp3.stat().st_size > 200 and get_media_duration(out_mp3) > 0.1:
            return True
    except Exception as exc:
        log(f"edge_tts модуль не сработал ({exc}), пробуем CLI edge-tts...")

    try:
        run_cmd(
            [
                "edge-tts",
                "--voice",
                active_voice,
                "--rate",
                rate,
                "--pitch",
                pitch,
                "--text",
                clean_text,
                "--write-media",
                str(out_mp3),
            ],
            check=True,
        )
        if out_mp3.exists() and out_mp3.stat().st_size > 200 and get_media_duration(out_mp3) > 0.1:
            return True
    except Exception as exc:
        log(f"CLI edge-tts не сработал ({exc}), используем мягкий низкий резервный тон...")

    dur = max(1.5, min(12.0, len(clean_text) * 0.065))
    fade_out_st = max(0.0, dur - 0.2)
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=118:sample_rate=44100:duration={dur:.2f}",
            "-af",
            f"volume=0.06,afade=t=in:st=0:d=0.15,afade=t=out:st={fade_out_st:.2f}:d=0.2",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(out_mp3),
        ],
        check=True,
    )
    return out_mp3.exists() and out_mp3.stat().st_size > 0


def split_text_chunks(text: str, max_chunk_chars: int = 42) -> List[str]:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return []
    parts = re.split(r"(?<=[.!?…;:])\s+", clean)
    chunks: List[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if len(part) <= max_chunk_chars:
            chunks.append(part)
        else:
            words = part.split()
            buf: List[str] = []
            for word in words:
                candidate = (" ".join(buf + [word])).strip()
                if len(candidate) <= max_chunk_chars or not buf:
                    buf.append(word)
                else:
                    chunks.append(" ".join(buf))
                    buf = [word]
            if buf:
                chunks.append(" ".join(buf))
    return chunks


def wrap_subtitle_lines(text: str, max_chars_per_line: int = 23, max_lines: int = 2) -> List[str]:
    words = re.sub(r"\s+", " ", (text or "")).strip().split()
    if not words:
        return []
    lines: List[str] = []
    cur: List[str] = []
    for word in words:
        candidate = (" ".join(cur + [word])).strip()
        if len(candidate) <= max_chars_per_line or not cur:
            cur.append(word)
        else:
            lines.append(" ".join(cur))
            cur = [word]
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(" ".join(cur))
    elif cur and lines:
        tail = " ".join(cur)
        lines[-1] = (lines[-1] + " " + tail)[: max_chars_per_line + 8]
    return lines


def format_ass_time(seconds: float) -> str:
    sec = max(0.0, float(seconds))
    hours = int(sec // 3600)
    minutes = int((sec % 3600) // 60)
    rem = sec % 60.0
    return f"{hours}:{minutes:02d}:{rem:05.2f}"


def escape_ass_text(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def build_voice_and_subtitles(
    scenes: List[Dict[str, Any]],
    work_dir: Path,
    start_delay_sec: float = DEFAULT_VOICE_START_DELAY_SEC,
    voice: Optional[str] = None,
    rate: str = DEFAULT_VOICE_RATE,
    pitch: str = DEFAULT_VOICE_PITCH,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> Tuple[Path, Path, List[float]]:
    """
    Собирает единую дорожку мужского голоса (ru-RU-DmitryNeural),
    аккуратный ASS-файл субтитров без перекрытий между сценами и
    возвращает (voice_wav, ass_path, actual_scene_durations).
    """
    active_voice = enforce_male_voice(voice)
    audio_dir = work_dir / "voice_parts"
    audio_dir.mkdir(parents=True, exist_ok=True)

    scene_segments: List[Path] = []
    actual_durations: List[float] = []
    subtitle_events: List[Tuple[float, float, str]] = []
    timeline_cursor = 0.0

    for idx, sc in enumerate(scenes):
        sc_num = int(sc.get("scene_number") or (idx + 1))
        planned_dur = float(sc.get("duration_sec") or sc.get("duration") or 6.0)
        planned_dur = max(2.0, min(20.0, planned_dur))

        voice_text = str(sc.get("voiceover") or sc.get("text") or sc.get("caption") or "").strip()
        sub_text = str(sc.get("caption") or voice_text).strip()

        delay = max(0.0, float(start_delay_sec)) if idx == 0 else 0.12
        raw_mp3 = audio_dir / f"scene_{sc_num:02d}_raw.mp3"
        seg_wav = audio_dir / f"scene_{sc_num:02d}_seg.wav"

        speech_dur = 0.0
        if voice_text and synthesize_tts_edge(
            voice_text, raw_mp3, voice=active_voice, rate=rate, pitch=pitch
        ):
            speech_dur = get_media_duration(raw_mp3)

        seg_dur = max(planned_dur, delay + speech_dur + 0.35)
        actual_durations.append(seg_dur)

        if speech_dur > 0.05 and raw_mp3.exists():
            delay_ms = int(round(delay * 1000))
            run_cmd(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(raw_mp3),
                    "-af",
                    (
                        f"adelay={delay_ms}|{delay_ms},"
                        f"apad=whole_dur={seg_dur:.3f},"
                        "aresample=44100,aformat=sample_fmts=s16:channel_layouts=mono"
                    ),
                    "-t",
                    f"{seg_dur:.3f}",
                    str(seg_wav),
                ],
                check=True,
            )
        else:
            run_cmd(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    f"anullsrc=r=44100:cl=mono:d={seg_dur:.3f}",
                    "-t",
                    f"{seg_dur:.3f}",
                    str(seg_wav),
                ],
                check=True,
            )

        scene_segments.append(seg_wav)

        if sub_text:
            chunks = split_text_chunks(sub_text, max_chunk_chars=42)
            if not chunks:
                chunks = [sub_text[:44]]
            scene_start = timeline_cursor
            scene_end = timeline_cursor + seg_dur
            speech_start = min(scene_end - 0.5, scene_start + delay)
            avail_window = max(0.7, (scene_end - 0.10) - speech_start)
            step = avail_window / len(chunks)

            for c_idx, chunk in enumerate(chunks):
                ev_start = max(scene_start + 0.05, speech_start + c_idx * step)
                ev_end = min(scene_end - 0.06, ev_start + max(0.65, step - 0.05))
                if ev_end > ev_start + 0.15:
                    lines = wrap_subtitle_lines(chunk, max_chars_per_line=23, max_lines=2)
                    rendered = "\\N".join(escape_ass_text(line) for line in lines)
                    subtitle_events.append((ev_start, ev_end, rendered))

        timeline_cursor += seg_dur

    concat_list = audio_dir / "voice_concat.txt"
    with concat_list.open("w", encoding="utf-8") as f:
        for seg_path in scene_segments:
            f.write(f"file '{seg_path.as_posix()}'\n")

    voice_wav = work_dir / "voice_track.wav"
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c:a",
            "pcm_s16le",
            "-ar",
            "44100",
            "-ac",
            "1",
            str(voice_wav),
        ],
        check=True,
    )

    ass_path = work_dir / "subtitles.ass"
    ass_header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {int(width)}\n"
        f"PlayResY: {int(height)}\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,54,&H00FFFFFF,&H0000FFFF,&H00141414,&H88101010,"
        "-1,0,0,0,100,100,0,0,3,14,0,2,70,70,230,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    event_lines: List[str] = []
    for st, en, txt in subtitle_events:
        event_lines.append(
            f"Dialogue: 0,{format_ass_time(st)},{format_ass_time(en)},Default,,0,0,0,,{txt}"
        )

    ass_path.write_text(ass_header + "\n".join(event_lines) + "\n", encoding="utf-8")
    return voice_wav, ass_path, actual_durations