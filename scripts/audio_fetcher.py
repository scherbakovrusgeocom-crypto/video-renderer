import logging
import os
import requests
from pathlib import Path
from typing import Optional

logger = logging.getLogger("audio_fetcher")

RANVIK_API_KEY = os.environ.get("RANVIK_API_KEY", "")
RANVIK_BASE_URL = "https://api.ranvik.ru/v1"

def generate_ambient_music(prompt: str, out_path: str, duration_sec: int = 25) -> Optional[str]:
    if not RANVIK_API_KEY:
        logger.warning("RANVIK_API_KEY is not set, skipping music generation")
        return None

    # Принудительно используем английский промпт, так как ElevenLabs лучше его понимает
    safe_prompt = "cinematic ambient background music, atmospheric, no vocals"
    
    url = f"{RANVIK_BASE_URL}/audio/speech"
    headers = {
        "Authorization": f"Bearer {RANVIK_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "elevenlabs-sound-effects-v3",
        "text": safe_prompt,
        "duration_seconds": min(duration_sec, 30),
        "prompt_influence": 0.6,
    }

    try:
        logger.info(f"Requesting background music via Ranvik: {safe_prompt[:50]}...")
        resp = requests.post(url, headers=headers, json=payload, timeout=60)

        if resp.status_code != 200:
            logger.error(f"Ranvik music API error {resp.status_code}: {resp.text[:300]}")
            return None

        out_file = Path(out_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        
        with open(out_file, "wb") as f:
            f.write(resp.content)

        if out_file.exists() and out_file.stat().st_size > 1000:
            logger.info(f"Music generated successfully: {out_file.name} ({out_file.stat().st_size} bytes)")
            return str(out_file)

    except Exception as exc:
        logger.error(f"Music generation failed with exception: {exc}")

    return None
