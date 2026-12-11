import logging
import os
import requests
from pathlib import Path
from typing import Optional

logger = logging.getLogger("audio_fetcher")

RANVIK_API_KEY = os.environ.get("RANVIK_API_KEY", "")
RANVIK_BASE_URL = "https://api.ranvik.ru/v1"

def generate_music(mood: str, out_path: str, duration_sec: int = 30) -> Optional[str]:
    """Генерирует фоновую музыку через ElevenLabs Sound Effects."""
    if not RANVIK_API_KEY: return None
    url = f"{RANVIK_BASE_URL}/audio/speech"
    headers = {"Authorization": f"Bearer {RANVIK_API_KEY}", "Content-Type": "application/json"}
    
    # Адаптируем настроение под английский промпт
    mood_map = {
        "calm_water": "calm cinematic ambient background, soft water, peaceful",
        "tension_story": "tense cinematic background, low drone, mysterious",
        "humor_upbeat": "upbeat funny background, light percussion, playful",
        "gear_drive": "driving modern beat, energetic, tech background"
    }
    prompt = mood_map.get(mood, "cinematic ambient background music, atmospheric, no vocals")
    
    payload = {"model": "elevenlabs-sound-effects-v3", "text": prompt, "duration_seconds": min(duration_sec, 30), "prompt_influence": 0.6}
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        if resp.status_code != 200:
            logger.warning(f"Music API error {resp.status_code}")
            return None
        out_file = Path(out_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        with open(out_file, "wb") as f: f.write(resp.content)
        if out_file.exists() and out_file.stat().st_size > 1000:
            logger.info(f"Music generated successfully: {out_file.name}")
            return str(out_file)
    except Exception as exc:
        logger.warning(f"Music generation failed: {exc}")
    return None

def generate_sfx(prompt: str, out_path: str, duration_sec: float = 2.0) -> Optional[str]:
    """Генерирует короткий звуковой эффект."""
    if not RANVIK_API_KEY or not prompt: return None
    url = f"{RANVIK_BASE_URL}/audio/speech"
    headers = {"Authorization": f"Bearer {RANVIK_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": "elevenlabs-sound-effects-v3", "text": prompt, "duration_seconds": max(0.5, min(duration_sec, 5)), "prompt_influence": 0.8}
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
        if resp.status_code != 200: return None
        out_file = Path(out_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        with open(out_file, "wb") as f: f.write(resp.content)
        if out_file.exists() and out_file.stat().st_size > 500: return str(out_file)
    except Exception: pass
    return None
