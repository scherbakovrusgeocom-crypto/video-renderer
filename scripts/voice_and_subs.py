import asyncio
import concurrent.futures
import json
import os
import re
import subprocess
import unicodedata
import urllib.error
import urllib.request
from typing import Optional, Tuple

RANVIK_BASE_URL = os.getenv("RANVIK_BASE_URL", "https://api.ranvik.ru/v1").rstrip("/")
DEFAULT_RANVIK_TTS_MODEL = "fish-audio-s2-1-pro"
DEFAULT_FISH_VOICE = "b347db033a6549378b48d00acb0d06cd"


def _get_ranvik_key() -> str:
    return (
        os.getenv("RANVIK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()


def _get_ranvik_tts_model() -> str:
    return (os.getenv("RANVIK_TTS_MODEL") or DEFAULT_RANVIK_TTS_MODEL).strip()


def _get_fish_voice() -> str:
    val = (os.getenv("RANVIK_TTS_VOICE") or DEFAULT_FISH_VOICE).strip()
    if not val or val.lower() == "auto":
        return DEFAULT_FISH_VOICE
    return val


def sanitize_caption_glyphs(text: str) -> str:
    s = str(text or "")
    s = unicodedata.normalize("NFKC", s)

    replacements = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2212": "-",
        "\u00ab": '"',
        "\u00bb": '"',
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u2026": "...",
        "\u00a0": " ",
    }
    for src, dst in replacements.items():
        s = s.replace(src, dst)

    cleaned_chars = []
    for ch in s:
        cat = unicodedata.category(ch)
        code = ord(ch)
        if cat.startswith(("C", "S")):
            if ch in {"\n", "\r", "\t"}:
                cleaned_chars.append(" ")
            continue
        if code > 0xFFFF and cat != "L":
            continue
        cleaned_chars.append(ch)

    s = "".join(cleaned_chars)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def clean_speech_text(text: str) -> str:
    s = str(text or "")
    s = re.sub(r"```(?:json|text)?|```", " ", s, flags=re.I)
    s = re.sub(r"[{}\[\]`]", " ", s)
    s = re.sub(
        r"\b(?:scene_number|scene|visual_prompt|voiceover|caption|title|mode|role|cta|duration_sec)\s*:\s*",
        " ",
        s,
        flags=re.I,
    )
    return sanitize_caption_glyphs(s)


def wrap_caption(text: str, max_chars: int = 22, max_lines: int = 2) -> str:
    words = clean_speech_text(text).split()
    if not words:
        return ""

    lines = []
    cur = ""
    truncated = False

    for idx, word in enumerate(words):
        if len(word) > max_chars:
            part = word[:max_chars]
            if cur:
                lines.append(cur)
                cur = ""
                if len(lines) >= max_lines:
                    truncated = True
                    break
            lines.append(part)
            if len(lines) >= max_lines:
                truncated = len(word) > max_chars or idx < len(words) - 1
                break
            continue

        cand = f"{cur} {word}".strip() if cur else word
        if len(cand) <= max_chars:
            cur = cand
        else:
            lines.append(cur)
            if len(lines) >= max_lines:
                truncated = True
                cur = ""
                break
            cur = word

    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif cur and len(lines) >= max_lines:
        truncated = True

    if truncated and lines:
        last = lines[-1].rstrip(".!?,;:- ")
        if len(last) >= max_chars:
            last = last[: max(1, max_chars - 1)].rstrip()
        lines[-1] = f"{last}..."

    return "\n".join(lines[:max_lines])


def escape_drawtext(text: str) -> str:
    t = sanitize_caption_glyphs(text)
    t = t.replace("\\", "\\\\")
    t = t.replace(":", "\\:")
    t = t.replace("'", "\\'")
    t = t.replace("%", "\\%")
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
            val = float(r.stdout.strip())
            if val > 0.2:
                return val
    except Exception:
        pass
    return float(fallback)


def _normalize_rate(rate_str: str) -> str:
    s = str(rate_str or "+0%").strip()
    if not s.endswith("%"):
        s = f"{s}%"
    if not s.startswith(("+", "-")):
        s = f"+{s}"
    return s


def _speed_for_scene(mode: str = "cinema_story", role: str = "") -> float:
    env_speed = os.getenv("RANVIK_TTS_SPEED", "").strip()
    if env_speed:
        try:
            val = float(env_speed)
            return max(0.5, min(2.0, round(val, 2)))
        except ValueError:
            pass
    m = str(mode or "").strip().lower()
    r = str(role or "").strip().lower()
    if m in {"promo", "promo_link", "commercial", "ad"}:
        return 1.08 if r in {"cta", "outro", "hook"} else 1.05
    if r in {"reflection", "atmosphere", "outro"}:
        return 0.96
    return 1.0


def choose_voice_and_rate(
    mode: str = "cinema_story",
    role: str = "",
    scene_index: int = 1,
) -> Tuple[str, str]:
    m = str(mode or "").strip().lower()
    r = str(role or "").strip().lower()
    is_promo = m in {"promo", "promo_link", "commercial", "ad"}

    if is_promo:
        if r in {"cta", "outro", "hook"}:
            return "ru-RU-SvetlanaNeural", "+8%"
        return "ru-RU-DmitryNeural", "+6%"

    if r in {"climax", "twist", "hook"} or scene_index == 1:
        return "ru-RU-DmitryNeural", "+1%"
    if r in {"reflection", "atmosphere", "outro"}:
        return "ru-RU-SvetlanaNeural", "-2%"
    return "ru-RU-DmitryNeural", "+0%"


def _extract_audio_url_from_json(raw_bytes: bytes) -> str:
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
    except Exception:
        return ""
    if isinstance(data, dict):
        for key in ("url", "audio_url", "output_url", "file_url"):
            val = data.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
        for container_key in ("data", "results", "outputs", "audio"):
            item = data.get(container_key)
            if isinstance(item, list) and item and isinstance(item[0], dict):
                for key in ("url", "audio_url", "output_url"):
                    val = item[0].get(key)
                    if isinstance(val, str) and val.startswith("http"):
                        return val
            elif isinstance(item, dict):
                for key in ("url", "audio_url", "output_url"):
                    val = item.get(key)
                    if isinstance(val, str) and val.startswith("http"):
                        return val
    return ""


def _save_ranvik_audio_bytes(raw: bytes, out_mp3: str) -> bool:
    if not raw or len(raw) < 200:
        return False

    audio_url = _extract_audio_url_from_json(raw)
    if audio_url:
        dl_req = urllib.request.Request(audio_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(dl_req, timeout=60) as dl_resp:
            audio_bytes = dl_resp.read()
        if audio_bytes and len(audio_bytes) > 400:
            with open(out_mp3, "wb") as f:
                f.write(audio_bytes)
            return True
        return False

    if raw.lstrip()[:1] not in (b"{", b"["):
        with open(out_mp3, "wb") as f:
            f.write(raw)
        return os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 400

    return False


def _synth_ranvik_tts(text: str, out_mp3: str, mode: str = "cinema_story", role: str = "") -> bool:
    api_key = _get_ranvik_key()
    use_ranvik_tts = os.environ.get("USE_RANVIK_TTS", "1").strip().lower() not in {"0", "false", "no"}
    model_name = _get_ranvik_tts_model()
    if not api_key or not use_ranvik_tts or not model_name:
        return False

    trimmed_text = str(text or "")[:3000]
    voice_id = _get_fish_voice()
    speed_val = _speed_for_scene(mode=mode, role=role)
    out_fmt = (os.getenv("RANVIK_TTS_FORMAT") or "MP3").strip().upper()
    if out_fmt not in {"MP3", "WAV"}:
        out_fmt = "MP3"

    url = f"{RANVIK_BASE_URL}/audio/speech"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
    }

    payload = {
        "model": model_name,
        "outputFormat": out_fmt,
        "deliveryMethod": "sync",
        "speech": {
            "text": trimmed_text,
            "voice": voice_id,
            "speed": speed_val,
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
        if _save_ranvik_audio_bytes(raw, out_mp3):
            return True
    except urllib.error.HTTPError as exc:
        err_msg = exc.read().decode("utf-8", errors="ignore")[:240]
        print(f"[voice_and_subs] Ranvik TTS ({model_name}) HTTP {exc.code}: {err_msg}")
    except Exception as exc:
        print(f"[voice_and_subs] Ranvik TTS ({model_name}) failed: {exc}")

    return False


async def _synth_edge(text: str, out_mp3: str, voice: str, rate: str):
    import edge_tts

    comm = edge_tts.Communicate(text=text, voice=voice, rate=_normalize_rate(rate))
    await comm.save(out_mp3)


def _run_coro_sync(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    def _runner():
        new_loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(new_loop)
            return new_loop.run_until_complete(coro)
        finally:
            new_loop.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_runner).result(timeout=60)


def _synth_gtts(text: str, out_mp3: str, lang: str = "ru") -> bool:
    try:
        from gtts import gTTS

        tts = gTTS(text=text, lang=lang, slow=False)
        tts.save(out_mp3)
        return os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 300
    except Exception as exc:
        print(f"[voice_and_subs] gTTS fallback failed: {exc}")
        return False


def _normalize_audio_to_wav(src_audio: str, out_wav: str, target_dur: float) -> bool:
    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            src_audio,
            "-af",
            f"loudnorm=I=-16:TP=-1.5:LRA=11,apad=whole_dur={target_dur:.2f},aresample=44100",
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
    if res.returncode != 0 or not os.path.exists(out_wav) or os.path.getsize(out_wav) <= 500:
        res = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                src_audio,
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
    return res.returncode == 0 and os.path.exists(out_wav) and os.path.getsize(out_wav) > 500


def make_scene_audio(
    text: str,
    out_wav: str,
    min_dur_sec: float,
    mode: str = "cinema_story",
    role: str = "",
    scene_index: int = 1,
    preferred_voice: Optional[str] = None,
) -> Tuple[float, str]:
    spoken = clean_speech_text(text) or "Смотрите подробности"
    mp3_path = out_wav + ".mp3"

    if _synth_ranvik_tts(spoken, mp3_path, mode=mode, role=role):
        speech_dur = probe_duration(mp3_path, fallback=min_dur_sec)
        target_dur = max(float(min_dur_sec), round(speech_dur + 0.4, 2))
        if _normalize_audio_to_wav(mp3_path, out_wav, target_dur):
            return target_dur, f"ranvik_tts:{_get_ranvik_tts_model()}"

    use_edge = os.environ.get("USE_EDGE_TTS", "1").strip().lower() not in {"0", "false", "no"}
    if use_edge:
        auto_voice, rate = choose_voice_and_rate(mode=mode, role=role, scene_index=scene_index)
        candidates = []
        if preferred_voice:
            candidates.append(preferred_voice)
        for v in (auto_voice, "ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural"):
            if v not in candidates:
                candidates.append(v)

        for voice in candidates:
            try:
                _run_coro_sync(_synth_edge(spoken, mp3_path, voice=voice, rate=rate))
                if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 400:
                    speech_dur = probe_duration(mp3_path, fallback=min_dur_sec)
                    target_dur = max(float(min_dur_sec), round(speech_dur + 0.4, 2))
                    if _normalize_audio_to_wav(mp3_path, out_wav, target_dur):
                        return target_dur, f"edge_tts:{voice}"
            except Exception as exc:
                print(f"[voice_and_subs] edge-tts ({voice}) failed: {exc}")

    if _synth_gtts(spoken, mp3_path, lang="ru"):
        speech_dur = probe_duration(mp3_path, fallback=min_dur_sec)
        target_dur = max(float(min_dur_sec), round(speech_dur + 0.4, 2))
        if _normalize_audio_to_wav(mp3_path, out_wav, target_dur):
            return target_dur, "gtts_fallback"

    fallback_dur = max(3.5, float(min_dur_sec))
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            f"{fallback_dur:.2f}",
            out_wav,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return fallback_dur, "silent_fallback"
