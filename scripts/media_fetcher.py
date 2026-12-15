import base64
import hashlib
import json
import math
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 24

RANVIK_BASE_URL = os.getenv("RANVIK_BASE_URL", "https://api.ranvik.ru/v1").rstrip("/")
RANVIK_MODEL = os.getenv("RANVIK_VIDEO_MODEL", "prunaai-p-video-0")
MAX_PRUNA_VIDEO_SCENES = int(os.getenv("PRUNA_VIDEO_SCENES", "2"))
PRUNA_RESOLUTION = os.getenv("PRUNA_RESOLUTION", "720p")
PRUNA_DRAFT = os.getenv("PRUNA_DRAFT", "true").lower() in ("1", "true", "yes", "on")
PRUNA_POLL_INTERVAL_SEC = float(os.getenv("PRUNA_POLL_INTERVAL_SEC", "4.0"))
PRUNA_MAX_WAIT_SEC = float(os.getenv("PRUNA_MAX_WAIT_SEC", "180.0"))

ANTI_ARTIFACT_SUFFIX = (
    "photorealistic live-action photography, natural lighting, genuine textures, "
    "uncluttered composition, no text, no subtitles, no captions, no watermark, "
    "no logo, no anime, no cartoon, no 3d render, no distorted limbs, no empty solid background"
)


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


def is_valid_image_file(img_path: Path) -> bool:
    if not img_path.exists() or img_path.stat().st_size < 400:
        return False
    proc = run_cmd(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(img_path),
        ],
        check=False,
    )
    out = (proc.stdout or "").strip()
    m = re.match(r"^(\d+)x(\d+)$", out)
    if not m:
        return False
    w, h = int(m.group(1)), int(m.group(2))
    return w >= 64 and h >= 64


def is_valid_video_file(vid_path: Path) -> bool:
    if not vid_path.exists() or vid_path.stat().st_size < 1000:
        return False
    dur = get_media_duration(vid_path)
    if dur < 0.4:
        return False
    proc = run_cmd(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(vid_path),
        ],
        check=False,
    )
    out = (proc.stdout or "").strip()
    m = re.match(r"^(\d+)x(\d+)$", out)
    if not m:
        return False
    w, h = int(m.group(1)), int(m.group(2))
    return w >= 128 and h >= 128


def is_frame_flat_or_empty(media_path: Path) -> bool:
    """
    Проверяет кадр/клип через signalstats: если кадр почти однотонный/пустой
    (крайне низкая цветовая/яркостная вариативность), возвращает True.
    """
    if not media_path.exists() or media_path.stat().st_size == 0:
        return True
    proc = run_cmd(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(media_path),
            "-frames:v",
            "1",
            "-vf",
            "signalstats,metadata=print:file=-",
            "-f",
            "null",
            "-",
        ],
        check=False,
    )
    txt = (proc.stdout or "") + "\n" + (proc.stderr or "")
    m_sat = re.search(r"lavfi\.signalstats\.SATAVG=([0-9.]+)", txt)
    m_ydif = re.search(r"lavfi\.signalstats\.YDIF=([0-9.]+)", txt)
    try:
        sat_avg = float(m_sat.group(1)) if m_sat else 50.0
        ydif = float(m_ydif.group(1)) if m_ydif else 10.0
        if sat_avg < 1.2 and ydif < 0.8:
            return True
    except ValueError:
        pass
    return False


def build_safe_visual_prompt(
    scene: Dict[str, Any],
    visual_anchor: str = "",
    subject_lock: str = "",
) -> str:
    """Формирует чистый реалистичный промпт без артефактов, текста и посторонних тем."""
    vp = str(scene.get("visual_prompt") or scene.get("prompt") or "").strip()
    if not vp:
        vo = str(scene.get("voiceover") or scene.get("caption") or "").strip()
        vp = visual_anchor or f"Realistic outdoor fishing scene, {vo}"

    parts: List[str] = [vp]
    if visual_anchor and visual_anchor.lower() not in vp.lower():
        parts.append(visual_anchor)
    if subject_lock and subject_lock.lower() not in vp.lower():
        parts.append(f"Consistent main subject: {subject_lock}")
    parts.append(ANTI_ARTIFACT_SUFFIX)

    prompt = ", ".join(p.strip() for p in parts if p and p.strip())
    if len(prompt) > 1950:
        prompt = prompt[:1947] + "..."
    return prompt


