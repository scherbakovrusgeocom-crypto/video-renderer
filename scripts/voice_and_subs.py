import asyncio
import os
import subprocess


def escape_drawtext(text):
    t = str(text or "").replace("\\", "\\\\")
    t = t.replace(":", "\\:").replace("'", "\\'").replace("%", "\\%")
    t = t.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return t.strip()


def wrap_caption(text, max_chars=22, max_lines=2):
    words = str(text or "").strip().split()
    if not words:
        return "СКЛАД МУЖИКА"
    lines = []
    current = ""
    for w in words:
        candidate = (current + " " + w).strip()
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = w
            if len(lines) >= max_lines:
                break
    if len(lines) < max_lines and current:
        lines.append(current)
    return "\n".join(lines[:max_lines])


def probe_duration_sec(media_path, fallback_sec=5.0):
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                media_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if res.returncode == 0:
            val = float(res.stdout.strip())
            if val > 0.1:
                return val
    except Exception:
        pass
    return float(fallback_sec)


async def _synth_edge_tts(text, out_mp3, voices):
    import edge_tts
    last_err = None
    for v in voices:
        try:
            comm = edge_tts.Communicate(text, voice=v)
            await comm.save(out_mp3)
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 400:
                print(f"Edge-TTS OK with voice={v}, size={os.path.getsize(out_mp3)}B")
                return True
        except Exception as e:
            last_err = e
            print(f"Edge-TTS failed for voice={v}: {type(e).__name__}: {e}")
    if last_err:
        print(f"Edge-TTS exhausted all voices. Last error: {last_err}")
    return False


def _synth_gtts(text, out_mp3, lang="ru"):
    try:
        from gtts import gTTS
        tts = gTTS(text=text, lang=lang)
        tts.save(out_mp3)
        if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 400:
            print(f"gTTS fallback OK, size={os.path.getsize(out_mp3)}B")
            return True
    except Exception as e:
        print(f"gTTS fallback failed: {type(e).__name__}: {e}")
    return False


def make_scene_audio(text, out_wav, target_duration_sec, voice="ru-RU-DmitryNeural"):
    mp3_path = out_wav + ".mp3"
    spoken = str(text or "").strip()
    voices = [voice, "ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural"]
    voices = list(dict.fromkeys([v for v in voices if v]))

    synthesized = False
    if spoken:
        try:
            synthesized = asyncio.run(_synth_edge_tts(spoken, mp3_path, voices))
        except Exception as e:
            print(f"asyncio edge-tts error: {type(e).__name__}: {e}")
            synthesized = False

        if not synthesized:
            synthesized = _synth_gtts(spoken, mp3_path, lang="ru")

    if synthesized and os.path.exists(mp3_path):
        raw_dur = probe_duration_sec(mp3_path, fallback_sec=target_duration_sec)
        final_dur = max(3.0, min(raw_dur + 0.6, 20.0))
        res = subprocess.run(
            [
                "ffmpeg", "-y", "-i", mp3_path,
                "-af", f"apad=pad_dur={final_dur}",
                "-t", f"{final_dur:.2f}",
                "-ar", "44100", "-ac", "2",
                out_wav,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode == 0 and os.path.exists(out_wav) and os.path.getsize(out_wav) > 500:
            return out_wav, round(final_dur, 2)
        print(f"FFmpeg audio convert failed: {res.stderr}")

    fallback_dur = max(3.0, min(float(target_duration_sec or 5), 15.0))
    print(f"Using silent audio fallback ({fallback_dur}s) for text: {spoken[:50]!r}")
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", f"{fallback_dur:.2f}", out_wav,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return out_wav, round(fallback_dur, 2)