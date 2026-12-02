import os
import re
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


def _build_queries(scene, title, source_input):
    raw_candidates = []
    if isinstance(scene, dict):
        for k in ("visual_prompt", "search_query", "caption", "voiceover"):
            val = scene.get(k)
            if isinstance(val, str) and val.strip():
                raw_candidates.append(val.strip())
    for val in (title, source_input):
        if isinstance(val, str) and val.strip():
            raw_candidates.append(val.strip())

    # Базовые англоязычные теги для Pexels (если сцена на русском или слишком длинная)
    mapped = []
    combined_ru = " ".join(raw_candidates).lower()
    ru_keywords = [
        ("рыбал", "fishing sunrise lake"),
        ("лещ", "fishing rod river morning"),
        ("удоч", "fishing rod water"),
        ("рассвет", "sunrise mist lake nature"),
        ("туман", "misty morning lake"),
        ("лодк", "fishing boat morning"),
        ("лес", "forest morning sunlight"),
        ("река", "river water nature"),
        ("мотор", "engine mechanic workshop"),
        ("авто", "car road night"),
    ]
    for ru_word, en_q in ru_keywords:
        if ru_word in combined_ru:
            mapped.append(en_q)

    cleaned = []
    for item in raw_candidates:
        # Убираем лишние символы и берем первые слова
        words = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", item)
        if words:
            short_q = " ".join(words[:5])
            cleaned.append(short_q)

    queries = []
    for q in mapped + cleaned + ["sunrise lake nature", "outdoor adventure"]:
        qn = q.strip()
        if qn and qn not in queries:
            queries.append(qn)
    return queries[:6]


