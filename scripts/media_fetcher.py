import base64
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

logger = logging.getLogger("media_fetcher")

WIDTH = 1080
HEIGHT = 1920
RANVIK_BASE_URL = (os.getenv("RANVIK_BASE_URL") or "https://api.ranvik.ru/v1").rstrip("/")
PRUNA_MODEL = (os.getenv("PRUNA_VIDEO_MODEL") or "prunaai-p-video-0").strip()


def _sanitize_prompt(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    return cleaned[:500] if cleaned else "clean modern vertical scene, soft lighting, smooth camera"


def _load_font(size: int) -> ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _make_fallback_image(
    out_path: Path,
    scene_index: int,
    prompt_text: str,
    mode: str = "promo_link",
) -> str:
    """Создаёт аккуратный вертикальный кадр 1080x1920 без пустого чёрного экрана."""
    out_path.parent.mkdir(parents=True, exist_ok=True)

    is_cinema = "cinema" in (mode or "").lower()
    palettes = [
        ((18, 24, 38), (46, 78, 122), (96, 165, 250)),
        ((24, 22, 36), (76, 48, 108), (192, 132, 252)),
        ((16, 32, 34), (32, 88, 82), (52, 211, 153)),
        ((34, 24, 20), (104, 62, 36), (251, 191, 36)),
    ]
    c1, c2, accent = palettes[scene_index % len(palettes)]

    img = Image.new("RGB", (WIDTH, HEIGHT), c1)
    draw = ImageDraw.Draw(img)

    for y in range(HEIGHT):
        t = y / max(1, HEIGHT - 1)
        r = int(c1[0] * (1 - t) + c2[0] * t)
        g = int(c1[1] * (1 - t) + c2[1] * t)
        b = int(c1[2] * (1 - t) + c2[2] * t)
        draw.line([(0, y), (WIDTH, y)], fill=(r, g, b))

    glow = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    cx = int(WIDTH * (0.25 + 0.5 * ((scene_index * 37) % 100) / 100.0))
    cy = int(HEIGHT * (0.25 + 0.35 * ((scene_index * 61) % 100) / 100.0))
    gdraw.ellipse(
        [cx - 320, cy - 320, cx + 320, cy + 320],
        fill=(accent[0], accent[1], accent[2], 55 if is_cinema else 40),
    )
    glow = glow.filter(ImageFilter.GaussianBlur(radius=90))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    draw = ImageDraw.Draw(img)

    pad_x = 90
    top_y = int(HEIGHT * 0.24)
    bot_y = int(HEIGHT * 0.68)
    draw.rounded_rectangle(
        [pad_x, top_y, WIDTH - pad_x, bot_y],
        radius=36,
        fill=(12, 16, 24),
        outline=(accent[0], accent[1], accent[2]),
        width=3,
    )

    badge_font = _load_font(28)
    body_font = _load_font(40)

    label = f"СЦЕНА {scene_index + 1}" if not is_cinema else f"КАДР {scene_index + 1}"
    draw.text((pad_x + 42, top_y + 36), label, fill=accent, font=badge_font)

    short_desc = _sanitize_prompt(prompt_text)
    words = short_desc.split()
    lines = []
    cur = ""
    for w in words:
        test = f"{cur} {w}".strip() if cur else w
        if len(test) <= 26:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
            if len(lines) >= 6:
                break
    if cur and len(lines) < 6:
        lines.append(cur)

    y_text = top_y + 115
    for line in lines:
        draw.text((pad_x + 42, y_text), line, fill=(242, 245, 249), font=body_font)
        y_text += 62

    img.save(out_path, format="JPEG", quality=90)
    return str(out_path)


def _download_file(url: str, out_path: Path, timeout: int = 60) -> bool:
    try:
        r = requests.get(quote(url, safe=":/?=&%#"), timeout=timeout)
        if r.status_code == 200 and len(r.content) > 1000:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(r.content)
            return True
    except Exception as exc:
        logger.warning("Download failed for %s: %s", url, exc)
    return False


def _extract_video_url(obj: Any) -> Optional[str]:
    if not isinstance(obj, dict):
        return None
    for key in ("video_url", "url", "download_url"):
        val = obj.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
    data = obj.get("data")
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, dict):
            for key in ("url", "video_url"):
                val = first.get(key)
                if isinstance(val, str) and val.startswith("http"):
                    return val
    elif isinstance(data, dict):
        for key in ("url", "video_url"):
            val = data.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
    output = obj.get("output")
    if isinstance(output, dict):
        for key in ("url", "video_url"):
            val = output.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
    return None


