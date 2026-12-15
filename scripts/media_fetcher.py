import hashlib
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("media_fetcher")

WIDTH = 1080
HEIGHT = 1920
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".mkv")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")

ANTI_ANIME_SUFFIX = (
    ", candid realistic photography, natural lighting, authentic texture, "
    "no anime, no manga, no cartoon, no illustration, no 3d render, no text in image"
)

ACTION_VIDEO_SUFFIX = (
    ", dynamic action shot, smooth camera movement, dramatic natural lighting, "
    "photorealistic, no anime, no cartoon, no text in image"
)


def _http_get_bytes(url: str, timeout: int = 30) -> Optional[bytes]:
    if not url or not url.startswith(("http://", "https://")):
        return None
    headers = {"User-Agent": "Mozilla/5.0 (compatible; VideoRenderer/1.0)"}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            if data and len(data) > 500:
                return data
    except Exception as exc:
        logger.warning("HTTP GET failed for %s: %s", url, exc)
    return None


def _normalize_drive_url(url: str) -> str:
    s = (url or "").strip()
    if not s:
        return ""
    m_file = re.search(r"drive\.google\.com/file/d/([A-Za-z0-9_-]+)", s)
    if m_file:
        return f"https://drive.google.com/uc?export=download&id={m_file.group(1)}"
    m_open = re.search(r"[?&]id=([A-Za-z0-9_-]+)", s)
    if "drive.google.com" in s and m_open:
        return f"https://drive.google.com/uc?export=download&id={m_open.group(1)}"
    return s


def _download_media_file(url: str, dest_base: Path, default_ext: str = ".jpg") -> Optional[Path]:
    clean_url = _normalize_drive_url(url)
    if not clean_url:
        return None
    parsed_ext = Path(urllib.parse.urlparse(clean_url).path).suffix.lower()
    ext = parsed_ext if parsed_ext in (VIDEO_EXTS + IMAGE_EXTS) else default_ext
    dest = dest_base.with_suffix(ext)
    if dest.exists() and dest.stat().st_size > 500:
        return dest
    data = _http_get_bytes(clean_url, timeout=40)
    if not data or len(data) <= 500:
        return None
    if data[:15].lower().startswith((b"<!doctype html", b"<html")):
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


def _extract_media_urls(scene: Dict[str, Any], payload: Optional[Dict[str, Any]] = None) -> List[str]:
    urls: List[str] = []
    for key in ("media_urls", "photo_urls", "image_urls", "photos", "images"):
        val = scene.get(key)
        if isinstance(val, list):
            for u in val:
                if isinstance(u, str) and u.strip():
                    urls.append(u.strip())
        elif isinstance(val, str) and val.strip():
            for part in re.split(r"[\s,;|\n]+", val.strip()):
                if part.startswith(("http://", "https://")):
                    urls.append(part)
    for single_key in ("media_url", "image_url", "photo_url", "video_url"):
        v = scene.get(single_key)
        if isinstance(v, str) and v.strip().startswith(("http://", "https://")):
            urls.append(v.strip())

    if not urls and isinstance(payload, dict):
        p_list = payload.get("media_urls")
        if isinstance(p_list, list):
            for u in p_list:
                if isinstance(u, str) and u.strip().startswith(("http://", "https://")):
                    urls.append(u.strip())
    return urls


