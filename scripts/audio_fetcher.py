import logging
import os
import requests
from pathlib import Path
from typing import Optional

logger = logging.getLogger("audio_fetcher")

# Используем ваш ключ Ranvik, который уже есть в Secrets
RANVIK_API_KEY = os.environ.get("RANVIK_API_KEY", "")
RANVIK_BASE_URL = "https://api.ranvik.ru/v1"


def generate_ambient_music(prompt: str, out_path: str, duration_sec: int = 25) -> Optional[str]:
    """
    Генерирует фоновую музыку/эмбиент через ElevenLabs Sound Effects V3 (через Ranvik API).
    """
    if not RANVIK_API_KEY:
        logger.warning("RANVIK_API_KEY is not set, skipping music generation")
        return None

    url = f"{RANVIK_BASE_URL}/audio/speech"
    headers = {
        "Authorization": f"Bearer {RANVIK_API_KEY}",
        "Content-Type": "application/json",
    }
    
    # Если промпт на русском (из Claude), используем дефолтный английский
    # Модель ElevenLabs лучше понимает английские описания звуков
    safe_prompt = prompt if any(c.isalpha() and ord(c) < 128 for c in prompt) else "cinematic ambient background music, atmospheric, no vocals"
    
    payload = {
        "model": "elevenlabs-sound-effects-v3",
        "text": safe_prompt,
        "duration_seconds": min(duration_sec, 30),  # Лимит модели 30 секунд
        "prompt_influence": 0.6,  # Насколько сильно следовать промпту (0-1)
    }

    try:
        logger.info(f"Requesting background music via Ranvik: {safe_prompt[:50]}...")
        resp = requests.post(url, headers=headers, json=payload, timeout=60)

        if resp.status_code != 200:
            logger.warning(f"Ranvik music API error {resp.status_code}: {resp.text[:200]}")
            return None

        out_file = Path(out_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        
        with open(out_file, "wb") as f:
            f.write(resp.content)

        if out_file.exists() and out_file.stat().st_size > 1000:
            logger.info(f"Music generated successfully: {out_file.name}")
            return str(out_file)

    except Exception as exc:
        logger.warning(f"Music generation failed: {exc}")

    return None
