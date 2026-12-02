import os
import re
import urllib.parse
import urllib.request
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont


def _load_font(size=52):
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


def _build_en_prompt(scene, title, source_input):
    parts = []
    if isinstance(scene, dict):
        for k in ("visual_prompt", "caption", "voiceover"):
            v = scene.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
    for v in (title, source_input):
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())

    combined = " ".join(parts).lower()
    tags = []
    kw_map = [
        ("рыбал", "fishing at sunrise on calm lake, fishing rod, atmospheric outdoor"),
        ("лещ", "river fishing early morning mist, angling scene, natural light"),
        ("удоч", "fishing rod by water at dawn, peaceful nature"),
        ("рассвет", "golden sunrise over misty water, cinematic outdoor"),
        ("туман", "morning mist over lake and reeds, moody atmosphere"),
        ("лодк", "small boat on tranquil water at dawn, outdoor adventure"),
        ("лес", "sunbeams through morning forest trees, nature"),
        ("река", "flowing river in nature landscape, crisp daylight"),
        ("мотор", "mechanical engine detail in garage workshop, dramatic lighting"),
        ("авто", "car driving on open road at dusk, cinematic"),
    ]
    for ru_w, en_t in kw_map:
        if ru_w in combined:
            tags.append(en_t)

    if not tags:
        clean = " ".join(re.findall(r"[A-Za-z0-9]+", " ".join(parts))[:8]).strip()
        if clean:
            tags.append(clean)
        else:
            tags.append("dramatic nature landscape at sunrise, cinematic vertical framing")

    return f"{tags[0]}, vertical 9:16 composition, high detail, clean framing"


def _build_search_queries(scene, title, source_input):
    combined = " ".join([
        str((scene or {}).get("visual_prompt") or "") if isinstance(scene, dict) else "",
        str((scene or {}).get("caption") or "") if isinstance(scene, dict) else "",
        str(title or ""),
        str(source_input or ""),
    ]).lower()

    queries = []
    for ru_w, q in [
        ("рыбал", "fishing sunrise lake"),
        ("лещ", "fishing rod water"),
        ("рассвет", "sunrise nature"),
        ("туман", "misty lake"),
        ("лес", "forest morning"),
        ("река", "river nature"),
    ]:
        if ru_w in combined and q not in queries:
            queries.append(q)

    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", combined)
    if words:
        short_q = " ".join(words[:4])
        if short_q not in queries:
            queries.append(short_q)

    for fallback_q in ["nature sunrise", "outdoor landscape"]:
        if fallback_q not in queries:
            queries.append(fallback_q)
    return queries[:5]


def _verify_image(path):
    if not os.path.exists(path) or os.path.getsize(path) < 2048:
        return False
    try:
        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:
        return False


def _download_file(url, out_path, is_video=False):
    headers = {"User-Agent": "Mozilla/5.0"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp, open(out_path, "wb") as f:
        f.write(resp.read())
    if not os.path.exists(out_path) or os.path.getsize(out_path) < 2048:
        return False
    if is_video:
        return True
    return _verify_image(out_path)


def _generate_cloudflare_image(prompt, out_path):
    acc_id = os.environ.get("CF_ACCOUNT_ID", "").strip()
    api_token = os.environ.get("CF_API_TOKEN", "").strip()
    if not acc_id or not api_token:
        return False

    url = f"https://api.cloudflare.com/client/v4/accounts/{acc_id}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "prompt": prompt,
        "width": 768,
        "height": 1344,
        "steps": 4,
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=45)
        if r.status_code != 200:
            print(f"Cloudflare AI HTTP {r.status_code}: {r.text[:200]}")
            return False
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "image" in ctype or r.content[:2] == b"\xff\xd8" or r.content[:8] == b"\x89PNG\r\n\x1a\n":
            with open(out_path, "wb") as f:
                f.write(r.content)
            return _verify_image(out_path)
        data = r.json()
        b64 = ((data.get("result") or {}).get("image")) if isinstance(data, dict) else None
        if b64:
            import base64
            with open(out_path, "wb") as f:
                f.write(base64.b64decode(b64))
            return _verify_image(out_path)
    except Exception as e:
        print(f"Cloudflare AI error: {e}")
    return False


def _generate_pollinations_image(prompt, out_path):
    encoded = urllib.parse.quote(prompt[:400])
    url = f"https://image.pollinations.ai/prompt/{encoded}?width=768&height=1344&nologo=true"
    try:
        if _download_file(url, out_path, is_video=False):
            return True
    except Exception as e:
        print(f"Pollinations error: {e}")
    return False


def _fetch_pixabay_media(queries, out_dir, scene_idx):
    api_key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not api_key:
        return None

    for q in queries:
        try:
            r = requests.get(
                "https://pixabay.com/api/",
                params={
                    "key": api_key,
                    "q": q,
                    "image_type": "photo",
                    "per_page": 5,
                    "safesearch": "true",
                },
                timeout=20,
            )
            if r.status_code == 200:
                hits = r.json().get("hits") or []
                for h in hits:
                    u = h.get("largeImageURL") or h.get("webformatURL")
                    if u:
                        p = os.path.join(out_dir, f"scene_{scene_idx}_pixabay.jpg")
                        if _download_file(u, p, is_video=False):
                            print(f"Scene {scene_idx}: Pixabay photo OK for {q!r}")
                            return {"type": "image", "path": p}
        except Exception as e:
            print(f"Scene {scene_idx}: Pixabay error for {q!r}: {e}")
    return None