def _build_scene_visual_prompt(scene: Dict[str, Any], visual_anchor: str = "", for_video: bool = False) -> str:
    base = str(
        scene.get("visual_prompt")
        or scene.get("prompt")
        or scene.get("caption")
        or scene.get("voiceover")
        or "Realistic outdoor scene"
    ).strip()

    # Убираем случайные упоминания аниме/мультяшности и нормализуем длину
    base = re.sub(r"\b(anime|manga|cartoon|illustration|cel[- ]shaded)\b", "realistic", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+", " ", base).strip()

    anchor = str(visual_anchor or "").strip()
    if anchor and anchor.lower() not in base.lower():
        combined = f"{anchor}. {base}"
    else:
        combined = base

    suffix = ACTION_VIDEO_SUFFIX if for_video else ANTI_ANIME_SUFFIX
    if "no anime" not in combined.lower():
        combined = combined + suffix
    return combined[:950]


def _generate_pruna_video_clip(
    prompt: str,
    out_base: Path,
    frame_image_url: str = "",
) -> Optional[Path]:
    api_key = (os.getenv("RANVIK_API_KEY") or "").strip()
    if not api_key:
        return None

    base_url = (os.getenv("RANVIK_BASE_URL") or "https://api.ranvik.ru/v1").rstrip("/")
    model = (os.getenv("PRUNA_VIDEO_MODEL") or "prunaai-p-video-0").strip()
    resolution = (os.getenv("PRUNA_RESOLUTION") or "720p").strip()
    try:
        duration = int(float(os.getenv("PRUNA_DURATION", "5")))
    except ValueError:
        duration = 5
    duration = max(3, min(duration, 10))

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    inputs: Dict[str, Any] = {}
    if frame_image_url and frame_image_url.startswith(("http://", "https://")):
        inputs["frameImages"] = [_normalize_drive_url(frame_image_url)]

    body: Dict[str, Any] = {
        "model": model,
        "positivePrompt": prompt,
        "aspectRatio": "9:16",
        "resolution": resolution,
        "duration": duration,
        "fps": 24,
        "outputFormat": "MP4",
        "settings": {
            "audio": False,
            "draft": resolution.lower().endswith("draft"),
        },
    }
    if inputs:
        body["inputs"] = inputs

    create_endpoints = [
        f"{base_url}/videos/generations",
        f"{base_url}/tasks",
    ]
    task_id = ""
    direct_video_url = ""

    for ep in create_endpoints:
        try:
            req = urllib.request.Request(
                ep,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=35) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                data = json.loads(raw) if raw else {}
                task_id = str(
                    data.get("id")
                    or data.get("task_id")
                    or (data.get("data") or {}).get("id")
                    or ""
                ).strip()
                direct_video_url = str(
                    data.get("video_url")
                    or data.get("url")
                    or data.get("output_url")
                    or ""
                ).strip()
                if task_id or direct_video_url:
                    break
        except Exception as exc:
            logger.warning("Pruna video create failed on %s: %s", ep, exc)

    if direct_video_url:
        return _download_media_file(direct_video_url, out_base, default_ext=".mp4")

    if not task_id:
        return None

    poll_endpoints = [
        f"{base_url}/tasks/{task_id}",
        f"{base_url}/videos/generations/{task_id}",
    ]
    deadline = time.time() + 140.0
    while time.time() < deadline:
        time.sleep(4.0)
        for pep in poll_endpoints:
            try:
                req = urllib.request.Request(pep, headers=headers, method="GET")
                with urllib.request.urlopen(req, timeout=25) as resp:
                    raw = resp.read().decode("utf-8", errors="ignore")
                    st_data = json.loads(raw) if raw else {}
            except Exception:
                continue

            status = str(
                st_data.get("status")
                or (st_data.get("data") or {}).get("status")
                or ""
            ).lower()

            vid_url = ""
            for k in ("video_url", "output_url", "url", "result_url"):
                val = st_data.get(k) or (st_data.get("data") or {}).get(k)
                if isinstance(val, str) and val.startswith(("http://", "https://")):
                    vid_url = val
                    break
            if not vid_url:
                outputs = st_data.get("outputs") or (st_data.get("data") or {}).get("outputs")
                if isinstance(outputs, list) and outputs:
                    first_out = outputs[0]
                    if isinstance(first_out, str) and first_out.startswith(("http://", "https://")):
                        vid_url = first_out
                    elif isinstance(first_out, dict):
                        cand = first_out.get("url") or first_out.get("video_url") or ""
                        if isinstance(cand, str) and cand.startswith(("http://", "https://")):
                            vid_url = cand

            if vid_url:
                return _download_media_file(vid_url, out_base, default_ext=".mp4")
            if status in ("failed", "error", "cancelled", "canceled"):
                logger.warning("Pruna video task %s ended with status=%s", task_id, status)
                return None

    logger.warning("Pruna video task %s timed out", task_id)
    return None


def _generate_realistic_image(prompt: str, out_base: Path) -> Optional[Path]:
    seed = int(hashlib.md5(prompt.encode("utf-8")).hexdigest()[:8], 16) % 1000000
    encoded = urllib.parse.quote(prompt[:600])
    urls = [
        f"https://image.pollinations.ai/prompt/{encoded}?width={WIDTH}&height={HEIGHT}&seed={seed}&nologo=true",
    ]
    for u in urls:
        dl = _download_media_file(u, out_base, default_ext=".jpg")
        if dl and dl.exists() and dl.stat().st_size > 1500:
            return dl
    return None


def _create_fallback_photo(out_path: Path, scene_idx: int) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    palette = ["#1d2b36", "#23303d", "#1a252f", "#273542"]
    color = palette[scene_idx % len(palette)]
    try:
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (WIDTH, HEIGHT), color=color)
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, int(HEIGHT * 0.62), WIDTH, HEIGHT], fill="#141e26")
        img.save(out_path, format="JPEG", quality=88)
        if out_path.exists() and out_path.stat().st_size > 500:
            return out_path
    except Exception:
        pass

    import subprocess

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={WIDTH}x{HEIGHT}:d=1",
            "-frames:v",
            "1",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    return out_path


