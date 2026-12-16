"""Single-process entry point for SoundVault FastAPI + embedded Telegram Bot."""

import os
import sys

from dotenv import load_dotenv
import uvicorn

load_dotenv()

from utils.logger import get_logger

logger = get_logger("runner")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    dev_reload = os.environ.get("DEV_RELOAD", "false").lower() in ("1", "true", "yes")
    logger.info("Starting SoundVault single-process server on port %s (reload=%s)...", port, dev_reload)
    uvicorn.run(
        "apps.audio_downloader.backend.app:app",
        host="0.0.0.0",
        port=port,
        reload=dev_reload,
    )
