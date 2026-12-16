"""
Download rate limiter, concurrency gate, and singleflight in-flight deduplicator.

Protects the Synology NAS CPU/RAM and upstream YouTube IP reputation from
concurrent transcoding overload or rapid download spam.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Deque, Dict, Optional, Tuple

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(BACKEND_DIR)))
CONFIG_FILE = os.path.join(ROOT_DIR, "config.json")


def load_downloader_config() -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "max_duration_seconds": 600,
        "max_concurrent_downloads": 2,
        "max_queued_downloads": 3,
        "rate_limit_per_minute": 3,
        "rate_limit_per_hour": 15,
        "save_to_nas_by_default": False,
        "nas_auto_save_threshold": 5,
        "nas_auto_save_window_days": 7,
        "play_min_listen_seconds": 45,
        "play_cooldown_seconds": 600,
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                dl_cfg = json.load(f).get("downloader", {})
                defaults.update({k: v for k, v in dl_cfg.items() if v is not None})
        except Exception:
            pass
    return defaults


class RateLimiter:
    """Sliding-window per-IP rate limiter for uncached external downloads."""

    def __init__(self, per_minute: Optional[int] = None, per_hour: Optional[int] = None) -> None:
        cfg = load_downloader_config()
        self.per_minute = int(per_minute if per_minute is not None else cfg["rate_limit_per_minute"])
        self.per_hour = int(per_hour if per_hour is not None else cfg["rate_limit_per_hour"])
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)

    def check_and_record(self, client_ip: str) -> Tuple[bool, int, str]:
        """Checks if client_ip is within limits; if allowed, records this hit."""
        now = time.time()
        with self._lock:
            dq = self._hits[client_ip]
            while dq and (now - dq[0]) > 3600:
                dq.popleft()

            recent_min = [t for t in dq if (now - t) <= 60]
            if len(recent_min) >= self.per_minute:
                retry_after = max(1, int(60 - (now - recent_min[0])) + 1)
                return (
                    False,
                    retry_after,
                    f"Download rate limit reached ({self.per_minute}/min). Try again in {retry_after}s.",
                )

            if len(dq) >= self.per_hour:
                retry_after = max(1, int(3600 - (now - dq[0])) + 1)
                return (
                    False,
                    retry_after,
                    f"Hourly download limit reached ({self.per_hour}/hr). Try again in {retry_after}s.",
                )

            dq.append(now)
            return True, 0, ""

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class DownloadGateFullError(Exception):
    """Raised when both active concurrency slots and the waiting queue are full."""


class DownloadGate:
    """Bounded async concurrency semaphore + singleflight in-flight deduplicator."""

    def __init__(
        self,
        max_concurrent: Optional[int] = None,
        max_queued: Optional[int] = None,
    ) -> None:
        cfg = load_downloader_config()
        self.max_concurrent = int(max_concurrent if max_concurrent is not None else cfg["max_concurrent_downloads"])
        self.max_queued = int(max_queued if max_queued is not None else cfg["max_queued_downloads"])
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._active = 0
        self._waiting = 0
        self._in_flight: Dict[str, asyncio.Future] = {}

    def _ensure_loop_state(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._semaphore is None:
            self._loop = loop
            self._semaphore = asyncio.Semaphore(self.max_concurrent)
            self._active = 0
            self._waiting = 0
            self._in_flight.clear()
        return self._semaphore

    @property
    def stats(self) -> Dict[str, int]:
        return {
            "active_downloads": self._active,
            "queued_downloads": self._waiting,
            "max_concurrent_downloads": self.max_concurrent,
        }

    def is_in_flight(self, key: str) -> bool:
        self._ensure_loop_state()
        fut = self._in_flight.get(key)
        return fut is not None and not fut.done()

    @asynccontextmanager
    async def acquire(self):
        sem = self._ensure_loop_state()
        if (self._active + self._waiting) >= (self.max_concurrent + self.max_queued):
            raise DownloadGateFullError(
                "Server is busy processing other downloads. Please try again in a few seconds."
            )

        self._waiting += 1
        try:
            await sem.acquire()
        finally:
            self._waiting = max(0, self._waiting - 1)

        self._active += 1
        try:
            yield
        finally:
            self._active = max(0, self._active - 1)
            sem.release()

    async def run_deduped(self, key: str, coro_factory: Callable[[], Awaitable[Any]]) -> Tuple[Any, bool]:
        """
        Executes coro_factory() once per key across concurrent callers.
        Returns (result, joined_existing).
        """
        self._ensure_loop_state()
        existing = self._in_flight.get(key)
        if existing is not None and not existing.done():
            result = await asyncio.shield(existing)
            return result, True

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._in_flight[key] = fut
        try:
            async with self.acquire():
                result = await coro_factory()
            if not fut.done():
                fut.set_result(result)
            return result, False
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            if self._in_flight.get(key) is fut:
                self._in_flight.pop(key, None)


rate_limiter = RateLimiter()
download_gate = DownloadGate()
