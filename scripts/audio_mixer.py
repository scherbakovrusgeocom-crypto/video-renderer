import hashlib
import json
import math
import re
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


SFX_REPO_API = (
    "https://api.github.com/repos/Robj1925/free-sfx-library/git/trees/main?recursive=1"
)
SFX_RAW_BASE = "https://raw.githubusercontent.com/Robj1925/free-sfx-library/main/"

# Чёрный список тегов/токенов: убираем воющие, свистящие, сиренные, синтетику,
# хоррор, мультики, игры, животных/крики и прочие звуки, ломающие атмосферу.
SFX_BLACKLIST_TOKENS: Set[str] = {
    "siren", "sirens", "alarm", "alarms", "whistle", "whistling", "howl", "howling",
    "wail", "wailing", "scream", "screams", "screaming", "shriek", "yell", "groan",
    "laser", "sci-fi", "scifi", "space", "ufo", "horror", "spooky", "creepy", "ghost",
    "cartoon", "cartoons", "toon", "game", "gaming", "arcade", "8bit", "16bit", "chiptune",
    "synth", "synthesizer", "dubstep", "bass_drop", "riser", "whoosh_scifi",
    "robot", "alien", "thunder_clap", "explosion", "explosions", "gunshot", "gunshots",
    "shotgun", "cannon", "war", "battle", "bell", "bells", "ringtone", "phone",
    "horn", "horns", "airhorn", "honk", "applause", "cheer", "cheering", "laugh",
    "laughter", "giggle", "crying", "cry", "sob", "meow", "bark", "dog", "cat",
    "rooster", "crow", "bird_screech", "monkey", "pig", "cow", "sheep",
}

SFX_BLACKLIST_PHRASES: Tuple[str, ...] = (
    "air raid", "police siren", "fire alarm", "car alarm", "foghorn",
    "sci fi", "sci-fi", "sound effect", "weird sound", "strange noise",
    "high pitch", "high-pitch", "ear rape", "distorted",
)

SFX_CATEGORY_KEYWORDS: Dict[str, List[str]] = {
    "water": [
        "water", "lake", "river", "stream", "wave", "waves", "splash",
        "ripples", "pond", "shore", "lapping", "rain", "droplet", "drops",
        "brook", "creek", "ocean", "tide",
    ],
    "wind_nature": [
        "wind", "reed", "reeds", "grass", "forest", "woods", "leaves",
        "rustle", "breeze", "cricket", "crickets", "evening", "night",
        "nature", "field", "meadow", "branches", "twig",
    ],
    "vehicle_road": [
        "car", "engine", "ignition", "door", "road", "highway", "drive",
        "driving", "motor", "hum", "cabin", "asphalt", "tire", "tires",
    ],
    "tackle_gear": [
        "reel", "click", "line", "rod", "cast", "casting", "metal",
        "zipper", "buckle", "thermos", "cup", "lid", "handle", "hook",
        "lure", "tackle", "gear", "tool", "wrench",
    ],
    "footsteps": [
        "footstep", "footsteps", "walk", "walking", "steps", "gravel",
        "boots", "path", "dirt", "mud", "pier", "plank", "planks",
    ],
}

RU_CATEGORY_HINTS: Dict[str, List[str]] = {
    "water": [
        "озер", "вод", "реч", "волн", "поплавок", "окун", "щук", "судак",
        "клев", "клёв", "брызг", "дожд", "берег", "пирс", "лодк", "прибо",
    ],
    "wind_nature": [
        "камыш", "ветер", "лес", "вечер", "утро", "рассвет", "закат",
        "тишин", "ноч", "трав", "туман", "сверч", "поле", "куст",
    ],
    "vehicle_road": [
        "машин", "рул", "зажиган", "дорог", "километр", "ехал", "поехал",
        "салон", "мотор", "трасс", "двер",
    ],
    "tackle_gear": [
        "удоч", "спиннинг", "катушк", "леск", "заброс", "термос", "круж",
        "снаст", "крюч", "приманк", "блесн", "воблер", "ящик", "рюкзак",
    ],
    "footsteps": [
        "шел", "шёл", "вышел", "раздевалк", "троп", "подошв", "шаг", "сапог",
    ],
}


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


