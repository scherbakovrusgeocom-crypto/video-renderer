import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

RANVIK_BASE_URL = os.getenv("RANVIK_BASE_URL", "https://api.ranvik.ru/v1").rstrip("/")
IMAGE_MODEL = os.getenv("RANVIK_IMAGE_MODEL", "ideogram-4-6").strip()
VIDEO_PRIMARY_MODEL = os.getenv("RANVIK_VIDEO_MODEL", "luma-ray-32").strip()
VIDEO_FALLBACK_MODEL = os.getenv("RANVIK_VIDEO_FALLBACK_MODEL", "gemini-omni-flash-1-2").strip()

DEFAULT_AI_VIDEO_SCENES = int(os.getenv("RANVIK_AI_SCENES", "1"))
DEFAULT_MAX_IMAGES = int(os.getenv("RANVIK_MAX_IMAGES", "6"))


def _get_api_key() -> str:
    return (
        os.getenv("RANVIK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()


def _is_promo_mode(mode: str) -> bool:
    return str(mode or "").strip().lower() in {"promo", "promo_link", "commercial", "ad"}


def _http_json_request(
    url: str,
    api_key: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 60,
) -> Optional[Dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="ignore")[:300]
        print(f"[media_fetcher] HTTP {exc.code} on {url}: {err_txt}")
        return None
    except Exception as exc:
        print(f"[media_fetcher] Request error on {url}: {exc}")
        return None


def _download_file(url: str, dest: Path, timeout: int = 90) -> bool:
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "*/*",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = resp.read()
        if not content or len(content) < 512:
            return False
        dest.write_bytes(content)
        return True
    except Exception as exc:
        print(f"[media_fetcher] Download failed ({url}): {exc}")
        return False


def _extract_media_url(obj: Any) -> Optional[str]:
    if isinstance(obj, str) and obj.startswith(("http://", "https://")):
        return obj
    if isinstance(obj, dict):
        for key in ("url", "video_url", "image_url", "output_url", "download_url"):
            val = obj.get(key)
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                return val
        for nested_key in ("data", "result", "output", "outputs", "task"):
            nested = obj.get(nested_key)
            found = _extract_media_url(nested)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _extract_media_url(item)
            if found:
                return found
    return None


def _poll_async_task(task_id: str, api_key: str, max_wait_sec: int = 150) -> Optional[str]:
    deadline = time.monotonic() + max_wait_sec
    poll_url = f"{RANVIK_BASE_URL}/tasks/{task_id}"
    while time.monotonic() < deadline:
        time.sleep(4)
        res = _http_json_request(poll_url, api_key=api_key, method="GET", timeout=30)
        if not res:
            continue
        status = str(
            res.get("status")
            or (res.get("data") or {}).get("status")
            if isinstance(res.get("data"), dict)
            else res.get("status") or ""
        ).lower()

        url = _extract_media_url(res)
        if url and status not in {"failed", "error", "cancelled", "canceled"}:
            return url

        if status in {"failed", "error", "cancelled", "canceled"}:
            print(f"[media_fetcher] Task {task_id} finished with status={status}")
            return None
    print(f"[media_fetcher] Task {task_id} timed out after {max_wait_sec}s")
    return None


def generate_image_ideogram(prompt: str, out_path: Path, mode: str = "cinema_story") -> bool:
    """
    Генерирует вертикальное изображение (9:16) через ideogram-4-6 по экономному тарифу
    (1k / very_low по умолчанию).
    """
    api_key = _get_api_key()
    clean_prompt = " ".join(str(prompt or "").split()).strip()
    if not api_key or not clean_prompt:
        return False

    promo = _is_promo_mode(mode)
    style_hint = (
        "clean commercial product photography, studio lighting, crisp details, vertical 9:16"
        if promo
        else "cinematic vertical frame, moody film lighting, rich atmosphere, depth of field, 9:16"
    )
    full_prompt = f"{clean_prompt}, {style_hint}"

    resolution = os.getenv("IDEOGRAM_RESOLUTION", "1k").strip()
    quality = os.getenv("IDEOGRAM_QUALITY", "very_low").strip()

    # Пробуем OpenAI SDK images.generate
    try:
        from openai import OpenAI  # type: ignore

        client = OpenAI(api_key=api_key, base_url=RANVIK_BASE_URL)
        resp = client.images.generate(
            model=IMAGE_MODEL,
            prompt=full_prompt,
            aspect_ratio="9:16",
            background="opaque",
            enable_prompt_expansion=False,
            quality=quality,
            resolution=resolution,
        )
        url = None
        if getattr(resp, "data", None):
            first = resp.data[0]
            url = getattr(first, "url", None) or (first.get("url") if isinstance(first, dict) else None)
        if url and _download_file(url, out_path):
            return True
    except Exception as exc:
        print(f"[media_fetcher] OpenAI SDK image call fallback to HTTP: {exc}")

    # Прямой HTTP-запрос к /v1/images/generations
    data = _http_json_request(
        f"{RANVIK_BASE_URL}/images/generations",
        api_key=api_key,
        method="POST",
        payload={
            "model": IMAGE_MODEL,
            "prompt": full_prompt,
            "aspect_ratio": "9:16",
            "background": "opaque",
            "enable_prompt_expansion": False,
            "quality": quality,
            "resolution": resolution,
        },
        timeout=90,
    )
    if not data:
        return False

    url = _extract_media_url(data)
    if url:
        return _download_file(url, out_path)

    task_id = data.get("id") or data.get("task_id") or (data.get("data") or {}).get("id")
    if task_id:
        polled_url = _poll_async_task(str(task_id), api_key=api_key)
        if polled_url:
            return _download_file(polled_url, out_path)
    return False


def generate_video_clip(
    prompt: str,
    out_mp4: Path,
    mode: str = "cinema_story",
    start_image_url: Optional[str] = None,
) -> bool:
    """
    Генерирует короткий вертикальный видеоклип (9:16, 5s, экономное разрешение)
    через luma-ray-32 с запасным вариантом на gemini-omni-flash-1-2.
    """
    api_key = _get_api_key()
    clean_prompt = " ".join(str(prompt or "").split()).strip()
    if not api_key or not clean_prompt:
        return False

    promo = _is_promo_mode(mode)
    motion_hint = (
        "smooth commercial camera push-in, clean product focus, vertical 9:16"
        if promo
        else "cinematic slow camera movement, atmospheric lighting, natural motion, vertical 9:16"
    )
    full_prompt = f"{clean_prompt}, {motion_hint}"

    # 1. Основная бюджетная модель: luma-ray-32 (360p SDR 5s)
    luma_payload: Dict[str, Any] = {
        "model": VIDEO_PRIMARY_MODEL,
        "prompt": full_prompt,
        "type": "video",
        "aspect_ratio": "9:16",
        "video": {
            "resolution": "360p",
            "duration": "5s",
            "hdr": False,
            "loop": False,
        },
    }
    if start_image_url and start_image_url.startswith(("http://", "https://")):
        luma_payload["video"]["start_frame"] = {"url": start_image_url}

    res_luma = _http_json_request(
        f"{RANVIK_BASE_URL}/videos/generations",
        api_key=api_key,
        method="POST",
        payload=luma_payload,
        timeout=90,
    )
    if res_luma:
        direct_url = _extract_media_url(res_luma)
        if direct_url and _download_file(direct_url, out_mp4):
            return True
        task_id = res_luma.get("id") or res_luma.get("task_id") or (res_luma.get("data") or {}).get("id")
        if task_id:
            polled = _poll_async_task(str(task_id), api_key=api_key)
            if polled and _download_file(polled, out_mp4):
                return True

    # 2. Запасная модель: gemini-omni-flash-1-2 (360x640 без resolution, duration=5)
    gemini_inputs: Dict[str, Any] = {
        "referenceImages": [],
        "frameImages": [],
        "video": "",
        "referenceVideos": [],
    }
    if start_image_url and start_image_url.startswith(("http://", "https://")):
        gemini_inputs["frameImages"] = [{"image": start_image_url, "frame": "first"}]

    gemini_payload: Dict[str, Any] = {
        "model": VIDEO_FALLBACK_MODEL,
        "positivePrompt": full_prompt,
        "width": 360,
        "height": 640,
        "duration": 5,
        "numberResults": 1,
        "outputType": "URL",
        "outputFormat": "MP4",
        "outputQuality": 90,
        "inputs": gemini_inputs,
        "settings": {"temperature": 1.0, "topP": 0.95},
    }

    res_gem = _http_json_request(
        f"{RANVIK_BASE_URL}/videos/generations",
        api_key=api_key,
        method="POST",
        payload=gemini_payload,
        timeout=90,
    )
    if res_gem:
        direct_url = _extract_media_url(res_gem)
        if direct_url and _download_file(direct_url, out_mp4):
            return True
        task_id = res_gem.get("id") or res_gem.get("task_id") or (res_gem.get("data") or {}).get("id")
        if task_id:
            polled = _poll_async_task(str(task_id), api_key=api_key)
            if polled and _download_file(polled, out_mp4):
                return True

    return False


def make_atmospheric_backdrop(dest_png: Path, scene_index: int = 1, mode: str = "cinema_story") -> Path:
    """
    Создаёт многослойный градиентный/текстурный вертикальный фон 1080x1920 вместо скучной
    одноцветной заглушки, если внешнее медиа или API недоступны.
    """
    promo = _is_promo_mode(mode)
    palettes = (
        [("#111827", "#1e3a8a", "#0f766e"), ("#0f172a", "#312e81", "#1d4ed8")]
        if promo
        else [("#0b1320", "#1c2541", "#3a506b"), ("#14111f", "#2b1e4a", "#5c2d50")]
    )
    c1, c2, c3 = palettes[(scene_index - 1) % len(palettes)]

    try:
        from PIL import Image, ImageDraw, ImageFilter  # type: ignore

        w, h = 1080, 1920
        img = Image.new("RGB", (w, h), c1)
        draw = ImageDraw.Draw(img)

        # Плавный вертикальный градиент
        r1, g1, b1 = tuple(int(c1[i : i + 2], 16) for i in (1, 3, 5))
        r2, g2, b2 = tuple(int(c2[i : i + 2], 16) for i in (1, 3, 5))
        for y in range(h):
            t = y / max(1, h - 1)
            rr = int(r1 + (r2 - r1) * t)
            gg = int(g1 + (g2 - g1) * t)
            bb = int(b1 + (b2 - b1) * t)
            draw.line([(0, y), (w, y)], fill=(rr, gg, bb))

        # Мягкое световое пятно и тонкая рамка
        glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glow)
        cx = int(w * (0.35 if scene_index % 2 else 0.65))
        cy = int(h * 0.42)
        er, eg, eb = tuple(int(c3[i : i + 2], 16) for i in (1, 3, 5))
        for rad, alpha in [(420, 38), (280, 56), (150, 75)]:
            gdraw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=(er, eg, eb, alpha))
        glow = glow.filter(ImageFilter.GaussianBlur(radius=45))
        img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")

        fdraw = ImageDraw.Draw(img)
        fdraw.rectangle((48, 96, w - 48, h - 96), outline=(255, 255, 255), width=2)
        img.save(dest_png, format="PNG")
        return dest_png
    except Exception:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"gradients=s=1080x1920:c0={c1}:c1={c2}:speed=0.2",
                "-frames:v",
                "1",
                str(dest_png),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if not dest_png.exists():
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c={c2}:s=1080x1920:d=1",
                    "-frames:v",
                    "1",
                    str(dest_png),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        return dest_png


