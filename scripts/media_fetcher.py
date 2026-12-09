import logging
import os
import re
from pathlib import Path
from typing import Dict, Any
from urllib.parse import quote

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

logger = logging.getLogger("media_fetcher")

WIDTH = 1080
HEIGHT = 1920


def _sanitize_prompt(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    return cleaned[:400] if cleaned else "clean modern vertical scene, soft lighting"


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

    # Плавный вертикальный градиент
    for y in range(HEIGHT):
        t = y / max(1, HEIGHT - 1)
        r = int(c1[0] * (1 - t) + c2[0] * t)
        g = int(c1[1] * (1 - t) + c2[1] * t)
        b = int(c1[2] * (1 - t) + c2[2] * t)
        draw.line([(0, y), (WIDTH, y)], fill=(r, g, b))

    # Мягкие световые пятна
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

    # Тонкая рамка карточки в центре кадра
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
        if img_url:
            r2 = requests.get(img_url, timeout=45)
            if r2.status_code == 200 and len(r2.content) > 1000:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(r2.content)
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
    """Возвращает путь к изображению для сцены (API при наличии ключа или надёжный fallback)."""
    raw_prompt = (
        scene.get("visual_prompt")
        or scene.get("image_prompt")
        or scene.get("caption")
        or scene.get("voiceover")
        or ""
    )
    prompt = _sanitize_prompt(raw_prompt)
    out_path = work_dir / f"scene_{scene_index + 1:02d}.jpg"

    # Если передан готовый локальный путь или URL картинки
    existing = scene.get("image_path") or scene.get("media_url") or ""
    if isinstance(existing, str) and existing.strip():
        val = existing.strip()
        if os.path.exists(val) and os.path.getsize(val) > 500:
            return val
        if val.startswith("http://") or val.startswith("https://"):
            try:
                r = requests.get(quote(val, safe=":/?=&%#"), timeout=30)
                if r.status_code == 200 and len(r.content) > 500:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(r.content)
                    return str(out_path)
            except Exception as exc:
                logger.warning("Failed to download scene media %s: %s", val, exc)

    if _try_api_image(prompt, out_path):
        return str(out_path)

    return _make_fallback_image(out_path, scene_index=scene_index, prompt_text=prompt, mode=mode)