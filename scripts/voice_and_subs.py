import asyncio
import os
import re
import subprocess


def clean_speech_text(text: str) -> str:
    s = str(text or "")
    s = re.sub(r"[{}\[\]`]", " ", s)
    s = re.sub(
        r"\b(scene_number|visual_prompt|voiceover|caption|title)\s*:\s*",
        " ",
        s,
        flags=re.I,
    )
    s = re.sub(r"\s+", " ", s).strip()
    return s


def sanitize_subtitle_text(text: str, fallback: str = "") -> str:
    s = str(text or "").replace("ё", "е").replace("Ё", "Е")
    s = re.sub(r"[^0-9A-Za-zА-Яа-я\s.,!?:;\-–—…\"'()]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s and fallback:
        return sanitize_subtitle_text(fallback, "")
    return s


def wrap_caption(text: str, max_chars: int = 23, max_lines: int = 2) -> str:
    words = sanitize_subtitle_text(text).split()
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
    out = "\n".join(lines)
    if len(" ".join(lines)) < len(" ".join(words)):
        out = out.rstrip(".!?…") + "…"
    return out


def escape_drawtext(text: str) -> str:
    t = str(text or "").replace("\\", "\\\\")
    t = t.replace(":", "\\:").replace("'", "\\'").replace("%", "\\%")
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    return t.strip()


def probe_duration(path: str, fallback: float = 6.0) -> float:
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
            return max(1.5, float(r.stdout.strip()))
    except Exception:
        pass
    return fallback


async def _synth_edge(text: str, out_mp3: str, voice: str):
    import edge_tts

    comm = edge_tts.Communicate(text=text, voice=voice, rate="+3%")
    await comm.save(out_mp3)


def _synth_gtts(text: str, out_mp3: str) -> bool:
    try:
        from gtts import gTTS

        tts = gTTS(text=text, lang="ru")
        tts.save(out_mp3)
        return os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 500
    except Exception as exc:
        print(f"[voice_and_subs] gTTS fallback failed: {exc}")
        return False


def _mp3_to_wav(mp3_path: str, out_wav: str, min_dur_sec: float) -> float:
    tts_dur = probe_duration(mp3_path, fallback=min_dur_sec)
    target_dur = max(float(min_dur_sec), tts_dur + 0.45)
    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            mp3_path,
            "-af",
            f"apad=whole_dur={target_dur:.2f},aresample=44100",
            "-ac",
            "2",
            "-t",
            f"{target_dur:.2f}",
            out_wav,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode == 0 and os.path.exists(out_wav) and os.path.getsize(out_wav) > 500:
        return target_dur
    raise RuntimeError(res.stderr or "ffmpeg failed converting mp3 to wav")


def make_scene_audio(text: str, out_wav: str, min_dur_sec: float) -> float:
    clean = clean_speech_text(text) or "Смотрите подробности"
    mp3_path = out_wav + ".mp3"
    voices = ["ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural"]

    for voice in voices:
        try:
            asyncio.run(_synth_edge(clean, mp3_path, voice))
            if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 500:
                return _mp3_to_wav(mp3_path, out_wav, min_dur_sec)
        except Exception as exc:
            print(f"[voice_and_subs] edge-tts ({voice}) failed: {exc}")

    if _synth_gtts(clean, mp3_path):
        try:
            return _mp3_to_wav(mp3_path, out_wav, min_dur_sec)
        except Exception as exc:
            print(f"[voice_and_subs] gTTS wav conversion failed: {exc}")

    dur = max(3.5, float(min_dur_sec))
    subprocess.run(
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
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return dur
