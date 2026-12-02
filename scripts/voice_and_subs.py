import asyncio
import os
import subprocess


def escape_drawtext(text):
    t = str(text or "").replace("\\", "\\\\")
    t = t.replace(":", "\\:").replace("'", "\\'").replace("%", "\\%")
    t = t.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return t.strip()


def wrap_caption(text, max_chars=24, max_lines=2):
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


async def _synth_edge_tts(text, out_mp3, voice="ru-RU-DmitryNeural"):
    import edge_tts
    comm = edge_tts.Communicate(text, voice=voice)
    await comm.save(out_mp3)


def make_scene_audio(text, out_wav, duration_sec, voice="ru-RU-DmitryNeural"):
    mp3_path = out_wav + ".mp3"
    spoken = str(text or "").strip()
    if spoken:
        try:
            asyncio.run(_synth_edge_tts(spoken, mp3_path, voice=voice))
            if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 300:
                res = subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", mp3_path,
                        "-ar", "44100", "-ac", "2", "-t", str(duration_sec),
                        out_wav,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                if res.returncode == 0 and os.path.exists(out_wav) and os.path.getsize(out_wav) > 500:
                    return out_wav
        except Exception as e:
            print(f"Edge-TTS fallback to silent audio: {e}")

    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", str(duration_sec), out_wav,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return out_wav