def fetch_scene_media(
    scene: Dict[str, Any],
    scene_index: int,
    work_dir: Any,
    payload: Optional[Dict[str, Any]] = None,
    ai_video_used: Optional[int] = None,
) -> str:
    """
    Возвращает путь к локальному медиафайлу (.mp4 или .jpg/.png) для сцены.
    По умолчанию допускает до 5 AI-видео отрезков на ролик (PRUNA_VIDEO_SCENES=5).
    """
    wdir = Path(work_dir)
    media_dir = wdir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    idx_num = scene_index + 1
    out_base = media_dir / f"scene_{idx_num:02d}"

    # 1. Сначала используем явно переданные фото/видео из задачи или списка media_urls
    explicit_urls = _extract_media_urls(scene, payload=payload)
    if explicit_urls:
        chosen_url = explicit_urls[scene_index % len(explicit_urls)]
        dl_explicit = _download_media_file(chosen_url, out_base, default_ext=".jpg")
        if dl_explicit and dl_explicit.exists() and dl_explicit.stat().st_size > 500:
            return str(dl_explicit)

    try:
        max_ai_videos = int(os.getenv("PRUNA_VIDEO_SCENES", "5"))
    except ValueError:
        max_ai_videos = 5
    max_ai_videos = max(0, min(max_ai_videos, 8))

    visual_anchor = str((payload or {}).get("visual_anchor") or "").strip()
    wants_video = str(scene.get("media_type") or "").strip().lower() == "video"
    within_video_quota = (ai_video_used is None) or (ai_video_used < max_ai_videos)

    # 2. Генерируем экшн-видео через prunaai-p-video-0 в пределах лимита (до 5 сцен)
    if (wants_video or idx_num <= max_ai_videos) and within_video_quota and max_ai_videos > 0:
        vid_prompt = _build_scene_visual_prompt(scene, visual_anchor=visual_anchor, for_video=True)
        clip = _generate_pruna_video_clip(vid_prompt, out_base)
        if clip and clip.exists() and clip.stat().st_size > 1000:
            return str(clip)

    # 3. Для остальных сцен (или при откате видеогенератора) делаем реалистичное фото без аниме
    img_prompt = _build_scene_visual_prompt(scene, visual_anchor=visual_anchor, for_video=False)
    img = _generate_realistic_image(img_prompt, out_base)
    if img and img.exists() and img.stat().st_size > 1000:
        return str(img)

    fb = _create_fallback_photo(out_base.with_suffix(".jpg"), scene_index)
    return str(fb)


def prepare_scene_assets(
    scenes: List[Dict[str, Any]],
    work_dir: Any,
    payload: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Подготавливает медиафайлы для всех сцен с учётом лимита AI-видео (до 5 сцен)."""
    paths: List[str] = []
    ai_video_count = 0
    for idx, sc in enumerate(scenes or []):
        p = fetch_scene_media(sc, idx, work_dir, payload=payload, ai_video_used=ai_video_count)
        if str(p).lower().endswith(VIDEO_EXTS):
            ai_video_count += 1
        paths.append(p)
    return paths
