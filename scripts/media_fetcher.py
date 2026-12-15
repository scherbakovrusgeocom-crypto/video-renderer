import logging
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger("media_fetcher")

RANVIK_API_KEY = os.environ.get("RANVIK_API_KEY", "").strip()
RANVIK_BASE_URL = os.environ.get("RANVIK_BASE_URL", "https://api.ranvik.ru/v1").rstrip("/")
PEXELS_API_KEY = os.environ.get("PEXELS_API_KEY", "").strip()
PRUNA_VIDEO_MODEL = os.environ.get("PRUNA_VIDEO_MODEL", "prunaai-p-video-0").strip()
PRUNA_RESOLUTION = os.environ.get("PRUNA_RESOLUTION", "720p").strip()
PRUNA_DURATION = int(os.environ.get("PRUNA_DURATION", "5") or "5")

CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
}


def _normalize_mode(payload: Dict[str, Any]) -> str:
    raw = str(payload.get("mode") or payload.get("video_mode") or payload.get("format") or "story").strip().lower()
    if raw in {"promo", "promo_link", "ad", "commercial", "product"}:
        return "promo"
    if raw in {"info", "facts", "educational", "science", "history", "records"}:
        return "info"
    return "story"


def _download_file(url: str, dest_base: Path, timeout: int = 40) -> Optional[Path]:
    if not url or not url.startswith(("http://", "https://")):
        return None
    try:
        resp = requests.get(url, timeout=timeout, stream=True, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            return None
        ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = CONTENT_TYPE_EXT.get(ct) or Path(url.split("?")[0]).suffix.lower() or ".jpg"
        if ext not in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".webm"}:
            ext = ".jpg"
        dest = dest_base.with_suffix(ext)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)
        if dest.exists() and dest.stat().st_size > 1024:
            return dest
    except Exception as exc:
        logger.warning("Download failed for %s: %s", url, exc)
    return None


def _build_queries(scene: Dict[str, Any], title: str) -> List[str]:
    raw_items: List[str] = []
    for k in ("search_query", "visual_prompt", "caption", "voiceover"):
        v = scene.get(k)
        if isinstance(v, str) and v.strip():
            raw_items.append(v.strip())
    if title:
        raw_items.append(str(title).strip())

    combined_ru = " ".join(raw_items).lower()
    mapped: List[str] = []
    kw_map = [
        ("рыбал", "fishing sunrise lake"),
        ("лещ", "fishing rod water"),
        ("рассвет", "sunrise lake mist"),
        ("лес", "forest sunlight nature"),
        ("город", "city street evening"),
        ("деньг", "finance coins chart"),
        ("налог", "documents desk office"),
        ("товар", "product studio minimal"),
        ("рекорд", "achievement sport stadium"),
        ("истор", "historic architecture columns"),
    ]
    for ru_key, en_query in kw_map:
        if ru_key in combined_ru and en_query not in mapped:
            mapped.append(en_query)

    cleaned: List[str] = []
    for item in raw_items:
        words = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", item)
        if words:
            q = " ".join(words[:5]).strip()
            if q and q not in cleaned:
                cleaned.append(q)

    out: List[str] = []
    for q in mapped + cleaned + ["cinematic vertical scene", "modern minimal background"]:
        if q and q not in out:
            out.append(q)
    return out[:5]


def _fetch_pexels_media(queries: List[str], out_base: Path, prefer_video: bool) -> Optional[Path]:
    if not PEXELS_API_KEY:
        return None
    headers = {"Authorization": PEXELS_API_KEY}

    for q in queries:
        if prefer_video:
            try:
                r = requests.get(
                    "https://api.pexels.com/videos/search",
                    headers=headers,
                    params={"query": q, "per_page": 3, "orientation": "portrait"},
                    timeout=20,
                )
                if r.status_code == 200:
                    for vid in r.json().get("videos") or []:
                        files = [
                            vf
                            for vf in (vid.get("video_files") or [])
                            if isinstance(vf.get("link"), str) and vf.get("file_type") == "video/mp4"
                        ]
                        files.sort(key=lambda x: abs((x.get("width") or 1080) - 1080))
                        for vf in files[:2]:
                            dl = _download_file(vf["link"], out_base.with_name(out_base.name + "_px_vid"))
                            if dl:
                                return dl
            except Exception as exc:
                logger.warning("Pexels video search failed for %r: %s", q, exc)

        try:
            r_img = requests.get(
                "https://api.pexels.com/v1/search",
                headers=headers,
                params={"query": q, "per_page": 3, "orientation": "portrait"},
                timeout=20,
            )
            if r_img.status_code == 200:
                for ph in r_img.json().get("photos") or []:
                    src = ph.get("src") or {}
                    url = src.get("large2x") or src.get("large") or src.get("portrait")
                    dl = _download_file(url, out_base.with_name(out_base.name + "_px_img"))
                    if dl:
                        return dl
        except Exception as exc:
            logger.warning("Pexels photo search failed for %r: %s", q, exc)

    return None


