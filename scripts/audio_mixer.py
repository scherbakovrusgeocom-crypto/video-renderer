import json
import logging
import os
import random
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("audio_mixer")

DEFAULT_SFX_REPO = "Robj1925/free-sfx-library"
AUDIO_EXTS = (".mp3", ".wav", ".ogg", ".m4a")

# Сюда при желании можно дописать свои прямые raw-ссылки на музыку по настроению
EXTRA_MUSIC_URLS: Dict[str, List[str]] = {
    "calm": [],
    "tension": [],
    "upbeat": [],
    "tech": [],
}

# Сюда при желании можно дописать свои прямые raw-ссылки на короткие SFX
EXTRA_SFX_URLS: List[str] = []


def _parse_github_repo_slug(repo_or_url: str) -> str:
    val = (repo_or_url or "").strip()
    if not val:
        return DEFAULT_SFX_REPO
    m = re.search(r"github\.com/([^/\s]+/[^/\s#?]+)", val)
    if m:
        slug = m.group(1)
        if slug.endswith(".git"):
            slug = slug[:-4]
        return slug.strip("/")
    return val.strip("/")


def _get_duration(path: str) -> float:
    if not path or not os.path.exists(path):
        return 0.0
    try:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode == 0 and res.stdout.strip():
            return max(0.5, float(res.stdout.strip()))
    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", path, exc)
    return 0.0


def _http_get_bytes(url: str, timeout: int = 20) -> Optional[bytes]:
    if not url or not url.startswith(("http://", "https://")):
        return None
    headers = {"User-Agent": "Mozilla/5.0 (compatible; VideoRenderer/1.0)"}
    gh_token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if "api.github.com" in url and gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
        headers["Accept"] = "application/vnd.github+json"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            if data and len(data) > 200:
                return data
    except Exception as exc:
        logger.warning("HTTP GET failed for %s: %s", url, exc)
    return None


def _fetch_repo_audio_urls(work_dir: Path) -> List[str]:
    """Получает список raw-ссылок на аудиофайлы из репозитория Robj1925/free-sfx-library с кешированием."""
    cache_file = work_dir / "cache_audio" / "repo_sfx_index.json"
    if cache_file.exists() and cache_file.stat().st_size > 20:
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, list) and cached:
                return [str(u) for u in cached if isinstance(u, str)]
        except Exception:
            pass

    repo_env = os.getenv("FREE_SFX_REPO") or os.getenv("SFX_REPO_URL") or DEFAULT_SFX_REPO
    slug = _parse_github_repo_slug(repo_env)
    urls: List[str] = []

    for branch in ("main", "master"):
        api_url = f"https://api.github.com/repos/{slug}/git/trees/{branch}?recursive=1"
        raw_bytes = _http_get_bytes(api_url, timeout=25)
        if not raw_bytes:
            continue
        try:
            payload = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
            tree = payload.get("tree") or []
            for item in tree:
                if not isinstance(item, dict) or item.get("type") != "blob":
                    continue
                path_str = str(item.get("path") or "")
                low = path_str.lower()
                if low.endswith(AUDIO_EXTS):
                    encoded_path = "/".join(
                        urllib.request.quote(part, safe="") for part in path_str.split("/")
                    )
                    urls.append(f"https://raw.githubusercontent.com/{slug}/{branch}/{encoded_path}")
            if urls:
                break
        except Exception as exc:
            logger.warning("Failed parsing repo tree for %s (%s): %s", slug, branch, exc)

    if urls:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(urls[:2500]), encoding="utf-8")
        except Exception:
            pass
    return urls


def _download_cached(url: str, dest_base: Path) -> Optional[Path]:
    if not url or not url.startswith(("http://", "https://")):
        return None
    ext = Path(url.split("?")[0]).suffix.lower()
    if ext not in AUDIO_EXTS:
        ext = ".mp3"
    dest = dest_base.with_suffix(ext)
    if dest.exists() and dest.stat().st_size > 500:
        return dest
    data = _http_get_bytes(url, timeout=25)
    if not data or len(data) <= 500:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


def _pick_mood_key(mood_or_mode: str) -> str:
    val = (mood_or_mode or "").strip().lower()
    if any(k in val for k in ("tension", "story", "cinema", "mystery", "dark")):
        return "tension"
    if any(k in val for k in ("upbeat", "promo", "humor", "energetic", "action")):
        return "upbeat"
    if any(k in val for k in ("tech", "info", "drive", "modern")):
        return "tech"
    return "calm"


