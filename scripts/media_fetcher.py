import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path
import requests

RANVIK_BASE_URL = "https://api.ranvik.ru/v1"


def _clean_prompt(text: str) -> str:
    s = str(text or "")
    s = re.sub(r"[{}\[\]`]", " ", s)
    s = re.sub(r"\b(scene_number|visual_prompt|voiceover|caption|title)\s*:\s*", " ", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s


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
    if isinstance(items, list) and items:
        first = items[0]
        if isinstance(first, dict):
            for k in ("url", "video_url", "output_url"):
                if isinstance(first.get(k), str) and first[k].startswith("http"):
                    return first[k]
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
    result = data.get("result")
    if isinstance(result, dict):
        for k in ("url", "video_url", "output_url"):
            if isinstance(result.get(k), str) and result[k].startswith("http"):
                return result[k]
    return ""


def _poll_ranvik_task(task_id: str, headers: dict, dest_mp4: Path) -> bool:
    print(f"[media_fetcher] Ranvik task submitted: id={task_id}")
    deadline = time.time() + 240
    while time.time() < deadline:
        time.sleep(6)
        poll = requests.get(
            f"{RANVIK_BASE_URL}/tasks/{task_id}",
            headers=headers,
            timeout=25,
        )
        if poll.status_code >= 400:
            print(f"[media_fetcher] Ranvik poll HTTP {poll.status_code}: {poll.text[:250]}")
            return False

        pdata = poll.json()
        status = str(pdata.get("status") or pdata.get("state") or "").lower()
        v_url = _extract_video_url(pdata)
        if v_url:
            print(f"[media_fetcher] Ranvik task {task_id} succeeded")
            return _download_binary(v_url, dest_mp4, min_bytes=20000)
        if status in ("failed", "error", "cancelled", "canceled"):
            print(f"[media_fetcher] Ranvik task {task_id} failed: {str(pdata)[:400]}")
            return False

    print(f"[media_fetcher] Ranvik task {task_id} timed out")
    return False


def _generate_luma_ray_32(prompt: str, image_url: str, dest_mp4: Path, headers: dict) -> bool:
    res = os.getenv("LUMA_RESOLUTION", "360p").strip() or "360p"
    dur = os.getenv("LUMA_DURATION", "5s").strip() or "5s"
    if dur not in ("5s", "10s"):
        dur = "5s"
    if res not in ("360p", "540p", "720p", "1080p"):
        res = "360p"

    video_cfg = {
        "resolution": res,
        "duration": dur,
        "hdr": False,
        "loop": False,
    }
    if image_url and image_url.startswith("http"):
        video_cfg["start_frame"] = {"url": image_url}

    payload = {
        "model": "luma-ray-32",
        "prompt": prompt[:600],
        "type": "video",
        "aspect_ratio": "9:16",
        "video": video_cfg,
    }

    print(f"[media_fetcher] Luma Ray 3.2 submit: res={res}, dur={dur}, has_start_frame={bool(image_url)}")
    resp = requests.post(
        f"{RANVIK_BASE_URL}/videos/generations",
        headers=headers,
        json=payload,
        timeout=35,
    )
    if resp.status_code >= 400:
        print(f"[media_fetcher] Luma HTTP {resp.status_code}: {resp.text[:400]}")
        return False

    body = resp.json()
    direct_url = _extract_video_url(body)
    if direct_url:
        return _download_binary(direct_url, dest_mp4, min_bytes=20000)

    task_id = (
        body.get("id")
        or body.get("task_id")
        or ((body.get("data") or {}).get("id") if isinstance(body.get("data"), dict) else None)
    )
    if not task_id:
        print(f"[media_fetcher] Luma no task_id in response: {str(body)[:400]}")
        return False

    return _poll_ranvik_task(str(task_id), headers, dest_mp4)


def _generate_gemini_omni(prompt: str, image_url: str, dest_mp4: Path, headers: dict, duration_sec: int = 6) -> bool:
    model = os.getenv("RANVIK_VIDEO_MODEL", "gemini-omni-flash-1-2").strip() or "gemini-omni-flash-1-2"
    has_image = bool(image_url and image_url.startswith("http"))
    max_dur = 10 if has_image else 15
    dur = max(3, min(int(duration_sec), max_dur))
    width = int(os.getenv("RANVIK_WIDTH", "360"))
    height = int(os.getenv("RANVIK_HEIGHT", "640"))

    payload = {
        "model": model,
        "positivePrompt": prompt[:600],
        "width": width,
        "height": height,
        "duration": dur,
        "numberResults": 1,
        "outputType": "URL",
        "outputFormat": "MP4",
        "outputQuality": 90,
    }
    if has_image:
        payload["inputs"] = {
            "frameImages": [{"image": image_url, "frame": "first"}]
        }

    print(f"[media_fetcher] Gemini Omni submit: model={model}, size={width}x{height}, dur={dur}s")
    resp = requests.post(
        f"{RANVIK_BASE_URL}/videos/generations",
        headers=headers,
        json=payload,
        timeout=35,
    )
    if resp.status_code >= 400:
        print(f"[media_fetcher] Gemini Omni HTTP {resp.status_code}: {resp.text[:400]}")
        return False

    body = resp.json()
    direct_url = _extract_video_url(body)
    if direct_url:
        return _download_binary(direct_url, dest_mp4, min_bytes=20000)

    task_id = (
        body.get("id")
        or body.get("task_id")
        or ((body.get("data") or {}).get("id") if isinstance(body.get("data"), dict) else None)
    )
    if not task_id:
        print(f"[media_fetcher] Gemini Omni no task_id in response: {str(body)[:400]}")
        return False

    return _poll_ranvik_task(str(task_id), headers, dest_mp4)


def generate_ranvik_video(prompt: str, image_url: str, dest_mp4: Path, duration_sec: int = 6) -> bool:
    api_key = os.getenv("RANVIK_API_KEY", "").strip()
    if not api_key:
        print("[media_fetcher] RANVIK_API_KEY is empty, skipping Ranvik video generation")
        return False

    clean_p = _clean_prompt(prompt) or "Cinematic vertical video, dramatic lighting, smooth camera motion"
    full_prompt = f"{clean_p}. Vertical 9:16 composition, cinematic lighting, high detail, smooth motion."

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    preferred = os.getenv("RANVIK_VIDEO_MODEL", "luma-ray-32").strip().lower()
    try:
        if preferred == "luma-ray-32" or preferred == "luma":
            if _generate_luma_ray_32(full_prompt, image_url, dest_mp4, headers):
                return True
            return _generate_gemini_omni(full_prompt, image_url, dest_mp4, headers, duration_sec=duration_sec)
        else:
            if _generate_gemini_omni(full_prompt, image_url, dest_mp4, headers, duration_sec=duration_sec):
                return True
            return _generate_luma_ray_32(full_prompt, image_url, dest_mp4, headers)
    except Exception as exc:
        print(f"[media_fetcher] Ranvik exception: {exc}")
        return False


def expand_raw_topic_via_ranvik(topic: str) -> dict:
    return {}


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
        ai_scenes_limit = max(0, int(os.getenv("RANVIK_AI_SCENES", "1")))
    except Exception:
        ai_scenes_limit = 1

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