def is_blacklisted_sfx(path_or_name: str) -> bool:
    """Проверяет имя/путь файла SFX по чёрному списку нежелательных звуков."""
    low = (path_or_name or "").lower().replace("_", " ").replace("-", " ")
    if not low.strip():
        return True

    for phrase in SFX_BLACKLIST_PHRASES:
        if phrase in low:
            return True

    tokens = [t for t in re.split(r"[^a-z0-9а-яё]+", (path_or_name or "").lower()) if t]
    token_set = set(tokens)
    for bad in SFX_BLACKLIST_TOKENS:
        bad_clean = bad.replace("_", " ").replace("-", " ")
        if bad in token_set or bad_clean in low:
            return True

    return False


def is_audio_file_clean(audio_path: Path, max_dur_sec: float = 12.0) -> bool:
    """
    Дополнительная проверка аудиофайла перед подмешиванием:
    не пустой, разумная длительность и отсутствие чрезмерного клиппинга/шума.
    """
    if not audio_path.exists() or audio_path.stat().st_size < 400:
        return False
    dur = get_media_duration(audio_path)
    if dur < 0.15 or dur > max_dur_sec:
        return False

    proc = run_cmd(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(audio_path),
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        check=False,
    )
    stderr_txt = proc.stderr or ""
    m = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", stderr_txt)
    if m:
        try:
            max_db = float(m.group(1))
            if max_db > 1.5:
                return False
        except ValueError:
            pass
    return True


def detect_scene_sfx_categories(
    scene: Dict[str, Any],
    ambience_prompt: str = "",
) -> List[str]:
    """Определяет 1–2 подходящие смысловые категории SFX под сцену."""
    haystack = " ".join(
        [
            str(scene.get("role") or ""),
            str(scene.get("voiceover") or ""),
            str(scene.get("caption") or ""),
            str(scene.get("visual_prompt") or ""),
            ambience_prompt or "",
        ]
    ).lower()

    scores: Dict[str, int] = {cat: 0 for cat in SFX_CATEGORY_KEYWORDS}

    for cat, kws in SFX_CATEGORY_KEYWORDS.items():
        for kw in kws:
            if re.search(r"\b" + re.escape(kw) + r"\b", haystack):
                scores[cat] += 2
            elif kw in haystack:
                scores[cat] += 1

    for cat, stems in RU_CATEGORY_HINTS.items():
        for stem in stems:
            if stem in haystack:
                scores[cat] += 2

    ranked = sorted(
        [c for c, sc in scores.items() if sc > 0],
        key=lambda c: scores[c],
        reverse=True,
    )
    if not ranked:
        return ["water", "wind_nature"]
    return ranked[:2]