def _keywords_for_mood_and_prompts(mood_or_mode: str, sfx_prompts: Optional[List[str]]) -> List[str]:
    key = _pick_mood_key(mood_or_mode)
    mood_words: Dict[str, List[str]] = {
        "calm": ["ambient", "water", "river", "wind", "nature", "calm", "soft", "rain", "forest"],
        "tension": ["dark", "wind", "low", "deep", "ambience", "drone", "suspense", "storm"],
        "upbeat": ["whoosh", "swipe", "riser", "hit", "pop", "click", "energy", "fast"],
        "tech": ["click", "beep", "whoosh", "clean", "modern", "ui", "pulse"],
    }
    words = list(mood_words.get(key) or mood_words["calm"])
    for pr in (sfx_prompts or []):
        for tok in re.findall(r"[a-zA-Z]{3,}", str(pr or "").lower()):
            if tok not in words:
                words.append(tok)
    return words


def _rank_urls_by_keywords(urls: List[str], keywords: List[str]) -> List[str]:
    if not urls:
        return []
    scored: List[Tuple[int, str]] = []
    for u in urls:
        low = u.lower()
        score = sum(1 for kw in keywords if kw in low)
        if score > 0:
            scored.append((score, u))
    if not scored:
        return list(urls)
    scored.sort(key=lambda pair: (-pair[0], random.random()))
    return [u for _, u in scored[:30]]


def _resolve_music_track(
    music_path: Optional[str],
    mood_or_mode: str,
    sfx_prompts: Optional[List[str]],
    work_dir: Path,
) -> Optional[Path]:
    if music_path and os.path.exists(music_path) and os.path.getsize(music_path) > 500:
        return Path(music_path)

    env_music = (os.getenv("BG_MUSIC_PATH") or "").strip()
    if env_music and os.path.exists(env_music) and os.path.getsize(env_music) > 500:
        return Path(env_music)

    key = _pick_mood_key(mood_or_mode)
    extra = list(EXTRA_MUSIC_URLS.get(key) or [])
    if extra:
        dl = _download_cached(random.choice(extra), work_dir / "cache_audio" / f"extra_music_{key}")
        if dl:
            return dl

    repo_urls = _fetch_repo_audio_urls(work_dir)
    if repo_urls:
        kw = _keywords_for_mood_and_prompts(mood_or_mode, sfx_prompts)
        ranked = _rank_urls_by_keywords(repo_urls, kw)
        for cand in random.sample(ranked, min(len(ranked), 4)):
            dl = _download_cached(cand, work_dir / "cache_audio" / f"repo_bed_{key}")
            if dl:
                return dl
    return None


def _resolve_sfx_files(
    sfx_prompts: Optional[List[str]],
    mood_or_mode: str,
    work_dir: Path,
) -> List[Path]:
    result: List[Path] = []
    prompts = [p for p in (sfx_prompts or []) if str(p or "").strip()]
    wanted = max(1, min(len(prompts), 3)) if prompts else 1

    if EXTRA_SFX_URLS:
        for idx, u in enumerate(random.sample(EXTRA_SFX_URLS, min(len(EXTRA_SFX_URLS), wanted))):
            dl = _download_cached(u, work_dir / "cache_audio" / f"extra_sfx_{idx + 1}")
            if dl:
                result.append(dl)
        if result:
            return result

    repo_urls = _fetch_repo_audio_urls(work_dir)
    if not repo_urls:
        return result

    kw = _keywords_for_mood_and_prompts(mood_or_mode, prompts)
    ranked = _rank_urls_by_keywords(repo_urls, kw)
    pool = ranked if ranked else repo_urls
    for idx, cand in enumerate(random.sample(pool, min(len(pool), wanted))):
        dl = _download_cached(cand, work_dir / "cache_audio" / f"repo_sfx_{idx + 1}")
        if dl:
            result.append(dl)
    return result


