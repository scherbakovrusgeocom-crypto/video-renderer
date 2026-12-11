import logging
import os
import shutil
import subprocess
import textwrap
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger("media_fetcher")

RANVIK_API_KEY = os.environ.get("RANVIK_API_KEY", "")
RANVIK_BASE_URL = "https://api.ranvik.ru/v1"
CONTENT_TYPE_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "video/mp4": ".mp4", "video/quicktime": ".mov"}

def _find_cyrillic_font() -> str:
    for p in ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]:
        if os.path.exists(p): return p
    return ""

def _download_file(url: str, dest_base: Path) -> Optional[Path]:
    try:
        resp = requests.get(url, timeout=30, stream=True)
        if resp.status_code != 200: return None
        header_ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = CONTENT_TYPE_EXT.get(header_ct) or ".jpg"
        dest = dest_base.with_suffix(ext)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk: f.write(chunk)
        return dest if dest.exists() and dest.stat().st_size > 500 else None
    except Exception as exc:
        logger.warning("Download failed: %s", exc)
        return None

def _generate_card_image(title: str, scene_idx: int, dest: Path) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Упрощенная генерация заглушки, если ничего не нашли
    try:
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new("RGB", (1080, 1920), (30, 30, 40))
        draw = ImageDraw.Draw(img)
        font_path = _find_cyrillic_font()
        font = ImageFont.truetype(font_path, 46) if font_path else ImageFont.load_default()
        wrapped = textwrap.fill(" ".join((title or f"Сцена {scene_idx + 1}").split())[:120], width=22)
        draw.multiline_text((120, 720), wrapped, fill=(255, 255, 255), font=font, spacing=18)
        img.save(dest, format="JPEG", quality=90)
    except Exception:
        subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=0x1b263b:s=1080x1920:d=5", "-frames:v", "1", str(dest)], capture_output=True, timeout=20)
    return str(dest)

def _generate_pruna_video(prompt: str, out_path: str) -> Optional[str]:
    """Генерирует видео через PrunaAI (асинхронно)."""
    if not RANVIK_API_KEY: return None
    url = f"{RANVIK_BASE_URL}/videos/generations"
    headers = {"Authorization": f"Bearer {RANVIK_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": "prunaai-p-video-0",
        "positivePrompt": prompt,
        "resolution": "720p",
        "duration": 5,
        "fps": 24
    }
    
    try:
        # 1. Отправляем задачу
        logger.info(f"Requesting PrunaAI video for: {prompt[:40]}...")
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
        if resp.status_code not in (200, 202):
            logger.warning(f"PrunaAI error {resp.status_code}: {resp.text[:200]}")
            return None
        
        task_id = resp.json().get("id")
        if not task_id: return None
        
        # 2. Опрашиваем статус
        status_url = f"{RANVIK_BASE_URL}/tasks/{task_id}"
        for _ in range(40): # Ждем до 200 секунд
            time.sleep(5)
            poll_resp = requests.get(status_url, headers=headers, timeout=15)
            if poll_resp.status_code != 200: continue
            
            data = poll_resp.json()
            status = data.get("status")
            if status == "completed":
                video_url = data.get("data", [{}])[0].get("url")
                if video_url:
                    out_file = _download_file(video_url, Path(out_path))
                    if out_file: return str(out_file)
                break
            elif status == "failed":
                logger.warning("PrunaAI video generation failed.")
                break
                
    except Exception as exc:
        logger.warning(f"PrunaAI request failed: {exc}")
    return None

def fetch_scene_media(scene: Any, scene_idx: int, work_dir: str) -> Optional[str]:
    base_dir = Path(work_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    scene_dict = scene if isinstance(scene, dict) else {"caption": str(scene)}

    # 1. Если есть готовое фото/видео (URL) - используем его
    candidate = scene_dict.get("media_path") or scene_dict.get("image_path") or scene_dict.get("url")
    if isinstance(candidate, str) and candidate.strip():
        src = candidate.strip()
        if os.path.exists(src) and os.path.getsize(src) > 500:
            ext = Path(src).suffix or ".jpg"
            copied = base_dir / f"scene_{scene_idx + 1:02d}{ext}"
            shutil.copy2(src, copied)
            return str(copied)
        if src.startswith(("http://", "https://")):
            downloaded = _download_file(src, base_dir / f"scene_{scene_idx + 1:02d}")
            if downloaded is not None: return str(downloaded)

    # 2. Если нужно сгенерировать видео (по роли сцены или флагу)
    role = scene_dict.get("role", "")
    visual_prompt = scene_dict.get("visual_prompt", "")
    
    # Генерируем видео только для важных сцен (hook, climax), чтобы сэкономить бюджет
    if role in ("hook", "climax") and visual_prompt:
        video_path = base_dir / f"pruna_{scene_idx + 1:02d}.mp4"
        generated_video = _generate_pruna_video(visual_prompt, str(video_path))
        if generated_video: return generated_video

    # 3. Иначе генерируем картинку-заглушку (с эффектом Кена Бернса в рендере)
    card_path = base_dir / f"card_{scene_idx + 1:02d}.jpg"
    return _generate_card_image(visual_prompt or "Сцена", scene_idx, card_path)