def _generate_pruna_video(prompt: str, out_base: Path) -> Optional[Path]:
    if not RANVIK_API_KEY or not prompt:
        return None
    url = f"{RANVIK_BASE_URL}/videos/generations"
    headers = {"Authorization": f"Bearer {RANVIK_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": PRUNA_VIDEO_MODEL,
        "positivePrompt": prompt,
        "resolution": PRUNA_RESOLUTION,
        "duration": max(3, min(PRUNA_DURATION, 10)),
        "fps": 24,
        "settings": {"draft": True},
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
        if resp.status_code not in (200, 202):
            logger.warning("PrunaAI HTTP %d: %s", resp.status_code, resp.text[:200])
            return None
        task_id = (resp.json() or {}).get("id")
        if not task_id:
            return None
        status_url = f"{RANVIK_BASE_URL}/tasks/{task_id}"
        for _ in range(40):
            time.sleep(5)
            poll = requests.get(status_url, headers=headers, timeout=15)
            if poll.status_code != 200:
                continue
            body = poll.json() or {}
            status = str(body.get("status") or "").lower()
            if status == "completed":
                data_list = body.get("data")
                video_url = ""
                if isinstance(data_list, list) and data_list and isinstance(data_list[0], dict):
                    video_url = str(data_list[0].get("url") or "")
                if video_url:
                    return _download_file(video_url, out_base.with_name(out_base.name + "_pruna"), timeout=90)
                break
            if status in {"failed", "error", "cancelled", "canceled"}:
                logger.warning("PrunaAI task %s ended with status=%s", task_id, status)
                break
    except Exception as exc:
        logger.warning("PrunaAI error: %s", exc)
    return None


def _generate_free_image(prompt: str, out_base: Path) -> Optional[Path]:
    """Бесплатная генерация вертикального кадра через Pollinations.ai (без ключа)."""
    clean = re.sub(r"\s+", " ", str(prompt or "vertical cinematic scene")).strip()[:240]
    encoded = urllib.request.quote(clean)
    url = f"https://image.pollinations.ai/prompt/{encoded}?width=1080&height=1920&nologo=true"
    return _download_file(url, out_base.with_name(out_base.name + "_poll"), timeout=45)


def _generate_clean_visual_card(scene_idx: int, dest_jpg: Path) -> str:
    """Чистый графический фон без служебных промптов на экране (текст идёт через субтитры)."""
    dest_jpg.parent.mkdir(parents=True, exist_ok=True)
    palettes = [
        ("0x101827", "0x1d2d44"),
        ("0x0f2027", "0x203a43"),
        ("0x1f1c2c", "0x3a324d"),
        ("0x141e30", "0x243b55"),
    ]
    c1, _ = palettes[scene_idx % len(palettes)]
    try:
        from PIL import Image, ImageDraw

        w, h = 1080, 1920
        img = Image.new("RGB", (w, h), (16, 24, 39))
        draw = ImageDraw.Draw(img)
        top_rgb = [(16, 24, 39), (15, 32, 39), (31, 28, 44), (20, 30, 48)][scene_idx % 4]
        bot_rgb = [(29, 45, 68), (32, 58, 67), (58, 50, 77), (36, 59, 85)][scene_idx % 4]
        for y in range(h):
            t = y / float(h - 1)
            r = int(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t)
            g = int(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t)
            b = int(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t)
            draw.line([(0, y), (w, y)], fill=(r, g, b))
        draw.rounded_rectangle([72, 220, w - 72, h - 520], radius=44, outline=(255, 255, 255), width=2)
        img.save(dest_jpg, format="JPEG", quality=90)
        return str(dest_jpg)
    except Exception:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={c1}:s=1080x1920:d=5",
                "-frames:v",
                "1",
                str(dest_jpg),
            ],
            capture_output=True,
            timeout=20,
        )
        return str(dest_jpg)