def _generate_ambient_bed(out_path: Path, duration_sec: float, mood_or_mode: str = "promo_link") -> str:
    """Мягкая резервная подложка через FFmpeg без резких частот."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur = max(1.0, duration_sec)
    fade_out_start = max(0.0, dur - 1.5)
    freq = 110 if _pick_mood_key(mood_or_mode) == "tension" else 130

    filter_chain = (
        f"sine=frequency={freq}:duration={dur:.2f},"
        f"lowpass=f=320,"
        f"volume=0.05,"
        f"afade=t=in:st=0:d=1.0,"
        f"afade=t=out:st={fade_out_start:.2f}:d=1.5"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        filter_chain,
        "-ar",
        "44100",
        "-ac",
        "2",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(out_path),
    ]
    subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return str(out_path)


def mix_voice_and_music(
    voice_path: str,
    out_path: str,
    music_path: Optional[str] = None,
    music_volume: float = 0.16,
    sfx_prompts: Optional[List[str]] = None,
    mode: str = "promo_link",
    music_mood: str = "",
) -> str:
    """
    Сводит голос диктора с музыкой/атмосферой и короткими SFX из бесплатного репозитория,
    добавляет плавные fade-in/fade-out и приглушает фон под речью.
    """
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    if not voice_path or not os.path.exists(voice_path):
        return str(out_file)

    voice_dur = max(1.0, _get_duration(voice_path))
    work_dir = out_file.parent
    mood_source = music_mood or os.getenv("MUSIC_MOOD") or mode
    vol = max(0.02, min(float(music_volume), 0.6))
    fade_out_start = max(0.0, voice_dur - 1.5)

    bed_file = _resolve_music_track(music_path, mood_source, sfx_prompts, work_dir)
    if bed_file:
        bed_input = str(bed_file)
        bed_vol = vol
    else:
        fallback_bed = out_file.with_name(out_file.stem + "_bed.m4a")
        bed_input = _generate_ambient_bed(fallback_bed, voice_dur, mood_or_mode=mood_source)
        bed_vol = max(0.08, vol * 0.75)

    sfx_files = _resolve_sfx_files(sfx_prompts, mood_source, work_dir)

    inputs = ["-i", voice_path, "-i", bed_input]
    filter_parts = [
        "[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,volume=1.15[voice];",
        (
            f"[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            f"aloop=loop=-1:size=2147483647,atrim=0:{voice_dur:.2f},"
            f"afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_start:.2f}:d=1.5,"
            f"volume={bed_vol:.3f}[bg_raw];"
        ),
        "[bg_raw][voice]sidechaincompress=threshold=0.04:ratio=6:attack=30:release=250:level_sc=1[bg_ducked];",
    ]

    cur_bg_label = "[bg_ducked]"
    if sfx_files:
        step = voice_dur / (len(sfx_files) + 1)
        for idx, sfx_p in enumerate(sfx_files):
            inp_idx = 2 + idx
            inputs.extend(["-i", str(sfx_p)])
            delay_ms = int(max(300.0, (idx + 0.5) * step * 1000.0))
            sfx_lbl = f"[sfx{idx}]"
            next_lbl = f"[bg_sfx{idx}]"
            filter_parts.append(
                f"[{inp_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
                f"volume=0.14,adelay={delay_ms}|{delay_ms}{sfx_lbl};"
            )
            filter_parts.append(
                f"{cur_bg_label}{sfx_lbl}amix=inputs=2:duration=first:dropout_transition=1{next_lbl};"
            )
            cur_bg_label = next_lbl

    filter_parts.append(
        f"[voice]{cur_bg_label}amix=inputs=2:duration=first:dropout_transition=2,"
        f"alimiter=limit=0.95[outa]"
    )

    cmd = [
        "ffmpeg",
        "-y",
        *inputs,
        "-filter_complex",
        "".join(filter_parts),
        "-map",
        "[outa]",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-t",
        f"{voice_dur:.2f}",
        str(out_file),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if res.returncode == 0 and out_file.exists() and out_file.stat().st_size > 500:
        return str(out_file)

    logger.warning("Audio mix fallback to voice only. stderr: %s", (res.stderr or "")[-300:])
    cmd_plain = [
        "ffmpeg",
        "-y",
        "-i",
        voice_path,
        "-ar",
        "44100",
        "-ac",
        "2",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        str(out_file),
    ]
    res_plain = subprocess.run(cmd_plain, capture_output=True, text=True, timeout=60)
    if res_plain.returncode == 0 and out_file.exists() and out_file.stat().st_size > 500:
        return str(out_file)

    shutil.copy2(voice_path, out_file)
    return str(out_file)
