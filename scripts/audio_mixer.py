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


def _save_audio_response_bytes(raw: bytes, out_path: Path) -> bool:
    if not raw or len(raw) < 256:
        return False

    # Если ответ пришёл в JSON с URL/base64, попробуем распарсить
    if raw.lstrip()[:1] in (b"{", b"["):
        try:
            payload = json.loads(raw.decode("utf-8", errors="ignore"))
            url = None
            if isinstance(payload, dict):
                url = (
                    payload.get("url")
                    or (payload.get("data") or [{}])[0].get("url")
                    if isinstance(payload.get("data"), list) and payload.get("data")
                    else None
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
    duration_sec: float = 12.0,
    loop: bool = True,
    prompt_influence: float = 0.3,
) -> bool:
    """
    Генерирует звуковой эффект или фоновую атмосферу через ElevenLabs Sound Effects V3
    на Ranvik API. Учитывает ограничение duration_seconds: 0.5..30 сек.
    """
    api_key = _get_api_key()
    clean_prompt = " ".join(str(prompt or "").split()).strip()
    if not api_key or not clean_prompt:
        return False

    clamped_dur = max(0.5, min(30.0, round(float(duration_sec), 2)))
    clamped_inf = max(0.0, min(1.0, float(prompt_influence)))

    # 1. Пробуем OpenAI-совместимый клиент, если установлен
    try:
        from openai import OpenAI  # type: ignore

        client = OpenAI(api_key=api_key, base_url=RANVIK_BASE_URL)
        resp = client.audio.speech.create(
            model=SFX_MODEL,
            text=clean_prompt,
            duration_seconds=clamped_dur,
            loop=bool(loop),
            prompt_influence=clamped_inf,
        )
        if hasattr(resp, "read"):
            raw = resp.read()
        elif hasattr(resp, "content"):
            raw = resp.content
        else:
            raw = bytes(resp)

        if _save_audio_response_bytes(raw, out_audio_path):
            return True
    except Exception as exc:
        print(f"[audio_mixer] OpenAI SDK SFX call fallback to HTTP: {exc}")

    # 2. Прямой HTTP-запрос к /v1/audio/speech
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
        with urllib.request.urlopen(req, timeout=90) as resp:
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
    """
    Приводит сгенерированный или локальный звук к стерео 44100 Hz заданной длительности
    с плавным зацикливанием и затуханием в конце.
    """
    fade_out_start = max(0.5, float(target_dur) - 1.2)
    af = (
        f"aresample=44100,volume={volume:.3f},"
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


def _build_soft_synth_bed(out_wav: Path, target_dur: float, promo: bool) -> bool:
    """
    Мягкий локальный резервный фон (без режущих частот), если API-эффекты отключены или недоступны.
    """
    fade_out_start = max(0.5, float(target_dur) - 1.2)
    if promo:
        # Очень лёгкий тёплый фон для коммерческого ролика
        expr = "0.008*sin(2*PI*110*t)+0.005*sin(2*PI*165*t)"
    else:
        # Спокойный глубокий эмбиент для художественного ролика
        expr = "0.015*sin(2*PI*82.4*t)+0.010*sin(2*PI*123.5*t)+0.006*sin(2*PI*164.8*t)"

    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc='{expr}':s=44100:c=stereo",
            "-t",
            f"{target_dur:.2f}",
            "-af",
            f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out_start:.2f}:d=1.2",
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
    """
    Накладывает звуковую атмосферу/эффект поверх готового видео с сохранением голоса сцены.
    В режиме promo держит фон минимальным, чтобы речь и продающий посыл были максимально чёткими.
    В режиме cinema добавляет атмосферный эмбиент (через elevenlabs-sound-effects-v3 при наличии ключа).
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    promo = _is_promo_mode(mode)
    total_dur = _probe_duration(video_in, fallback=48.0)

    # В коммерческом режиме по умолчанию не включаем навязчивый эмбиент, если явно не задан промпт и enable_sfx=True
    if promo and not ambience_prompt:
        use_sfx = False
    else:
        use_sfx = bool(enable_sfx)

    default_prompt = (
        "subtle warm modern studio ambient texture, soft low pulse, clean background"
        if promo
        else "cinematic atmospheric ambience, gentle wind and subtle nature texture, calm emotional mood"
    )
    sfx_prompt = (str(ambience_prompt or "").strip()) or default_prompt

    amb_wav = work_dir / "ambience_track.wav"
    built_amb = False

    if use_sfx:
        raw_sfx = work_dir / "raw_sfx_elevenlabs.bin"
        # Генерируем 15–20 сек (в пределах лимита 0.5..30s) с loop=True и зацикливаем на весь ролик
        gen_dur = min(20.0, max(5.0, round(min(total_dur, 20.0), 1)))
        ok = generate_sfx_elevenlabs(
            prompt=sfx_prompt,
            out_audio_path=raw_sfx,
            duration_sec=gen_dur,
            loop=True,
            prompt_influence=0.35 if not promo else 0.25,
        )
        if ok:
            vol = 0.08 if promo else 0.16
            built_amb = _build_looped_ambience_wav(raw_sfx, amb_wav, total_dur, volume=vol)

    if not built_amb:
        built_amb = _build_soft_synth_bed(amb_wav, total_dur, promo=promo)

    if not built_amb or not amb_wav.exists():
        # Копируем без изменений, если микшировать нечего
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_in), "-c", "copy", str(video_out)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return video_out

    # Сводим оригинальную дорожку (голос/видеозвук) и фоновую подложку
    filter_complex = (
        "[0:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[voice];"
        "[1:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[bg];"
        "[voice][bg]amix=inputs=2:duration=first:weights=1.0 0.85:dropout_transition=2[aout]"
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

    if res.returncode != 0 or not video_out.exists():
        print(f"[audio_mixer] amix fallback (copy original): {res.stderr[-300:]}")
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_in), "-c", "copy", str(video_out)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    return video_out