def _try_pruna_video(
    prompt: str,
    ref_image_path: Optional[str],
    out_video_path: Path,
) -> Optional[str]:
    """
    Генерирует короткий видеоролик через prunaai-p-video-0 на Ranvik API (async polling).
    Возвращает путь к .mp4 при успехе или None при отсутствии ключа / ошибке.
    """
    api_key = (os.getenv("RANVIK_API_KEY") or "").strip()
    if not api_key:
        return None

    enable_flag = (os.getenv("ENABLE_PRUNA_VIDEO") or "1").strip().lower()
    if enable_flag in ("0", "false", "no", "off"):
        return None

    resolution = (os.getenv("PRUNA_RESOLUTION") or "720p").strip()
    draft_mode = (os.getenv("PRUNA_DRAFT") or "false").strip().lower() in ("1", "true", "yes")
    gen_audio = (os.getenv("PRUNA_AUDIO") or "false").strip().lower() in ("1", "true", "yes")
    duration = int(os.getenv("PRUNA_DURATION") or "5")
    fps = int(os.getenv("PRUNA_FPS") or "24")

    # Для вертикального формата 9:16 в 720p (720x1280) или 1080p (1080x1920)
    if resolution == "1080p":
        w, h = 1080, 1920
    else:
        w, h = 720, 1280

    frame_images = []
    if ref_image_path and os.path.exists(ref_image_path):
        try:
            raw_b64 = base64.b64encode(Path(ref_image_path).read_bytes()).decode("ascii")
            frame_images.append(f"data:image/jpeg;base64,{raw_b64}")
        except Exception as exc:
            logger.warning("Failed to encode frame image: %s", exc)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: Dict[str, Any] = {
        "model": PRUNA_MODEL,
        "positivePrompt": prompt,
        "width": w,
        "height": h,
        "resolution": resolution,
        "duration": max(2, min(duration, 10)),
        "fps": fps,
        "numberResults": 1,
        "outputFormat": "MP4",
        "outputQuality": 90,
        "inputs": {
            "frameImages": frame_images,
            "audio": prompt if gen_audio else "",
        },
        "settings": {
            "audio": gen_audio,
            "draft": draft_mode,
            "promptUpsampling": True,
        },
        "safety": {
            "checkContent": False,
            "mode": "none",
        },
    }

    create_url = (os.getenv("PRUNA_CREATE_URL") or f"{RANVIK_BASE_URL}/videos/generations").strip()
    try:
        resp = requests.post(create_url, json=payload, headers=headers, timeout=45)
        if resp.status_code not in (200, 201, 202):
            logger.warning("Pruna create status %s: %s", resp.status_code, resp.text[:250])
            return None

        data = resp.json() if resp.text else {}
        direct_url = _extract_video_url(data)
        if direct_url and _download_file(direct_url, out_video_path, timeout=90):
            return str(out_video_path)

        task_id = data.get("id") or data.get("task_id")
        if not task_id and isinstance(data.get("data"), dict):
            task_id = data["data"].get("id") or data["data"].get("task_id")
        if not task_id:
            logger.warning("Pruna response without task_id: %s", str(data)[:250])
            return None

        poll_url = (os.getenv("PRUNA_POLL_URL") or f"{RANVIK_BASE_URL}/tasks/{task_id}").format(id=task_id)
        deadline = time.time() + 150
        while time.time() < deadline:
            time.sleep(4)
            st_resp = requests.get(poll_url, headers=headers, timeout=30)
            if st_resp.status_code != 200:
                logger.warning("Pruna poll status %s: %s", st_resp.status_code, st_resp.text[:200])
                continue
            st_data = st_resp.json() if st_resp.text else {}
            status = str(st_data.get("status") or "").lower()
            if status in ("completed", "succeeded", "done", "success"):
                v_url = _extract_video_url(st_data)
                if v_url and _download_file(v_url, out_video_path, timeout=90):
                    return str(out_video_path)
                return None
            if status in ("failed", "canceled", "cancelled", "error"):
                logger.warning("Pruna task %s failed: %s", task_id, str(st_data)[:250])
                return None

        logger.warning("Pruna task %s timed out", task_id)
    except Exception as exc:
        logger.warning("Pruna video error: %s", exc)

    return None