def create_textured_fallback_image(
    scene: Dict[str, Any],
    out_img: Path,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> Path:
    """
    Создаёт реалистичный градиентно-фактурный кадр (никогда не однотонный прямоугольник)
    на случай отсутствия исходного фото или сетевого сбоя.
    """
    out_img.parent.mkdir(parents=True, exist_ok=True)
    role = str(scene.get("role") or "development").strip().lower()
    if role in ("hook", "climax"):
        top_c, bot_c = "0x1c2e3a", "0x0d171f"
    elif role in ("pause", "resolution"):
        top_c, bot_c = "0x152232", "0x080f17"
    else:
        top_c, bot_c = "0x24332b", "0x101814"

    vf = (
        f"color=c={top_c}:s={width}x{height}:r=1[top];"
        f"color=c={bot_c}:s={width}x{height}:r=1[bot];"
        "geq=r='128+24*sin(X/85)*cos(Y/115)':g='128+20*cos(X/105+Y/90)':b='128+26*sin(Y/135)'[tex];"
        "[top][bot]blend=all_expr='A*(Y/H)+B*(1-(Y/H))'[grad];"
        "[grad][tex]blend=all_mode=overlay:all_opacity=0.24,format=yuv420p"
    )
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-filter_complex",
            vf,
            "-frames:v",
            "1",
            str(out_img),
        ],
        check=True,
    )
    return out_img


def prepare_source_image(
    scene: Dict[str, Any],
    work_dir: Path,
    pool_images: List[Path],
    default_source_image: Optional[str] = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> Path:
    """
    Готовит базовый кадр под сцену:
    - берёт source_image сцены или default_source_image (локальный файл или URL);
    - либо подхватывает проверенный кадр из пула сцен;
    - либо строит текстурный градиентный резерв;
    - кадрирует с лёгким кропом (1.06x) без полей и краевых водяных знаков.
    """
    sc_num = int(scene.get("scene_number") or 1)
    images_dir = work_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    out_img = images_dir / f"scene_{sc_num:02d}_base.png"

    raw_src = scene.get("source_image") or scene.get("image_path") or scene.get("image_url") or default_source_image
    chosen_src: Optional[Path] = None

    if isinstance(raw_src, str) and raw_src.strip():
        s = raw_src.strip()
        local_p = Path(s)
        if local_p.exists() and local_p.is_file() and is_valid_image_file(local_p):
            chosen_src = local_p
        elif s.startswith("http://") or s.startswith("https://"):
            digest = hashlib.sha256(s.encode("utf-8")).hexdigest()[:10]
            ext = Path(urllib.parse.urlparse(s).path).suffix.lower() or ".jpg"
            dl_path = images_dir / f"src_{sc_num:02d}_{digest}{ext}"
            try:
                req = urllib.request.Request(
                    s,
                    headers={"User-Agent": "SkladMuzhikaMediaFetcher/3.0"},
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    dl_path.write_bytes(resp.read())
                if is_valid_image_file(dl_path):
                    chosen_src = dl_path
                else:
                    dl_path.unlink(missing_ok=True)
            except Exception as exc:
                log(f"Не удалось загрузить фото по URL для сцены {sc_num}: {exc}")
                dl_path.unlink(missing_ok=True)

    if chosen_src is None and pool_images:
        for offset in range(len(pool_images)):
            cand = pool_images[(sc_num - 1 + offset) % len(pool_images)]
            if is_valid_image_file(cand):
                chosen_src = cand
                break

    if chosen_src is None:
        fb_raw = images_dir / f"fallback_{sc_num:02d}.png"
        chosen_src = create_textured_fallback_image(scene, fb_raw, width=width, height=height)

    crop_w = int(round(width * 1.06))
    crop_h = int(round(height * 1.06))
    vf = (
        f"scale={crop_w}:{crop_h}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},"
        "format=yuv420p"
    )
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(chosen_src),
            "-vf",
            vf,
            "-frames:v",
            "1",
            str(out_img),
        ],
        check=True,
    )

    if is_frame_flat_or_empty(out_img):
        fb_raw = images_dir / f"fallback_clean_{sc_num:02d}.png"
        create_textured_fallback_image(scene, fb_raw, width=width, height=height)
        run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(fb_raw),
                "-vf",
                vf,
                "-frames:v",
                "1",
                str(out_img),
            ],
            check=True,
        )

    return out_img


