import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

RANVIK_BASE_URL = os.getenv("RANVIK_BASE_URL", "https://api.ranvik.ru/v1").rstrip("/")
SFX_MODEL = os.getenv("RANVIK_SFX_MODEL", "elevenlabs-sound-effects-v3").strip()


def _is_promo_mode(mode: str) -> bool:
    return str(mode or "").strip().lower() in {"promo", "promo_link", "commercial", "ad"}


def _get_api_key() -> str:
    return (
        os.getenv("RANVIK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()


def _probe_duration(path: Path, fallback: float = 10.0) -> float:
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
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            val = float(res.stdout.strip())
            if val > 0.2:
                return val
    except Exception:
        pass
    return float(fallback)


def _has_audio_stream(video_path: Path) -> bool:
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                str(video_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        return res.returncode == 0 and "audio" in (res.stdout or "")
    except Exception:
        return False


def _save_audio_response_bytes(raw: bytes, out_path: Path) -> bool:
    if not raw or len(raw) < 256:
        return False

    if raw.lstrip()[:1] in (b"{", b"["):
        try:
            payload = json.loads(raw.decode("utf-8", errors="ignore"))
            url = None
            if isinstance(payload, dict):
                url = (
                    payload.get("url")
                    or payload.get("audio_url")
                    or payload.get("output_url")
                    or (
                        (payload.get("data") or [{}])[0].get("url")
                        if isinstance(payload.get("data"), list) and payload.get("data")
                        else None
                    )
                )
            if url:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    audio_bytes = resp.read()
                if audio_bytes and len(audio_bytes) > 256:
                    out_path.write_bytes(audio_bytes)
                    return True
        except Exception as exc:
            print(f"[audio_mixer] JSON audio parse failed: {exc}")
        return False

    out_path.write_bytes(raw)
    return True


def generate_sfx_elevenlabs(
    prompt: str,
    out_audio_path: Path,
    duration_sec: float = 10.0,
    loop: bool = True,
    prompt_influence: float = 0.3,
) -> bool:
    api_key = _get_api_key()
    clean_prompt = " ".join(str(prompt or "").split()).strip()
    if not api_key or not clean_prompt:
        return False

    clamped_dur = max(0.5, min(30.0, round(float(duration_sec), 2)))
    clamped_inf = max(0.0, min(1.0, float(prompt_influence)))

    url = f"{RANVIK_BASE_URL}/audio/speech"
    body = json.dumps(
        {
            "model": SFX_MODEL,
            "text": clean_prompt,
            "duration_seconds": clamped_dur,
            "loop": bool(loop),
            "prompt_influence": clamped_inf,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
        return _save_audio_response_bytes(raw, out_audio_path)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")[:300]
        print(f"[audio_mixer] SFX HTTP {exc.code}: {err_body}")
        return False
    except Exception as exc:
        print(f"[audio_mixer] SFX request failed: {exc}")
        return False


def _build_looped_ambience_wav(
    source_audio: Path,
    out_wav: Path,
    target_dur: float,
    volume: float,
) -> bool:
    fade_out_start = max(0.5, float(target_dur) - 1.2)
    af = (
        f"aresample=44100,highpass=f=60,lowpass=f=9000,volume={volume:.3f},"
        f"afade=t=in:st=0:d=0.6,afade=t=out:st={fade_out_start:.2f}:d=1.2"
    )
    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-stream_loop",
            "-1",
            "-i",
            str(source_audio),
            "-t",
            f"{target_dur:.2f}",
            "-af",
            af,
            "-ac",
            "2",
            str(out_wav),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.returncode == 0 and out_wav.exists() and out_wav.stat().st_size > 500


def _build_soft_noise_bed(out_wav: Path, target_dur: float, promo: bool) -> bool:
    fade_out_start = max(0.5, float(target_dur) - 1.2)
    cutoff = 420 if promo else 680
    amp = 0.012 if promo else 0.024
    af = (
        f"lowpass=f={cutoff},highpass=f=70,volume={amp},"
        f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out_start:.2f}:d=1.2"
    )
    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anoisesrc=color=brown:r=44100:c=stereo",
            "-t",
            f"{target_dur:.2f}",
            "-af",
            af,
            str(out_wav),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.returncode == 0 and out_wav.exists() and out_wav.stat().st_size > 500


def mix_background_ambience(
    video_in: Path,
    video_out: Path,
    work_dir: Path,
    mode: str = "cinema_story",
    ambience_prompt: Optional[str] = None,
    enable_sfx: bool = True,
) -> Path:
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    promo = _is_promo_mode(mode)
    total_dur = _probe_duration(video_in, fallback=48.0)

    has_voice = _has_audio_stream(video_in)
    use_sfx = bool(enable_sfx) and (not promo or bool((ambience_prompt or "").strip()))

    default_prompt = (
        "clean subtle studio warmth and light motion texture, unobtrusive background"
        if promo
        else "cinematic atmospheric soundscape, gentle wind and natural depth, calm tension"
    )
    sfx_prompt = (str(ambience_prompt or "").strip()) or default_prompt

    amb_wav = work_dir / "ambience_track.wav"
    built_amb = False

    if use_sfx:
        raw_sfx = work_dir / "raw_sfx_elevenlabs.bin"
        gen_dur = min(12.0, max(4.0, round(min(total_dur, 12.0), 1)))
        ok = generate_sfx_elevenlabs(
            prompt=sfx_prompt,
            out_audio_path=raw_sfx,
            duration_sec=gen_dur,
            loop=True,
            prompt_influence=0.35 if not promo else 0.25,
        )
        if ok:
            vol = 0.14 if promo else 0.28
            built_amb = _build_looped_ambience_wav(raw_sfx, amb_wav, total_dur, volume=vol)

    if not built_amb:
        built_amb = _build_soft_noise_bed(amb_wav, total_dur, promo=promo)

    if not built_amb or not amb_wav.exists():
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_in), "-c", "copy", str(video_out)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return video_out

    if has_voice:
        filter_complex = (
            "[0:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,asplit=2[voice_main][voice_sc];"
            "[1:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[bg_raw];"
            "[bg_raw][voice_sc]sidechaincompress=threshold=0.04:ratio=4:attack=30:release=250:makeup=1[bg_ducked];"
            "[voice_main][bg_ducked]amix=inputs=2:duration=first:weights=1.0 0.9:dropout_transition=2[aout]"
        )
        res = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(video_in),
                "-i",
                str(amb_wav),
                "-filter_complex",
                filter_complex,
                "-map",
                "0:v:0",
                "-map",
                "[aout]",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-shortest",
                str(video_out),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    else:
        res = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(video_in),
                "-i",
                str(amb_wav),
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
                str(video_out),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    if res.returncode != 0 or not video_out.exists():
        print(f"[audio_mixer] mix fallback (copy original): {res.stderr[-300:]}")
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_in), "-c", "copy", str(video_out)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    return video_out