def _try_api_image(prompt: str, out_path: Path) -> bool:
    """Опциональная генерация картинки через API, если задан ключ и URL."""
    api_key = (os.getenv("RANVIK_API_KEY") or os.getenv("IMAGE_API_KEY") or "").strip()
    api_url = (os.getenv("IMAGE_GEN_URL") or "").strip()
    if not api_key or not api_url:
        return False

    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "prompt": prompt,
            "width": WIDTH,
            "height": HEIGHT,
            "aspect_ratio": "9:16",
        }
        resp = requests.post(api_url, json=payload, headers=headers, timeout=45)
        if resp.status_code != 200:
            logger.warning("Image API status %s: %s", resp.status_code, resp.text[:200])
            return False

        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "image" in content_type:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(resp.content)
            return out_path.exists() and out_path.stat().st_size > 1000

        data = resp.json()
        img_url = data.get("url") or data.get("image_url")
        if not img_url and isinstance(data.get("data"), list) and data["data"]:
            img_url = data["data"][0].get("url")
        if img_url and _download_file(img_url, out_path, timeout=45):
            return True
    except Exception as exc:
        logger.warning("Image API failed: %s", exc)

    return False


def fetch_scene_media(
    scene: Dict[str, Any],
    scene_index: int,
    work_dir: Path,
    mode: str = "promo_link",
) -> str:
    """
    Возвращает путь к медиафайлу сцены (.mp4 от prunaai-p-video-0 для ключевых сцен
    при наличии RANVIK_API_KEY либо картинку .jpg для анимации в render_video.py).
    """
    raw_prompt = (
        scene.get("visual_prompt")
        or scene.get("image_prompt")
        or scene.get("caption")
        or scene.get("voiceover")
        or ""
    )
    prompt = _sanitize_prompt(raw_prompt)
    out_img = work_dir / f"scene_{scene_index + 1:02d}.jpg"
    out_vid = work_dir / f"scene_{scene_index + 1:02d}.mp4"

    # Сначала готовим базовый кадр (он же может пойти как frameImage для image-to-video)
    existing = scene.get("image_path") or scene.get("media_url") or ""
    if isinstance(existing, str) and existing.strip():
        val = existing.strip()
        if os.path.exists(val) and os.path.getsize(val) > 500:
            if val.lower().endswith(".mp4"):
                return val
            img_file = val
        elif val.startswith("http://") or val.startswith("https://"):
            if _download_file(val, out_img, timeout=30):
                img_file = str(out_img)
            else:
                img_file = _make_fallback_image(out_img, scene_index=scene_index, prompt_text=prompt, mode=mode)
        else:
            img_file = _make_fallback_image(out_img, scene_index=scene_index, prompt_text=prompt, mode=mode)
    elif _try_api_image(prompt, out_img):
        img_file = str(out_img)
    else:
        img_file = _make_fallback_image(out_img, scene_index=scene_index, prompt_text=prompt, mode=mode)

    # Ограничиваем число сцен с AI-видео, чтобы не сжечь баланс на тестах
    max_video_scenes = int(os.getenv("PRUNA_VIDEO_SCENES") or "1")
    if scene_index < max_video_scenes:
        vid_file = _try_pruna_video(prompt=prompt, ref_image_path=img_file, out_video_path=out_vid)
        if vid_file:
            return vid_file

    return img_file