def file_to_data_uri(img_path: Path) -> str:
    ext = img_path.suffix.lower()
    mime = "image/png" if ext == ".png" else "image/jpeg"
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def animate_photo_with_pruna(
    scene: Dict[str, Any],
    base_img: Path,
    duration_sec: float,
    out_mp4: Path,
    api_key: str,
    visual_anchor: str = "",
    subject_lock: str = "",
    resolution: str = PRUNA_RESOLUTION,
    draft: bool = PRUNA_DRAFT,
    fps: int = DEFAULT_FPS,
    base_url: str = RANVIK_BASE_URL,
    model: str = RANVIK_MODEL,
    poll_interval_sec: float = PRUNA_POLL_INTERVAL_SEC,
    max_wait_sec: float = PRUNA_MAX_WAIT_SEC,
) -> bool:
    """
    Оживляет фото через Ranvik API (модель prunaai-p-video-0, image-to-video
    через inputs.frameImages, settings.audio=False) с кэшированием по хэшу запроса.
    """
    if not api_key or not api_key.strip():
        return False

    dur_int = max(1, min(10, int(round(float(duration_sec)))))
    res_preset = resolution if resolution in ("720p", "1080p") else "720p"
    fps_val = 48 if int(fps) == 48 else 24
    prompt = build_safe_visual_prompt(scene, visual_anchor=visual_anchor, subject_lock=subject_lock)

    img_sha = hashlib.sha256(base_img.read_bytes()).hexdigest()[:16]
    cache_key = hashlib.sha256(
        f"{model}|{res_preset}|{dur_int}|{fps_val}|{draft}|{prompt}|{img_sha}".encode("utf-8")
    ).hexdigest()[:16]

    cache_dir = out_mp4.parent / "pruna_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_mp4 = cache_dir / f"{cache_key}.mp4"

    if is_valid_video_file(cached_mp4):
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(cached_mp4.read_bytes())
        log(f"Использован кэш {model} для сцены {scene.get('scene_number')}: {cached_mp4.name}")
        return True

    data_uri = file_to_data_uri(base_img)
    body = {
        "model": model,
        "positivePrompt": prompt,
        "resolution": res_preset,
        "duration": dur_int,
        "fps": fps_val,
        "numberResults": 1,
        "outputFormat": "MP4",
        "outputQuality": 92,
        "inputs": {
            "frameImages": [data_uri],
        },
        "settings": {
            "audio": False,
            "draft": bool(draft),
            "promptUpsampling": True,
        },
        "safety": {
            "checkContent": False,
            "mode": "none",
        },
    }

    create_url = f"{base_url.rstrip('/')}/videos/generations"
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
        "User-Agent": "SkladMuzhikaMediaFetcher/3.0",
    }

    try:
        req = urllib.request.Request(
            create_url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        log(f"Ranvik POST ошибка (сцена {scene.get('scene_number')}): {exc}")
        return False

    task_id = resp_data.get("id") or (resp_data.get("data") or {}).get("id")
    if not task_id:
        log(f"Ranvik не вернул task_id (сцена {scene.get('scene_number')}): {resp_data}")
        return False

    log(
        f"Ranvik задача {task_id} запущена (сцена {scene.get('scene_number')}, "
        f"{dur_int}с, {res_preset}, draft={bool(draft)})."
    )

    poll_url = f"{base_url.rstrip('/')}/tasks/{urllib.parse.quote(str(task_id))}"
    deadline = time.monotonic() + float(max_wait_sec)
    video_url: Optional[str] = None

    while time.monotonic() < deadline:
        time.sleep(max(1.0, float(poll_interval_sec)))
        try:
            g_req = urllib.request.Request(poll_url, headers=headers, method="GET")
            with urllib.request.urlopen(g_req, timeout=20) as g_resp:
                st_data = json.loads(g_resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            log(f"Ошибка опроса задачи {task_id}: {exc}")
            continue

        status = str(st_data.get("status") or "").strip().lower()
        if status in ("completed", "succeeded", "success"):
            items = st_data.get("data") or st_data.get("output") or []
            if isinstance(items, dict):
                items = [items]
            if isinstance(items, list) and items:
                first = items[0]
                if isinstance(first, dict):
                    video_url = first.get("url") or first.get("video_url")
                elif isinstance(first, str):
                    video_url = first
            break
        if status in ("failed", "canceled", "cancelled", "error"):
            log(f"Задача {task_id} завершилась со статусом {status}: {st_data.get('error')}")
            return False

    if not video_url:
        log(f"Задача {task_id} не завершилась за {max_wait_sec:.0f}с или не вернула URL.")
        return False

    try:
        dl_req = urllib.request.Request(
            video_url,
            headers={"User-Agent": "SkladMuzhikaMediaFetcher/3.0"},
        )
        with urllib.request.urlopen(dl_req, timeout=45) as d_resp:
            data = d_resp.read()
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(data)
        if not is_valid_video_file(out_mp4):
            out_mp4.unlink(missing_ok=True)
            return False
        cached_mp4.write_bytes(data)
        return True
    except Exception as exc:
        log(f"Ошибка скачивания видео для сцены {scene.get('scene_number')}: {exc}")
        out_mp4.unlink(missing_ok=True)
        return False


def render_motion_photo_clip(
    base_img: Path,
    duration_sec: float,
    scene_idx: int,
    out_mp4: Path,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
) -> Path:
    """Создаёт плавный клип из фото с живым движением камеры (без статичного зависания)."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    dur = max(1.0, float(duration_sec))
    frames = max(int(fps), int(round(dur * fps)))

    if scene_idx % 2 == 0:
        z_expr = f"1.0+0.08*(on/{max(1, frames)})"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    else:
        z_expr = "1.06"
        x_expr = f"(iw-iw/zoom)*(0.5+0.25*sin(2*PI*on/{max(1, frames)}))"
        y_expr = f"(ih-ih/zoom)*(0.5+0.20*cos(2*PI*on/{max(1, frames)}))"

    up_w = width * 2
    up_h = height * 2
    vf = (
        f"scale={up_w}:{up_h}:force_original_aspect_ratio=increase,"
        f"crop={up_w}:{up_h},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={width}x{height}:fps={fps},"
        "format=yuv420p"
    )
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-loop",
            "1",
            "-i",
            str(base_img),
            "-vf",
            vf,
            "-t",
            f"{dur:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(out_mp4),
        ],
        check=True,
    )
    return out_mp4


def normalize_animated_clip(
    raw_video: Path,
    target_dur: float,
    out_mp4: Path,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
) -> Path:
    """Нормализует видеоклип (включая ответ prunaai-p-video-0) под 1080x1920 @ 24fps."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    dur = max(1.0, float(target_dur))
    src_dur = get_media_duration(raw_video)
    extra_args: List[str] = []
    if 0.1 < src_dur < dur:
        extra_args = ["-stream_loop", "-1"]

    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},"
        f"fps={fps},format=yuv420p"
    )
    run_cmd(
        [
            "ffmpeg",
            "-y",
            *extra_args,
            "-i",
            str(raw_video),
            "-vf",
            vf,
            "-t",
            f"{dur:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(out_mp4),
        ],
        check=True,
    )
    return out_mp4