def fetch_sfx_catalog(cache_dir: Path) -> List[str]:
    """
    Загружает список аудиофайлов из Robj1925/free-sfx-library через GitHub API,
    сразу отфильтровывая чёрный список и кэшируя результат локально.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "sfx_clean_catalog.json"
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, list) and cached:
                filtered = [str(p) for p in cached if not is_blacklisted_sfx(str(p))]
                if filtered:
                    return filtered
        except Exception:
            pass

    audio_exts = (".mp3", ".wav", ".ogg", ".m4a", ".flac")
    clean_paths: List[str] = []

    try:
        req = urllib.request.Request(
            SFX_REPO_API,
            headers={"User-Agent": "SkladMuzhikaAudioMixer/2.0"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        tree = payload.get("tree") if isinstance(payload, dict) else []
        if isinstance(tree, list):
            for entry in tree:
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") != "blob":
                    continue
                p = str(entry.get("path") or "").strip()
                if not p or not p.lower().endswith(audio_exts):
                    continue
                if is_blacklisted_sfx(p):
                    continue
                clean_paths.append(p)
    except Exception as exc:
        log(f"Каталог SFX с GitHub недоступен ({exc}) — работаем на мягкой музыке и резерве.")

    if clean_paths:
        try:
            cache_file.write_text(
                json.dumps(clean_paths, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    return clean_paths


def download_sfx_file(repo_path: str, sfx_cache_dir: Path) -> Optional[Path]:
    """Скачивает и проверяет один чистый SFX-файл из репозитория в локальный кэш."""
    if is_blacklisted_sfx(repo_path):
        return None

    sfx_cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(repo_path.encode("utf-8")).hexdigest()[:12]
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(repo_path).name)
    local_path = sfx_cache_dir / f"{digest}_{safe_name}"

    if local_path.exists() and local_path.stat().st_size > 400:
        if is_audio_file_clean(local_path):
            return local_path
        local_path.unlink(missing_ok=True)

    raw_url = SFX_RAW_BASE + urllib.parse.quote(repo_path)
    try:
        req = urllib.request.Request(
            raw_url,
            headers={"User-Agent": "SkladMuzhikaAudioMixer/2.0"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = resp.read()
        if len(data) < 400:
            return None
        local_path.write_bytes(data)
        if not is_audio_file_clean(local_path):
            local_path.unlink(missing_ok=True)
            return None
        return local_path
    except Exception:
        local_path.unlink(missing_ok=True)
        return None


def pick_best_sfx_for_categories(
    categories: List[str],
    catalog: List[str],
    sfx_cache_dir: Path,
    used_repo_paths: Set[str],
) -> Optional[Path]:
    """Выбирает наиболее подходящий по смыслу чистый SFX без повторов."""
    if not catalog:
        return None

    scored: List[Tuple[int, str]] = []
    for repo_path in catalog:
        if is_blacklisted_sfx(repo_path):
            continue
        low = repo_path.lower()
        score = 0
        for idx, cat in enumerate(categories):
            weight = 3 if idx == 0 else 1
            for kw in SFX_CATEGORY_KEYWORDS.get(cat, []):
                if re.search(r"\b" + re.escape(kw) + r"\b", low):
                    score += weight * 2
                elif kw in low:
                    score += weight
        if score > 0:
            if repo_path in used_repo_paths:
                score -= 3
            scored.append((score, repo_path))

    scored.sort(key=lambda item: item[0], reverse=True)
    for _, repo_path in scored[:10]:
        downloaded = download_sfx_file(repo_path, sfx_cache_dir)
        if downloaded is not None:
            used_repo_paths.add(repo_path)
            return downloaded
    return None


def build_music_bed(
    total_duration: float,
    music_mood: str,
    out_wav: Path,
    custom_music_path: Optional[Path] = None,
) -> Path:
    """
    Формирует мягкую музыкальную подложку нужной длительности:
    либо из пользовательского файла (с циклом и фейдами), либо тёплый низкий аккорд.
    """
    dur = max(1.0, float(total_duration))
    fade_out_st = max(0.0, dur - 1.2)

    if custom_music_path and custom_music_path.exists() and is_audio_file_clean(custom_music_path, max_dur_sec=3600.0):
        run_cmd(
            [
                "ffmpeg",
                "-y",
                "-stream_loop",
                "-1",
                "-i",
                str(custom_music_path),
                "-af",
                (
                    "aresample=44100,aformat=sample_fmts=s16:channel_layouts=mono,"
                    "volume=0.14,"
                    f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out_st:.3f}:d=1.2"
                ),
                "-t",
                f"{dur:.3f}",
                str(out_wav),
            ],
            check=True,
        )
        return out_wav

    mood = (music_mood or "calm").strip().lower()
    if any(token in mood for token in ("energetic", "upbeat", "drive", "review", "обзор")):
        f1, f2, f3, vol = 110.0, 164.81, 220.0, 0.042
    else:
        f1, f2, f3, vol = 98.0, 146.83, 196.0, 0.036

    filter_complex = (
        f"sine=frequency={f1}:sample_rate=44100:duration={dur:.3f}[a1];"
        f"sine=frequency={f2}:sample_rate=44100:duration={dur:.3f}[a2];"
        f"sine=frequency={f3}:sample_rate=44100:duration={dur:.3f}[a3];"
        "[a1][a2][a3]amix=inputs=3:weights='0.5 0.35 0.25':normalize=0,"
        "lowpass=f=400,"
        f"volume={vol},"
        f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out_st:.3f}:d=1.2,"
        "aformat=sample_fmts=s16:channel_layouts=mono[out]"
    )
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-filter_complex",
            filter_complex,
            "-map",
            "[out]",
            "-t",
            f"{dur:.3f}",
            str(out_wav),
        ],
        check=True,
    )
    return out_wav


def mix_voice_music_and_sfx(
    voice_wav: Path,
    scenes: List[Dict[str, Any]],
    scene_durations: List[float],
    ambience_prompt: str = "",
    music_mood: str = "calm",
    work_dir: Path = Path("work"),
    custom_music_path: Optional[Path] = None,
) -> Path:
    """
    Сводит дорожку голоса + фоновую музыку + точечные чистые SFX с чёрным списком
    и приглушением фона (sidechaincompress) под речью.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    voice_dur = get_media_duration(voice_wav)
    scenes_dur = sum(max(0.0, float(d)) for d in scene_durations)
    total_dur = max(1.0, voice_dur, scenes_dur)

    sfx_cache_dir = work_dir / "sfx_cache"
    catalog = fetch_sfx_catalog(sfx_cache_dir)
    used_repo_paths: Set[str] = set()

    placed_sfx: List[Tuple[float, float, Path]] = []
    cursor = 0.0
    for idx, sc in enumerate(scenes):
        dur = float(scene_durations[idx]) if idx < len(scene_durations) else 5.0
        role = str(sc.get("role") or "").strip().lower()
        if idx % 2 == 0 or role in ("hook", "climax"):
            cats = detect_scene_sfx_categories(sc, ambience_prompt=ambience_prompt)
            sfx_file = pick_best_sfx_for_categories(
                categories=cats,
                catalog=catalog,
                sfx_cache_dir=sfx_cache_dir,
                used_repo_paths=used_repo_paths,
            )
            if sfx_file is not None:
                src_dur = get_media_duration(sfx_file)
                clip_dur = min(2.2, max(0.65, src_dur if src_dur > 0 else 1.2))
                offset = cursor + min(0.35, max(0.0, dur - clip_dur - 0.15))
                placed_sfx.append((offset, clip_dur, sfx_file))
        cursor += dur

    music_wav = work_dir / "music_bed.wav"
    build_music_bed(
        total_duration=total_dur,
        music_mood=music_mood,
        out_wav=music_wav,
        custom_music_path=custom_music_path,
    )

    sfx_bed_wav = work_dir / "sfx_bed.wav"
    if placed_sfx:
        inputs_cmd: List[str] = []
        filter_lines: List[str] = []
        labels: List[str] = []
        for i, (offset, clip_dur, s_path) in enumerate(placed_sfx):
            inputs_cmd.extend(["-i", str(s_path)])
            delay_ms = int(round(max(0.0, offset) * 1000))
            fade_out_st = max(0.05, clip_dur - 0.25)
            lbl = f"sfx{i}"
            filter_lines.append(
                f"[{i}:a]atrim=0:{clip_dur:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.15,afade=t=out:st={fade_out_st:.3f}:d=0.25,"
                f"lowpass=f=3200,volume=0.13,adelay={delay_ms}|{delay_ms},"
                f"aresample=44100,aformat=sample_fmts=s16:channel_layouts=mono[{lbl}]"
            )
            labels.append(f"[{lbl}]")

        joined = "".join(labels)
        filter_lines.append(
            f"{joined}amix=inputs={len(labels)}:normalize=0,"
            f"apad=whole_dur={total_dur:.3f},atrim=0:{total_dur:.3f}[sfx_out]"
        )
        run_cmd(
            [
                "ffmpeg",
                "-y",
                *inputs_cmd,
                "-filter_complex",
                ";".join(filter_lines),
                "-map",
                "[sfx_out]",
                str(sfx_bed_wav),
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
                f"anullsrc=r=44100:cl=mono:d={total_dur:.3f}",
                "-t",
                f"{total_dur:.3f}",
                str(sfx_bed_wav),
            ],
            check=True,
        )

    final_mix_wav = work_dir / "final_mix.wav"
    mix_filter = (
        "[0:a]aresample=44100,aformat=sample_fmts=s16:channel_layouts=mono,volume=1.15[voice];"
        "[1:a]aresample=44100,aformat=sample_fmts=s16:channel_layouts=mono[music];"
        "[2:a]aresample=44100,aformat=sample_fmts=s16:channel_layouts=mono[sfx];"
        "[music][sfx]amix=inputs=2:weights='1.0 0.85':normalize=0[bg];"
        "[bg][voice]sidechaincompress=threshold=0.04:ratio=6:attack=25:release=220:makeup=1[bg_ducked];"
        "[voice][bg_ducked]amix=inputs=2:weights='1.0 1.0':normalize=0,alimiter=limit=0.92[master]"
    )
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(voice_wav),
            "-i",
            str(music_wav),
            "-i",
            str(sfx_bed_wav),
            "-filter_complex",
            mix_filter,
            "-map",
            "[master]",
            "-t",
            f"{total_dur:.3f}",
            str(final_mix_wav),
        ],
        check=True,
    )
    return final_mix_wav