def _make_rich_scene_card(scene_idx, scene, title, out_path):
    palettes = [
        ((10, 22, 36), (26, 54, 84), (217, 119, 6), (251, 191, 36)),
        ((13, 31, 38), (27, 56, 66), (13, 148, 136), (94, 234, 212)),
        ((24, 24, 27), (55, 65, 81), (180, 83, 9), (253, 224, 71)),
        ((17, 24, 39), (30, 58, 138), (2, 132, 199), (125, 211, 252)),
    ]
    c_top, c_mid, c_accent, c_glow = palettes[scene_idx % len(palettes)]
    w, h = 1080, 1920
    img = Image.new("RGB", (w, h), c_top)
    draw = ImageDraw.Draw(img)

    for y in range(h):
        t = y / float(h - 1)
        if t < 0.55:
            k = t / 0.55
            r = int(c_top[0] + (c_mid[0] - c_top[0]) * k)
            g = int(c_top[1] + (c_mid[1] - c_top[1]) * k)
            b = int(c_top[2] + (c_mid[2] - c_top[2]) * k)
        else:
            k = (t - 0.55) / 0.45
            r = int(c_mid[0] + (c_accent[0] - c_mid[0]) * k * 0.5)
            g = int(c_mid[1] + (c_accent[1] - c_mid[1]) * k * 0.5)
            b = int(c_mid[2] + (c_accent[2] - c_mid[2]) * k * 0.5)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    cy = int(h * (0.33 + 0.08 * (scene_idx % 3)))
    gdraw.ellipse([120, cy - 280, w - 120, cy + 280], fill=(c_glow[0], c_glow[1], c_glow[2], 65))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=95))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle([64, 150, w - 64, h - 150], radius=36, outline=c_glow, width=3)

    badge_font = _load_font(34)
    sc_num = scene.get("scene_number") if isinstance(scene, dict) else (scene_idx + 1)
    badge = f"СЦЕНА {sc_num}"
    bb = draw.textbbox((0, 0), badge, font=badge_font)
    bw = bb[2] - bb[0] + 44
    bh = bb[3] - bb[1] + 22
    bx = (w - bw) // 2
    by = 195
    draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=18, fill=c_accent)
    draw.text((bx + 22, by + 9), badge, fill=(255, 255, 255), font=badge_font)

    title_font = _load_font(52)
    t_str = (title or "СКЛАД МУЖИКА").strip().upper()[:36]
    tb = draw.textbbox((0, 0), t_str, font=title_font)
    tw = tb[2] - tb[0]
    draw.text(((w - tw) // 2, 280), t_str, fill=(255, 255, 255), font=title_font)

    vp_raw = ""
    if isinstance(scene, dict):
        vp_raw = str(scene.get("visual_prompt") or scene.get("caption") or "").strip()
    if vp_raw:
        vp_font = _load_font(38)
        words = vp_raw.split()
        lines = []
        cur = ""
        for word in words:
            cand = (cur + " " + word).strip()
            if len(cand) <= 28:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                cur = word
                if len(lines) >= 4:
                    break
        if len(lines) < 4 and cur:
            lines.append(cur)

        y_cur = int(h * 0.44)
        for line in lines:
            lb = draw.textbbox((0, 0), line, font=vp_font)
            lw = lb[2] - lb[0]
            draw.text(((w - lw) // 2, y_cur), line, fill=(235, 240, 248), font=vp_font)
            y_cur += 54

    img.save(out_path, "JPEG", quality=92)
    return {"type": "image", "path": out_path}


def prepare_scene_media(payload, scenes, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    title = scenario.get("title") or payload.get("source_input") or "Склад Мужика"
    source_input = payload.get("source_input") or ""

    user_assets = []
    raw_urls = payload.get("media_urls") if isinstance(payload.get("media_urls"), list) else []
    for idx, u in enumerate(raw_urls):
        if isinstance(u, str) and u.startswith("http"):
            is_vid = any(ext in u.lower() for ext in (".mp4", ".mov", ".webm"))
            ext = ".mp4" if is_vid else ".jpg"
            p = os.path.join(out_dir, f"user_media_{idx}{ext}")
            if _download_file(u, p, is_video=is_vid):
                user_assets.append({"type": "video" if is_vid else "image", "path": p})

    results = []
    for idx, sc in enumerate(scenes):
        if idx < len(user_assets):
            results.append(user_assets[idx])
            continue

        prompt = _build_en_prompt(sc, title, source_input)
        queries = _build_search_queries(sc, title, source_input)

        cf_path = os.path.join(out_dir, f"scene_{idx}_cf.jpg")
        if _generate_cloudflare_image(prompt, cf_path):
            print(f"Scene {scene_idx}: Cloudflare AI image OK" if False else f"Scene {idx}: Cloudflare AI image OK")
            results.append({"type": "image", "path": cf_path})
            continue

        poll_path = os.path.join(out_dir, f"scene_{idx}_poll.jpg")
        if _generate_pollinations_image(prompt, poll_path):
            print(f"Scene {idx}: Pollinations image OK")
            results.append({"type": "image", "path": poll_path})
            continue

        pix_item = _fetch_pixabay_media(queries, out_dir, idx)
        if pix_item:
            results.append(pix_item)
            continue

        card_path = os.path.join(out_dir, f"scene_{idx}_card.jpg")
        results.append(_make_rich_scene_card(idx, sc, title, card_path))

    return results