def fetch_scene_clips(
    scenes: List[Dict[str, Any]],
    scene_durations: List[float],
    work_dir: Path,
    api_key: str = "",
    visual_anchor: str = "",
    subject_lock: str = "",
    default_source_image: Optional[str] = None,
    max_video_scenes: int = MAX_PRUNA_VIDEO_SCENES,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
) -> Tuple[List[Path], int]:
    """
    Подготавливает визуальные клипы для всех сцен:
    оживляет через prunaai-p-video-0 до max_video_scenes сцен с media_type=="video",
    остальные сцены ведёт плавным движением фото с защитой от пустых кадров.
    Возвращает (список_клипов, сколько_сцен_оживлено_через_pruna).
    """
    clips_dir = work_dir / "scene_clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    pool_images: List[Path] = []
    clips: List[Path] = []
    pruna_used = 0
    limit = max(0, int(max_video_scenes))

    for idx, sc in enumerate(scenes):
        sc_num = int(sc.get("scene_number") or (idx + 1))
        dur = float(scene_durations[idx]) if idx < len(scene_durations) else float(sc.get("duration_sec") or 6.0)
        media_type = str(sc.get("media_type") or "photo").strip().lower()

        base_img = prepare_source_image(
            scene=sc,
            work_dir=work_dir,
            pool_images=pool_images,
            default_source_image=default_source_image,
            width=width,
            height=height,
        )
        pool_images.append(base_img)

        out_clip = clips_dir / f"clip_{sc_num:02d}.mp4"
        animated_ok = False

        if media_type == "video" and pruna_used < limit and bool((api_key or "").strip()):
            raw_pruna = clips_dir / f"pruna_{sc_num:02d}_raw.mp4"
            if animate_photo_with_pruna(
                scene=sc,
                base_img=base_img,
                duration_sec=dur,
                out_mp4=raw_pruna,
                api_key=api_key,
                visual_anchor=visual_anchor,
                subject_lock=subject_lock,
                width=width,
                height=height,
                fps=fps,
            ):
                normalize_animated_clip(
                    raw_video=raw_pruna,
                    target_dur=dur,
                    out_mp4=out_clip,
                    width=width,
                    height=height,
                    fps=fps,
                )
                if not is_frame_flat_or_empty(out_clip):
                    pruna_used += 1
                    animated_ok = True
                else:
                    log(f"Клип pruna для сцены {sc_num} оказался пустым/плоским — откатываем на движение фото.")

        if not animated_ok:
            render_motion_photo_clip(
                base_img=base_img,
                duration_sec=dur,
                scene_idx=idx,
                out_mp4=out_clip,
                width=width,
                height=height,
                fps=fps,
            )

        clips.append(out_clip)

    return clips, pruna_used