def prepare_scene_assets(
    scenes: List[Dict[str, Any]],
    media_urls: List[str],
    work_dir: Path,
    mode: str = "cinema_story",
    ai_video_scenes: Optional[int] = None,
    max_images: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Возвращает список словарей по сценам:
      {"kind": "video" | "image", "path": Path, "source": str}
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    video_quota = DEFAULT_AI_VIDEO_SCENES if ai_video_scenes is None else max(0, int(ai_video_scenes))
    image_quota = DEFAULT_MAX_IMAGES if max_images is None else max(0, int(max_images))

    # Выбираем ключевые сцены под AI-видео (первая сцена — хук, при квоте >= 2 — ближе к кульминации)
    total_scenes = len(scenes)
    ai_video_indices = set()
    if video_quota > 0 and total_scenes > 0:
        ai_video_indices.add(0)
        if video_quota >= 2 and total_scenes >= 3:
            ai_video_indices.add(max(1, total_scenes - 2))

    used_video_count = 0
    used_image_count = 0
    results: List[Dict[str, Any]] = []

    for idx, sc in enumerate(scenes):
        scene_num = idx + 1
        prompt = (
            sc.get("visual_prompt")
            or sc.get("image_prompt")
            or sc.get("caption")
            or sc.get("voiceover")
            or "Cinematic vertical scene"
        )
        candidate_url = media_urls[idx % len(media_urls)] if media_urls else None

        # 1. Пробуем точечный AI-видеоакцент
        if idx in ai_video_indices and used_video_count < video_quota:
            out_vid = work_dir / f"ai_scene_{scene_num}.mp4"
            if generate_video_clip(
                prompt=str(prompt),
                out_mp4=out_vid,
                mode=mode,
                start_image_url=candidate_url,
            ):
                used_video_count += 1
                results.append({"kind": "video", "path": out_vid, "source": "ranvik_video"})
                continue

        # 2. Пробуем внешнее фото/медиа из media_urls
        if candidate_url:
            ext = ".mp4" if candidate_url.lower().split("?")[0].endswith(".mp4") else ".jpg"
            out_media = work_dir / f"user_media_{scene_num}{ext}"
            if _download_file(candidate_url, out_media):
                kind = "video" if ext == ".mp4" else "image"
                results.append({"kind": kind, "path": out_media, "source": "media_url"})
                continue

        # 3. Генерируем картинку через ideogram-4-6 в пределах квоты
        if used_image_count < image_quota:
            out_img = work_dir / f"ideogram_{scene_num}.png"
            if generate_image_ideogram(prompt=str(prompt), out_path=out_img, mode=mode):
                used_image_count += 1
                results.append({"kind": "image", "path": out_img, "source": IMAGE_MODEL})
                continue

        # 4. Атмосферный фоллбэк-фон вместо однотонного прямоугольника
        out_bg = work_dir / f"backdrop_{scene_num}.png"
        make_atmospheric_backdrop(out_bg, scene_index=scene_num, mode=mode)
        results.append({"kind": "image", "path": out_bg, "source": "atmospheric_backdrop"})

    return results
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

RANVIK_BASE_URL = os.getenv("RANVIK_BASE_URL", "https://api.ranvik.ru/v1").rstrip("/")
IMAGE_MODEL = os.getenv("RANVIK_IMAGE_MODEL", "ideogram-4-6").strip()
VIDEO_PRIMARY_MODEL = os.getenv("RANVIK_VIDEO_MODEL", "luma-ray-32").strip()
VIDEO_FALLBACK_MODEL = os.getenv("RANVIK_VIDEO_FALLBACK_MODEL", "gemini-omni-flash-1-2").strip()

DEFAULT_AI_VIDEO_SCENES = int(os.getenv("RANVIK_AI_SCENES", "1"))
DEFAULT_MAX_IMAGES = int(os.getenv("RANVIK_MAX_IMAGES", "6"))


def _get_api_key() -> str:
    return (
        os.getenv("RANVIK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()


def _is_promo_mode(mode: str) -> bool:
    return str(mode or "").strip().lower() in {"promo", "promo_link", "commercial", "ad"}


def _http_json_request(
    url: str,
    api_key: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 60,
) -> Optional[Dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="ignore")[:300]
        print(f"[media_fetcher] HTTP {exc.code} on {url}: {err_txt}")
        return None
    except Exception as exc:
        print(f"[media_fetcher] Request error on {url}: {exc}")
        return None


def _download_file(url: str, dest: Path, timeout: int = 90) -> bool:
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "*/*",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = resp.read()
        if not content or len(content) < 512:
            return False
        dest.write_bytes(content)
        return True
    except Exception as exc:
        print(f"[media_fetcher] Download failed ({url}): {exc}")
        return False


def _extract_media_url(obj: Any) -> Optional[str]:
    if isinstance(obj, str) and obj.startswith(("http://", "https://")):
        return obj
    if isinstance(obj, dict):
        for key in ("url", "video_url", "image_url", "output_url", "download_url"):
            val = obj.get(key)
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                return val
        for nested_key in ("data", "result", "output", "outputs", "task"):
            nested = obj.get(nested_key)
            found = _extract_media_url(nested)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _extract_media_url(item)
            if found:
                return found
    return None


def _poll_async_task(task_id: str, api_key: str, max_wait_sec: int = 150) -> Optional[str]:
    deadline = time.monotonic() + max_wait_sec
    poll_url = f"{RANVIK_BASE_URL}/tasks/{task_id}"
    while time.monotonic() < deadline:
        time.sleep(4)
        res = _http_json_request(poll_url, api_key=api_key, method="GET", timeout=30)
        if not res:
            continue
        status = str(
            res.get("status")
            or (res.get("data") or {}).get("status")
            if isinstance(res.get("data"), dict)
            else res.get("status") or ""
        ).lower()

        url = _extract_media_url(res)
        if url and status not in {"failed", "error", "cancelled", "canceled"}:
            return url

        if status in {"failed", "error", "cancelled", "canceled"}:
            print(f"[media_fetcher] Task {task_id} finished with status={status}")
            return None
    print(f"[media_fetcher] Task {task_id} timed out after {max_wait_sec}s")
    return None


def generate_image_ideogram(prompt: str, out_path: Path, mode: str = "cinema_story") -> bool:
    api_key = _get_api_key()
    clean_prompt = " ".join(str(prompt or "").split()).strip()
    if not api_key or not clean_prompt:
        return False

    promo = _is_promo_mode(mode)
    style_hint = (
        "clean commercial product photography, studio lighting, crisp details, vertical 9:16"
        if promo
        else "cinematic vertical frame, moody film lighting, rich atmosphere, depth of field, 9:16"
    )
    full_prompt = f"{clean_prompt}, {style_hint}"

    resolution = os.getenv("IDEOGRAM_RESOLUTION", "1k").strip()
    quality = os.getenv("IDEOGRAM_QUALITY", "very_low").strip()

    try:
        from openai import OpenAI  # type: ignore

        client = OpenAI(api_key=api_key, base_url=RANVIK_BASE_URL)
        resp = client.images.generate(
            model=IMAGE_MODEL,
            prompt=full_prompt,
            aspect_ratio="9:16",
            background="opaque",
            enable_prompt_expansion=False,
            quality=quality,
            resolution=resolution,
        )
        url = None
        if getattr(resp, "data", None):
            first = resp.data[0]
            url = getattr(first, "url", None) or (first.get("url") if isinstance(first, dict) else None)
        if url and _download_file(url, out_path):
            return True
    except Exception as exc:
        print(f"[media_fetcher] OpenAI SDK image call fallback to HTTP: {exc}")

    data = _http_json_request(
        f"{RANVIK_BASE_URL}/images/generations",
        api_key=api_key,
        method="POST",
        payload={
            "model": IMAGE_MODEL,
            "prompt": full_prompt,
            "aspect_ratio": "9:16",
            "background": "opaque",
            "enable_prompt_expansion": False,
            "quality": quality,
            "resolution": resolution,
        },
        timeout=90,
    )
    if not data:
        return False

    url = _extract_media_url(data)
    if url:
        return _download_file(url, out_path)

    task_id = data.get("id") or data.get("task_id") or (data.get("data") or {}).get("id")
    if task_id:
        polled_url = _poll_async_task(str(task_id), api_key=api_key)
        if polled_url:
            return _download_file(polled_url, out_path)
    return False


def generate_video_clip(
    prompt: str,
    out_mp4: Path,
    mode: str = "cinema_story",
    start_image_url: Optional[str] = None,
) -> bool:
    api_key = _get_api_key()
    clean_prompt = " ".join(str(prompt or "").split()).strip()
    if not api_key or not clean_prompt:
        return False

    promo = _is_promo_mode(mode)
    motion_hint = (
        "smooth commercial camera push-in, clean product focus, vertical 9:16"
        if promo
        else "cinematic slow camera movement, atmospheric lighting, natural motion, vertical 9:16"
    )
    full_prompt = f"{clean_prompt}, {motion_hint}"

    luma_res = os.getenv("LUMA_RESOLUTION", "360p").strip() or "360p"
    luma_dur = os.getenv("LUMA_DURATION", "5s").strip() or "5s"

    luma_payload: Dict[str, Any] = {
        "model": VIDEO_PRIMARY_MODEL,
        "prompt": full_prompt,
        "type": "video",
        "aspect_ratio": "9:16",
        "video": {
            "resolution": luma_res,
            "duration": luma_dur,
            "hdr": False,
            "loop": False,
        },
    }
    if start_image_url and start_image_url.startswith(("http://", "https://")):
        luma_payload["video"]["start_frame"] = {"url": start_image_url}

    res_luma = _http_json_request(
        f"{RANVIK_BASE_URL}/videos/generations",
        api_key=api_key,
        method="POST",
        payload=luma_payload,
        timeout=90,
    )
    if res_luma:
        direct_url = _extract_media_url(res_luma)
        if direct_url and _download_file(direct_url, out_mp4):
            return True
        task_id = res_luma.get("id") or res_luma.get("task_id") or (res_luma.get("data") or {}).get("id")
        if task_id:
            polled = _poll_async_task(str(task_id), api_key=api_key)
            if polled and _download_file(polled, out_mp4):
                return True

    gemini_inputs: Dict[str, Any] = {
        "referenceImages": [],
        "frameImages": [],
        "video": "",
        "referenceVideos": [],
    }
    if start_image_url and start_image_url.startswith(("http://", "https://")):
        gemini_inputs["frameImages"] = [{"image": start_image_url, "frame": "first"}]

    gemini_payload: Dict[str, Any] = {
        "model": VIDEO_FALLBACK_MODEL,
        "positivePrompt": full_prompt,
        "width": 360,
        "height": 640,
        "duration": 5,
        "numberResults": 1,
        "outputType": "URL",
        "outputFormat": "MP4",
        "outputQuality": 90,
        "inputs": gemini_inputs,
        "settings": {"temperature": 1.0, "topP": 0.95},
    }

    res_gem = _http_json_request(
        f"{RANVIK_BASE_URL}/videos/generations",
        api_key=api_key,
        method="POST",
        payload=gemini_payload,
        timeout=90,
    )
    if res_gem:
        direct_url = _extract_media_url(res_gem)
        if direct_url and _download_file(direct_url, out_mp4):
            return True
        task_id = res_gem.get("id") or res_gem.get("task_id") or (res_gem.get("data") or {}).get("id")
        if task_id:
            polled = _poll_async_task(str(task_id), api_key=api_key)
            if polled and _download_file(polled, out_mp4):
                return True

    return False


def make_atmospheric_backdrop(dest_png: Path, scene_index: int = 1, mode: str = "cinema_story") -> Path:
    promo = _is_promo_mode(mode)
    palettes = (
        [("#111827", "#1e3a8a", "#0f766e"), ("#0f172a", "#312e81", "#1d4ed8")]
        if promo
        else [("#0b1320", "#1c2541", "#3a506b"), ("#14111f", "#2b1e4a", "#5c2d50")]
    )
    c1, c2, c3 = palettes[(scene_index - 1) % len(palettes)]

    try:
        from PIL import Image, ImageDraw, ImageFilter  # type: ignore

        w, h = 1080, 1920
        img = Image.new("RGB", (w, h), c1)
        draw = ImageDraw.Draw(img)

        r1, g1, b1 = tuple(int(c1[i : i + 2], 16) for i in (1, 3, 5))
        r2, g2, b2 = tuple(int(c2[i : i + 2], 16) for i in (1, 3, 5))
        for y in range(h):
            t = y / max(1, h - 1)
            rr = int(r1 + (r2 - r1) * t)
            gg = int(g1 + (g2 - g1) * t)
            bb = int(b1 + (b2 - b1) * t)
            draw.line([(0, y), (w, y)], fill=(rr, gg, bb))

        glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glow)
        cx = int(w * (0.35 if scene_index % 2 else 0.65))
        cy = int(h * 0.42)
        er, eg, eb = tuple(int(c3[i : i + 2], 16) for i in (1, 3, 5))
        for rad, alpha in [(420, 38), (280, 56), (150, 75)]:
            gdraw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=(er, eg, eb, alpha))
        glow = glow.filter(ImageFilter.GaussianBlur(radius=45))
        img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")

        fdraw = ImageDraw.Draw(img)
        fdraw.rectangle((48, 96, w - 48, h - 96), outline=(255, 255, 255), width=2)
        img.save(dest_png, format="PNG")
        return dest_png
    except Exception:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={c2}:s=1080x1920:d=1",
                "-frames:v",
                "1",
                str(dest_png),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return dest_png


def prepare_scene_assets(
    scenes: List[Dict[str, Any]],
    media_urls: List[str],
    work_dir: Path,
    mode: str = "cinema_story",
    ai_video_scenes: Optional[int] = None,
    max_images: Optional[int] = None,
) -> List[Dict[str, Any]]:
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    video_quota = DEFAULT_AI_VIDEO_SCENES if ai_video_scenes is None else max(0, int(ai_video_scenes))
    image_quota = DEFAULT_MAX_IMAGES if max_images is None else max(0, int(max_images))

    total_scenes = len(scenes)
    ai_video_indices = set()
    if video_quota > 0 and total_scenes > 0:
        ai_video_indices.add(0)
        if video_quota >= 2 and total_scenes >= 3:
            ai_video_indices.add(max(1, total_scenes - 2))

    used_video_count = 0
    used_image_count = 0
    results: List[Dict[str, Any]] = []

    for idx, sc in enumerate(scenes):
        scene_num = idx + 1
        prompt = (
            sc.get("visual_prompt")
            or sc.get("image_prompt")
            or sc.get("caption")
            or sc.get("voiceover")
            or "Cinematic vertical scene"
        )
        candidate_url = media_urls[idx % len(media_urls)] if media_urls else None

        if idx in ai_video_indices and used_video_count < video_quota:
            out_vid = work_dir / f"ai_scene_{scene_num}.mp4"
            if generate_video_clip(
                prompt=str(prompt),
                out_mp4=out_vid,
                mode=mode,
                start_image_url=candidate_url,
            ):
                used_video_count += 1
                results.append({"type": "video", "kind": "video", "path": str(out_vid), "source": "ranvik_video"})
                continue

        if candidate_url:
            ext = ".mp4" if candidate_url.lower().split("?")[0].endswith(".mp4") else ".jpg"
            out_media = work_dir / f"user_media_{scene_num}{ext}"
            if _download_file(candidate_url, out_media):
                kind = "video" if ext == ".mp4" else "image"
                results.append({"type": kind, "kind": kind, "path": str(out_media), "source": "media_url"})
                continue

        if used_image_count < image_quota:
            out_img = work_dir / f"ideogram_{scene_num}.png"
            if generate_image_ideogram(prompt=str(prompt), out_path=out_img, mode=mode):
                used_image_count += 1
                results.append({"type": "image", "kind": "image", "path": str(out_img), "source": IMAGE_MODEL})
                continue

        out_bg = work_dir / f"backdrop_{scene_num}.png"
        make_atmospheric_backdrop(out_bg, scene_index=scene_num, mode=mode)
        results.append({"type": "image", "kind": "image", "path": str(out_bg), "source": "atmospheric_backdrop"})

    return results