def _should_use_ai_video(mode: str, role: str, scene_dict: Dict[str, Any], ai_video_used: int) -> bool:
    if isinstance(scene_dict.get("media_type"), str):
        m_type = scene_dict["media_type"].strip().lower()
        if m_type in {"image", "photo", "card"}:
            return False
        if m_type == "video":
            max_v = 3 if mode == "story" else (1 if mode == "promo" else 0)
            return ai_video_used < max_v

    role_l = (role or "").strip().lower()
    if mode == "story":
        return ai_video_used < 3 and role_l in {"hook", "climax", "finale"}
    if mode == "promo":
        return ai_video_used < 1 and role_l == "hook"
    return False


def fetch_scene_media_with_context(
    scene: Any,
    scene_idx: int,
    work_dir: str,
    payload: Optional[Dict[str, Any]] = None,
    ai_video_used: int = 0,
) -> Dict[str, Any]:
    base_dir = Path(work_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    p_dict = payload if isinstance(payload, dict) else {}
    sc_dict = scene if isinstance(scene, dict) else {"caption": str(scene)}
    mode = _normalize_mode(p_dict)

    # 1. Готовый файл или ссылка на медиа в сцене
    candidate = sc_dict.get("media_path") or sc_dict.get("image_path") or sc_dict.get("url")
    if isinstance(candidate, str) and candidate.strip():
        src = candidate.strip()
        if os.path.exists(src) and os.path.getsize(src) > 500:
            ext = Path(src).suffix or ".jpg"
            dst = base_dir / f"scene_{scene_idx + 1:02d}{ext}"
            shutil.copy2(src, dst)
            return {"path": str(dst), "used_ai_video": False}
        if src.startswith(("http://", "https://")):
            dl = _download_file(src, base_dir / f"scene_{scene_idx + 1:02d}_src")
            if dl:
                return {"path": str(dl), "used_ai_video": False}

    role = str(sc_dict.get("role") or "")
    visual_prompt = str(
        sc_dict.get("visual_prompt")
        or sc_dict.get("visual")
        or sc_dict.get("caption")
        or sc_dict.get("voiceover")
        or ""
    ).strip()
    title = str(
        (p_dict.get("scenario") or {}).get("title")
        if isinstance(p_dict.get("scenario"), dict)
        else p_dict.get("title") or p_dict.get("idea") or ""
    )
    queries = _build_queries(sc_dict, title)

    # 2. Платное нейровидео только по режиму и лимиту сцен
    if _should_use_ai_video(mode, role, sc_dict, ai_video_used):
        vid = _generate_pruna_video(visual_prompt or queries[0], base_dir / f"scene_{scene_idx + 1:02d}")
        if vid:
            return {"path": str(vid), "used_ai_video": True}

    # 3. Стоки Pexels (для story и promo предпочитаем видео, для info — фото)
    prefer_px_video = mode in {"story", "promo"}
    px = _fetch_pexels_media(queries, base_dir / f"scene_{scene_idx + 1:02d}", prefer_video=prefer_px_video)
    if px:
        return {"path": str(px), "used_ai_video": False}

    # 4. Бесплатная генерация картинки (Pollinations)
    if visual_prompt:
        gen_img = _generate_free_image(visual_prompt, base_dir / f"scene_{scene_idx + 1:02d}")
        if gen_img:
            return {"path": str(gen_img), "used_ai_video": False}

    # 5. Чистый графический фон без служебных промптов на экране
    card_path = _generate_clean_visual_card(scene_idx, base_dir / f"scene_{scene_idx + 1:02d}_card.jpg")
    return {"path": card_path, "used_ai_video": False}


def fetch_scene_media(scene: Any, scene_idx: int, work_dir: str) -> str:
    res = fetch_scene_media_with_context(scene, scene_idx, work_dir, payload={}, ai_video_used=0)
    return str(res.get("path") or "")
