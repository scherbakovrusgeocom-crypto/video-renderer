import os
import urllib.request
import requests
from PIL import Image, ImageDraw, ImageFont


def _load_font(size=54):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _download_file(url, out_path):
    headers = {"User-Agent": "Mozilla/5.0"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as resp, open(out_path, "wb") as f:
        f.write(resp.read())
    if not os.path.exists(out_path) or os.path.getsize(out_path) < 1024:
        return False
    try:
        with Image.open(out_path) as im:
            im.verify()
        return True
    except Exception:
        return False


def _fetch_pexels_photos(query, count, out_dir):
    api_key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not api_key or not query:
        return []
    urls = []
    try:
        resp = requests.get(
            "https://api.pexels.com/v1/search",
            headers={"Authorization": api_key},
            params={"query": query, "per_page": max(count, 4), "orientation": "portrait"},
            timeout=20,
        )
        if resp.status_code == 200:
            data = resp.json()
            for photo in data.get("photos", []):
                src = photo.get("src") or {}
                u = src.get("large2x") or src.get("large") or src.get("portrait")
                if u:
                    urls.append(u)
    except Exception as e:
        print(f"Pexels search skipped: {e}")

    saved = []
    for idx, u in enumerate(urls[:count]):
        p = os.path.join(out_dir, f"pexels_{idx}.jpg")
        if _download_file(u, p):
            saved.append(p)
    return saved


def _make_themed_background(idx, title, out_path):
    palettes = [
        ((15, 32, 39), (32, 58, 67), (44, 83, 100), (240, 180, 41)),
        ((20, 30, 48), (36, 59, 85), (56, 92, 128), (100, 210, 255)),
        ((28, 25, 23), (68, 52, 38), (110, 82, 54), (251, 191, 36)),
        ((17, 24, 39), (30, 58, 95), (29, 78, 216), (147, 197, 253)),
    ]
    c_top, c_mid, c_bot, accent = palettes[idx % len(palettes)]
    w, h = 1080, 1920
    img = Image.new("RGB", (w, h), c_top)
    draw = ImageDraw.Draw(img)

    for y in range(h):
        t = y / float(h - 1)
        if t < 0.5:
            k = t * 2.0
            r = int(c_top[0] + (c_mid[0] - c_top[0]) * k)
            g = int(c_top[1] + (c_mid[1] - c_top[1]) * k)
            b = int(c_top[2] + (c_mid[2] - c_top[2]) * k)
        else:
            k = (t - 0.5) * 2.0
            r = int(c_mid[0] + (c_bot[0] - c_mid[0]) * k)
            g = int(c_mid[1] + (c_bot[1] - c_mid[1]) * k)
            b = int(c_mid[2] + (c_bot[2] - c_mid[2]) * k)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    # Декоративные полосы/рамка в стиле мужского канала
    draw.rectangle([70, 220, w - 70, 230], fill=accent)
    draw.rectangle([70, h - 240, w - 70, h - 230], fill=accent)

    font = _load_font(48)
    label = (title or "СКЛАД МУЖИКА").strip()[:42]
    bbox = draw.textbbox((0, 0), label, font=font)
    tw = bbox[2] - bbox[0]
    draw.text(((w - tw) // 2, 260), label, fill=(245, 245, 245), font=font)

    img.save(out_path, "JPEG", quality=92)
    return out_path


def prepare_media(payload, scenes_count, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    needed = max(scenes_count, 4)
    collected = []

    raw_urls = payload.get("media_urls") if isinstance(payload.get("media_urls"), list) else []
    for idx, u in enumerate(raw_urls):
        if isinstance(u, str) and u.startswith("http"):
            p = os.path.join(out_dir, f"user_media_{idx}.jpg")
            if _download_file(u, p):
                collected.append(p)

    if len(collected) < needed:
        scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
        query = scenario.get("title") or payload.get("source_input") or "fishing"
        pexels_files = _fetch_pexels_photos(query, needed - len(collected), out_dir)
        collected.extend(pexels_files)

    title = ""
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    title = scenario.get("title") or payload.get("source_input") or "Склад Мужика"

    idx = 0
    while len(collected) < needed:
        bg_path = os.path.join(out_dir, f"bg_{idx}.jpg")
        _make_themed_background(idx, title, bg_path)
        collected.append(bg_path)
        idx += 1

    return collected
