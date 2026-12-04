import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path
import requests

RANVIK_BASE_URL = "https://api.ranvik.ru/v1"


def clean_prompt(text: str) -> str:
    s = str(text or "")
    s = re.sub(r"[{}\[\]`]", " ", s)
    s = re.sub(r"\b(scene_number|visual_prompt|voiceover|caption|title)\s*:\s*", " ", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def expand_raw_topic_via_ranvik(raw_text: str) -> dict | None:
    """Если пришел сырой текст без готовых сцен, превращает его в удерживающий сценарий из 6 сцен."""
    api_key = os.getenv("RANVIK_API_KEY", "").strip()
    if not api_key or not raw_text.strip():
        return None

    llm_model = os.getenv("RANVIK_LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    system_prompt = (
        "Ты сценарист вирусных вертикальных видео (Shorts/Reels) на 45-55 секунд. "
        "Верни СТРОГО валидный JSON без markdown с полями: "
        '{"title": "...", "scenes": [{"scene_number": 1, "duration_sec": 8, '
        '"caption": "КОРОТКИЙ ТИТР ДО 38 СИМВОЛОВ", '
        '"voiceover": "Живая русская речь диктора без скобок и тегов.", '
        '"visual_prompt": "Cinematic vertical 9:16 shot in English, high detail, no text"}]}. '
        "Сделай ровно 6 сцен. Сцена 1 — мощный цепляющий хук без приветствий."
    )
    try:
        resp = requests.post(
            f"{RANVIK_BASE_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": llm_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": raw_text[:2500]},
                ],
                "temperature": 0.7,
            },
            timeout=35,
        )
        if resp.status_code >= 400:
            print(f"[media_fetcher] Ranvik LLM HTTP {resp.status_code}: {resp.text[:200]}")
            return None
        content = (((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
        content = re.sub(r"^```(?:json)?|```$", "", content.strip(), flags=re.M).strip()
        parsed = json.loads(content)
        if isinstance(parsed, dict) and isinstance(parsed.get("scenes"), list) and parsed["scenes"]:
            print(f"[media_fetcher] Expanded script via Ranvik LLM: {len(parsed['scenes'])} scenes")
            return parsed
    except Exception as exc:
        print(f"[media_fetcher] Ranvik LLM expand skipped: {exc}")
    return None


def _download_binary(url: str, dest: Path, min_bytes: int = 2000) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=45) as resp, open(dest, "wb") as f:
            f.write(resp.read())
        return dest.exists() and dest.stat().st_size >= min_bytes
    except Exception as exc:
        print(f"[media_fetcher] Download failed ({url}): {exc}")
        return False


def _extract_video_url(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    items = data.get("data")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        for k in ("url", "video_url", "output_url"):
            if isinstance(items[0].get(k), str) and items[0][k].startswith("http"):
                return items[0][k]
    for k in ("url", "video_url", "output_url"):
        if isinstance(data.get(k), str) and data[k].startswith("http"):
            return data[k]
    output = data.get("output")
    if isinstance(output, dict):
        for k in ("url", "video_url"):
            if isinstance(output.get(k), str) and output[k].startswith("http"):
                return output[k]
    elif isinstance(output, list) and output and isinstance(output[0], str) and output[0].startswith("http"):
        return output[0]
    return ""


def generate_ranvik_video(prompt: str, image_url: str, dest_mp4: Path, duration_sec: int = 5) -> bool:
    api_key = os.getenv("RANVIK_API_KEY", "").strip()
    if not api_key:
        return False

    model = os.getenv("RANVIK_VIDEO_MODEL", "gemini-omni-flash-1-2").strip() or "gemini-omni-flash-1-2"
    clean_p = clean_prompt(prompt) or "Cinematic vertical video, dramatic lighting, smooth camera motion"
    full_prompt = f"{clean_p}. Vertical 9:16 composition, cinematic lighting, high detail, smooth motion, no text."

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "prompt": full_prompt[:600],
        "aspect_ratio": "9:16",
        "duration": max(4, min(int(duration_sec), 8)),
    }
    if image_url and image_url.startswith("http"):
        payload["image"] = image_url
        payload["image_url"] = image_url

    try:
        print(f"[media_fetcher] Ranvik video submit: model={model}, image_to_video={bool(image_url)}")
        resp = requests.post(
            f"{RANVIK_BASE_URL}/videos/generations",
            headers=headers,
            json=payload,
            timeout=30,
        )
        if resp.status_code >= 400:
            print(f"[media_fetcher] Ranvik video HTTP {resp.status_code}: {resp.text[:300]}")
            return False

        body = resp.json()
        direct_url = _extract_video_url(body)
        if direct_url:
            return _download_binary(direct_url, dest_mp4, min_bytes=20000)

        data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}
        task_id = body.get("id") or body.get("task_id") or data_obj.get("id")
        if not task_id:
            print(f"[media_fetcher] Ranvik no task_id: {str(body)[:300]}")
            return False

        deadline = time.time() + 210
        while time.time() < deadline:
            time.sleep(6)
            poll = requests.get(
                f"{RANVIK_BASE_URL}/tasks/{task_id}",
                headers=headers,
                timeout=25,
            )
            if poll.status_code >= 400:
                print(f"[media_fetcher] Ranvik poll HTTP {poll.status_code}: {poll.text[:200]}")
                return False

            pdata = poll.json()
            status = str(pdata.get("status") or pdata.get("state") or "").lower()
            v_url = _extract_video_url(pdata)
            if v_url:
                print(f"[media_fetcher] Ranvik task {task_id} completed")
                return _download_binary(v_url, dest_mp4, min_bytes=20000)
            if status in ("failed", "error", "cancelled", "canceled"):
                print(f"[media_fetcher] Ranvik task {task_id} failed: {str(pdata)[:300]}")
                return False

        print(f"[media_fetcher] Ranvik task {task_id} timeout")
        return False
    except Exception as exc:
        print(f"[media_fetcher] Ranvik exception: {exc}")
        return False


def make_fallback_image(dest_jpg: Path, idx: int) -> Path:
    palettes = [
        ("#0f2027", "#203a43"),
        ("#141e30", "#243b55"),
        ("#1f1c2c", "#3a3552"),
        ("#182848", "#2b4162"),
    ]
    c1, c2 = palettes[idx % len(palettes)]
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"color=c={c1}:s=1080x1920:d=1",
            "-f", "lavfi", "-i", f"color=c={c2}:s=1080x960:d=1",
            "-filter_complex", "[0:v][1:v]overlay=0:0,format=yuvj420p",
            "-frames:v", "1",
            str(dest_jpg),
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return dest_jpg


def prepare_scene_assets(scenes: list[dict], media_urls: list[str], work_dir: Path) -> list[dict]:
    assets_dir = work_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    valid_urls = [u.strip() for u in (media_urls or []) if isinstance(u, str) and u.strip().startswith("http")]
    try:
        ai_scenes_limit = max(0, int(os.getenv("RANVIK_AI_SCENES", "2")))
    except Exception:
        ai_scenes_limit = 2

    ai_indices = set()
    if ai_scenes_limit > 0 and scenes:
        ai_indices.add(0)
    if ai_scenes_limit > 1 and len(scenes) >= 3:
        ai_indices.add(len(scenes) - 2)
    elif ai_scenes_limit > 1 and len(scenes) == 2:
        ai_indices.add(1)

    results = []
    for idx, sc in enumerate(scenes):
        src_url = valid_urls[idx % len(valid_urls)] if valid_urls else ""
        prompt = sc.get("visual_prompt") or sc.get("caption") or sc.get("voiceover") or ""

        if idx in ai_indices:
            ai_mp4 = assets_dir / f"ai_scene_{idx}.mp4"
            if generate_ranvik_video(prompt, src_url, ai_mp4, duration_sec=5):
                results.append({"type": "video", "path": str(ai_mp4), "source": "ranvik_ai"})
                continue

        img_path = assets_dir / f"img_scene_{idx}.jpg"
        if src_url and _download_binary(src_url, img_path, min_bytes=1000):
            results.append({"type": "image", "path": str(img_path), "source": "media_url"})
        else:
            make_fallback_image(img_path, idx)
            results.append({"type": "image", "path": str(img_path), "source": "fallback"})

    return results
