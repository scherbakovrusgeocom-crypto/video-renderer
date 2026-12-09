import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger("media_fetcher")


def _download_file(url: str, dest: Path) -> bool:
    try:
        resp = requests.get(url, timeout=30, stream=True)
        if resp.status_code != 200:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)
        return dest.exists() and dest.stat().st_size > 500
    except Exception as exc:
        logger.warning("Download failed for %s: %s", url, exc)
        return False


def _generate_card_image(title: str, scene_idx: int, dest: Path) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    palettes = [
        ((15, 23, 42), (30, 58, 138)),
        ((24, 24, 27), (88, 28, 135)),
        ((17, 24, 39), (6, 95, 70)),
        ((28, 25, 23), (146, 64, 14)),
    ]
    c1, c2 = palettes[scene_idx % len(palettes)]

    try:
        from PIL import Image, ImageDraw, ImageFont  # type: ignore

        w, h = 1080, 1920
        img = Image.new("RGB", (w, h), c1)
        draw = ImageDraw.Draw(img)
        for y in range(h):
            t = y / max(1, h - 1)
            r = int(c1[0] * (1 - t) + c2[0] * t)
            g = int(c1[1] * (1 - t) + c2[1] * t)
            b = int(c1[2] * (1 - t) + c2[2] * t)
            draw.line([(0, y), (w, y)], fill=(r, g, b))

        draw.rounded_rectangle([80, 560, w - 80, h - 560], radius=36, fill=(10, 15, 28))
        label = (title or f"Сцена {scene_idx + 1}").strip()[:80]
        font = ImageFont.load_default()
        draw.text((130, 920), label, fill=(255, 255, 255), font=font)
        img.save(dest, format="JPEG", quality=90)
        if dest.exists() and dest.stat().st_size > 500:
            return str(dest)
    except Exception as exc:
        logger.warning("Pillow card generation fallback: %s", exc)

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x{c1[0]:02x}{c1[1]:02x}{c1[2]:02x}:s=1080x1920:d=5",
            "-frames:v",
            "1",
            str(dest),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    return str(dest)


def fetch_scene_media(scene: Any, scene_idx: int, work_dir: str) -> Optional[str]:
    """Возвращает путь к локальному медиафайлу (.jpg/.png/.webp/.mp4) для сцены."""
    base_dir = Path(work_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    scene_dict: Dict[str, Any] = scene if isinstance(scene, dict) else {"caption": str(scene)}

    candidate = (
        scene_dict.get("media_path")
        or scene_dict.get("image_path")
        or scene_dict.get("video_path")
        or scene_dict.get("media_url")
        or scene_dict.get("url")
    )

    if isinstance(candidate, str) and candidate.strip():
        src = candidate.strip()
        if os.path.exists(src) and os.path.getsize(src) > 500:
            ext = Path(src).suffix or ".jpg"
            copied = base_dir / f"scene_{scene_idx + 1:02d}{ext}"
            shutil.copy2(src, copied)
            return str(copied)
        if src.startswith(("http://", "https://")):
            parsed_ext = Path(urlparse(src).path).suffix.lower()
            ext = parsed_ext if parsed_ext in (".jpg", ".jpeg", ".png", ".webp", ".mp4") else ".jpg"
            downloaded = base_dir / f"scene_{scene_idx + 1:02d}{ext}"
            if _download_file(src, downloaded):
                return str(downloaded)

    title = str(
        scene_dict.get("visual_prompt")
        or scene_dict.get("caption")
        or scene_dict.get("title")
        or ""
    )
    card_path = base_dir / f"card_{scene_idx + 1:02d}.jpg"
    return _generate_card_image(title, scene_idx, card_path)