def _download_media(url, out_path, is_video=False):
    headers = {"User-Agent": "Mozilla/5.0"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp, open(out_path, "wb") as f:
        f.write(resp.read())
    if not os.path.exists(out_path) or os.path.getsize(out_path) < 2048:
        return False
    if is_video:
        return True
    try:
        with Image.open(out_path) as im:
            im.verify()
        return True
    except Exception:
        return False


def _fetch_pexels_for_scene(scene_idx, queries, out_dir):
    api_key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not api_key:
        return None

    headers = {"Authorization": api_key}
    for q in queries:
        # 1. Сначала пробуем найти вертикальный видеоклип на Pexels
        try:
            r_vid = requests.get(
                "https://api.pexels.com/videos/search",
                headers=headers,
                params={"query": q, "per_page": 4, "orientation": "portrait"},
                timeout=20,
            )
            if r_vid.status_code == 200:
                videos = r_vid.json().get("videos") or []
                for vid in videos:
                    files = vid.get("video_files") or []
                    # Предпочитаем HD/SD mp4 подходящего качества
                    mp4_files = [
                        vf for vf in files
                        if isinstance(vf.get("link"), str) and vf.get("file_type") == "video/mp4"
                    ]
                    mp4_files.sort(key=lambda x: abs((x.get("width") or 1080) - 1080))
                    for vf in mp4_files[:2]:
                        v_path = os.path.join(out_dir, f"scene_{scene_idx}_pexels.mp4")
                        if _download_media(vf["link"], v_path, is_video=True):
                            print(f"Scene {scene_idx}: downloaded Pexels video for query={q!r}")
                            return {"type": "video", "path": v_path}
        except Exception as e:
            print(f"Scene {scene_idx}: Pexels video error for {q!r}: {e}")

        # 2. Если видео не подошло/не нашлось — берем фото с Pexels
        try:
            r_img = requests.get(
                "https://api.pexels.com/v1/search",
                headers=headers,
                params={"query": q, "per_page": 4, "orientation": "portrait"},
                timeout=20,
            )
            if r_img.status_code == 200:
                photos = r_img.json().get("photos") or []
                for ph in photos:
                    src = ph.get("src") or {}
                    u = src.get("large2x") or src.get("large") or src.get("portrait")
                    if u:
                        p_path = os.path.join(out_dir, f"scene_{scene_idx}_pexels.jpg")
                        if _download_media(u, p_path, is_video=False):
                            print(f"Scene {scene_idx}: downloaded Pexels photo for query={q!r}")
                            return {"type": "image", "path": p_path}
        except Exception as e:
            print(f"Scene {scene_idx}: Pexels photo error for {q!r}: {e}")

    return None


def _make_rich_scene_card(scene_idx, scene, title, out_path):
    palettes = [
        ((12, 24, 38), (29, 53, 87), (230, 126, 34), (255, 214, 102)),
        ((15, 32, 39), (32, 58, 67), (44, 83, 100), (72, 202, 228)),
        ((24, 24, 27), (63, 63, 70), (161, 98, 7), (250, 204, 21)),
        ((20, 30, 48), (36, 59, 85), (14, 116, 144), (125, 211, 252)),
    ]
    c_top, c_mid, c_accent, c_glow = palettes[scene_idx % len(palettes)]
    w, h = 1080, 1920
    img = Image.new("RGB", (w, h), c_top)
    draw = ImageDraw.Draw(img)

    # Плавный градиент фона
    for y in range(h):
        t = y / float(h - 1)
        if t < 0.55:
            k = t / 0.55
            r = int(c_top[0] + (c_mid[0] - c_top[0]) * k)
            g = int(c_top[1] + (c_mid[1] - c_top[1]) * k)
            b = int(c_top[2] + (c_mid[2] - c_top[2]) * k)
        else:
            k = (t - 0.55) / 0.45
            r = int(c_mid[0] + (c_accent[0] - c_mid[0]) * k * 0.55)
            g = int(c_mid[1] + (c_accent[1] - c_mid[1]) * k * 0.55)
            b = int(c_mid[2] + (c_accent[2] - c_mid[2]) * k * 0.55)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    # Мягкое световое пятно / горизонт
    glow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow_layer)
    cy = int(h * (0.34 + 0.08 * (scene_idx % 3)))
    gdraw.ellipse([140, cy - 260, w - 140, cy + 260], fill=(c_glow[0], c_glow[1], c_glow[2], 55))
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=90))
    img = Image.alpha_composite(img.convert("RGBA"), glow_layer).convert("RGB")
    draw = ImageDraw.Draw(img)

    # Геометрическая рамка и номер сцены
    draw.rounded_rectangle([64, 150, w - 64, h - 150], radius=36, outline=c_glow, width=3)

    badge_font = _load_font(34)
    sc_num = scene.get("scene_number") if isinstance(scene, dict) else (scene_idx + 1)
    badge_text = f"СЦЕНА {sc_num}"
    bb = draw.textbbox((0, 0), badge_text, font=badge_font)
    bw = bb[2] - bb[0] + 44
    bh = bb[3] - bb[1] + 22
    bx = (w - bw) // 2
    by = 190
    draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=18, fill=c_accent)
    draw.text((bx + 22, by + 9), badge_text, fill=(255, 255, 255), font=badge_font)

    # Заголовок истории вверху
    title_font = _load_font(54)
    t_str = (title or "СКЛАД МУЖИКА").strip().upper()[:36]
    tb = draw.textbbox((0, 0), t_str, font=title_font)
    tw = tb[2] - tb[0]
    draw.text(((w - tw) // 2, 275), t_str, fill=(255, 255, 255), font=title_font)

    # Короткий визуальный ориентир сцены по центру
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

        y_cursor = int(h * 0.44)
        for line in lines:
            lb = draw.textbbox((0, 0), line, font=vp_font)
            lw = lb[2] - lb[0]
            draw.text(((w - lw) // 2, y_cursor), line, fill=(235, 240, 248), font=vp_font)
            y_cursor += 54

    img.save(out_path, "JPEG", quality=92)
    return {"type": "image", "path": out_path}


def prepare_scene_media(payload, scenes, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else {}
    title = scenario.get("title") or payload.get("source_input") or "Склад Мужика"
    source_input = payload.get("source_input") or ""

    # Сначала скачиваем пользовательские ссылки, если они переданы в payload
    user_assets = []
    raw_urls = payload.get("media_urls") if isinstance(payload.get("media_urls"), list) else []
    for idx, u in enumerate(raw_urls):
        if isinstance(u, str) and u.startswith("http"):
            is_vid = any(ext in u.lower() for ext in (".mp4", ".mov", ".webm"))
            ext = ".mp4" if is_vid else ".jpg"
            p = os.path.join(out_dir, f"user_media_{idx}{ext}")
            if _download_media(u, p, is_video=is_vid):
                user_assets.append({"type": "video" if is_vid else "image", "path": p})

    results = []
    for idx, sc in enumerate(scenes):
        if idx < len(user_assets):
            results.append(user_assets[idx])
            continue

        queries = _build_queries(sc, title, source_input)
        pexels_item = _fetch_pexels_for_scene(idx, queries, out_dir)
        if pexels_item:
            results.append(pexels_item)
            continue

        card_path = os.path.join(out_dir, f"scene_{idx}_card.jpg")
        results.append(_make_rich_scene_card(idx, sc, title, card_path))

    return results