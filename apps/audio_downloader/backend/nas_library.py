"""
Synology NAS local music library scanner, SQLite cache, artwork extractor,
and track deduplication index.

Supports both Docker container mounts (/nas_music) and Windows SMB drives (Z:\\).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from mutagen import File as MutagenFile

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(BACKEND_DIR)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from utils.logger import get_logger

logger = get_logger("audio_downloader.nas_library")

CONFIG_FILE = os.path.join(ROOT_DIR, "config.json")
SUPPORTED_AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".ogg", ".wav", ".aac", ".opus"}
SKIP_DIR_NAMES = {"#recycle", "@eadir", ".trash", ".trash-1000", "system volume information", "$recycle.bin"}

_CODEC_LABELS = {
    ".mp3": "MP3",
    ".flac": "FLAC",
    ".m4a": "AAC/M4A",
    ".aac": "AAC",
    ".ogg": "OGG",
    ".opus": "OPUS",
    ".wav": "WAV",
}


def _normalize_match_text(text: Optional[str]) -> str:
    if not text:
        return ""
    cleaned = text.lower()
    cleaned = re.sub(r"\[.*?\]|\(.*?\)", " ", cleaned)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _make_track_id(abs_path: str) -> str:
    return hashlib.sha1(abs_path.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _get_db_path() -> str:
    log_dir = os.environ.get("LOG_DIR")
    if log_dir:
        base_dir = log_dir if os.path.isabs(log_dir) else os.path.join(ROOT_DIR, log_dir)
    else:
        base_dir = os.path.join(ROOT_DIR, "logs")
    os.makedirs(base_dir, exist_ok=True)
    return os.path.join(base_dir, "nas_library.db")


def get_nas_music_dir() -> str:
    """
    Resolves the root NAS music folder for browsing and streaming:
      1. NAS_MUSIC_PATH env var (Docker container mount /nas_music)
      2. config.json player.nas_music_dir or synology.default_drive (e.g. Z:\\)
      3. NAS_DOWNLOAD_PATH / local downloads fallback
    """
    env_music = os.environ.get("NAS_MUSIC_PATH")
    if env_music and os.path.exists(env_music):
        return env_music

    cfg_dir = "Z:\\"
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            cfg_dir = (
                cfg.get("player", {}).get("nas_music_dir")
                or cfg.get("synology", {}).get("default_drive")
                or "Z:\\"
            )
            if len(cfg_dir) == 2 and cfg_dir.endswith(":"):
                cfg_dir = cfg_dir + os.sep
        except Exception:
            pass

    if cfg_dir and os.path.exists(cfg_dir):
        return cfg_dir

    env_dl = os.environ.get("NAS_DOWNLOAD_PATH")
    if env_dl and os.path.exists(env_dl):
        return env_dl

    fallback = os.path.join(BACKEND_DIR, "downloads")
    os.makedirs(fallback, exist_ok=True)
    return fallback


def _extract_mutagen_fields(filepath: str) -> Dict[str, Any]:
    """Extracts tag metadata, bitrate, duration, and artwork availability with mutagen."""
    stem = Path(filepath).stem
    ext = Path(filepath).suffix.lower()
    codec = _CODEC_LABELS.get(ext, ext.lstrip(".").upper() or "AUDIO")
    parent_album = Path(filepath).parent.name

    meta: Dict[str, Any] = {
        "title": stem,
        "artist": "Unknown Artist",
        "album": parent_album if parent_album and parent_album.lower() not in ("downloads", "music", "") else "Local Library",
        "duration_sec": 0,
        "bitrate": 0,
        "codec": codec,
        "has_artwork": 0,
    }

    try:
        audio = MutagenFile(filepath, easy=False)
        if audio is None:
            return meta

        if getattr(audio, "info", None):
            meta["duration_sec"] = int(round(getattr(audio.info, "length", 0) or 0))
            bps = getattr(audio.info, "bitrate", 0) or 0
            meta["bitrate"] = int(round(bps / 1000)) if bps else 0

        easy = MutagenFile(filepath, easy=True)
        if easy and easy.tags:
            title_val = easy.tags.get("title")
            artist_val = easy.tags.get("artist") or easy.tags.get("albumartist")
            album_val = easy.tags.get("album")
            if title_val:
                meta["title"] = str(title_val[0]).strip() or meta["title"]
            if artist_val:
                meta["artist"] = str(artist_val[0]).strip() or meta["artist"]
            if album_val:
                alb = str(album_val[0]).strip()
                if alb and alb.lower() not in ("download", "downloads"):
                    meta["album"] = alb

        tags = getattr(audio, "tags", None)
        if tags:
            if hasattr(tags, "getall") and tags.getall("APIC"):
                meta["has_artwork"] = 1
            elif "covr" in tags and tags["covr"]:
                meta["has_artwork"] = 1
        if getattr(audio, "pictures", None):
            meta["has_artwork"] = 1
    except Exception as exc:
        logger.debug("Mutagen parse warning for %s: %s", filepath, exc)

    return meta


def _format_duration(seconds: int) -> str:
    if not seconds or seconds <= 0:
        return "0:00"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


class NASLibraryIndex:
    """Thread-safe SQLite-backed scanner and query service for NAS audio files."""

    def __init__(self, db_path: Optional[str] = None, music_dir: Optional[str] = None) -> None:
        self._db_path = db_path or _get_db_path()
        self._custom_music_dir = music_dir
        self._scan_lock = threading.Lock()
        self._scanning = False
        self._last_scan_ts: float = 0.0
        self._init_db()

    def _get_root(self) -> str:
        return self._custom_music_dir or get_nas_music_dir()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tracks (
                    track_id TEXT PRIMARY KEY,
                    file_path TEXT UNIQUE NOT NULL,
                    rel_path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    album TEXT NOT NULL,
                    norm_title TEXT NOT NULL,
                    norm_artist TEXT NOT NULL,
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    bitrate INTEGER NOT NULL DEFAULT 0,
                    codec TEXT NOT NULL DEFAULT 'MP3',
                    file_size INTEGER NOT NULL DEFAULT 0,
                    mtime REAL NOT NULL DEFAULT 0,
                    has_artwork INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_norm_title ON tracks(norm_title)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_mtime ON tracks(mtime DESC)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS song_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    song_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    video_id TEXT,
                    client_ip TEXT NOT NULL,
                    ts REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_key_ts ON song_activity(song_key, ts DESC)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS playlists (
                    playlist_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS playlist_tracks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id TEXT NOT NULL REFERENCES playlists(playlist_id) ON DELETE CASCADE,
                    position INTEGER NOT NULL DEFAULT 0,
                    track_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    video_id TEXT,
                    nas_track_id TEXT,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    album TEXT NOT NULL DEFAULT '',
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    duration_text TEXT NOT NULL DEFAULT '0:00',
                    artwork_small TEXT NOT NULL DEFAULT '',
                    artwork_url TEXT NOT NULL DEFAULT '',
                    artwork_hd TEXT NOT NULL DEFAULT '',
                    codec TEXT,
                    bitrate INTEGER,
                    added_at REAL NOT NULL,
                    UNIQUE(playlist_id, track_key)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pl_tracks_order ON playlist_tracks(playlist_id, position ASC, id ASC)")
            conn.commit()

    def _row_to_track(self, row: sqlite3.Row) -> Dict[str, Any]:
        track_id = row["track_id"]
        art_url = f"/api/nas/art/{track_id}" if row["has_artwork"] else ""
        return {
            "id": f"nas:{track_id}",
            "source": "nas",
            "track_id": track_id,
            "nas_track_id": track_id,
            "on_nas": True,
            "title": row["title"],
            "artist": row["artist"],
            "album": row["album"],
            "duration_sec": row["duration_sec"],
            "duration_text": _format_duration(row["duration_sec"]),
            "bitrate": row["bitrate"],
            "codec": row["codec"],
            "file_size": row["file_size"],
            "rel_path": row["rel_path"],
            "file_path": row["file_path"],
            "filename": row["filename"],
            "artwork_small": art_url,
            "artwork_url": art_url,
            "artwork_hd": art_url,
            "mtime": row["mtime"],
        }

    def scan(self, force: bool = False) -> Dict[str, Any]:
        """Incrementally scans the NAS music directory and updates SQLite metadata."""
        root_dir = self._get_root()
        if not os.path.exists(root_dir):
            return {"status": "unavailable", "root": root_dir, "total_tracks": self.count()}

        with self._scan_lock:
            self._scanning = True
            started = time.time()
            added_or_updated = 0
            seen_paths = set()

            try:
                with self._connect() as conn:
                    existing_map = {
                        r["file_path"]: (r["mtime"], r["file_size"])
                        for r in conn.execute("SELECT file_path, mtime, file_size FROM tracks").fetchall()
                    }

                    stack = [root_dir]
                    while stack:
                        current = stack.pop()
                        try:
                            with os.scandir(current) as it:
                                for entry in it:
                                    name_lower = entry.name.lower()
                                    if entry.is_dir(follow_symlinks=False):
                                        if name_lower not in SKIP_DIR_NAMES and not name_lower.startswith("."):
                                            stack.append(entry.path)
                                    elif entry.is_file(follow_symlinks=False):
                                        ext = os.path.splitext(name_lower)[1]
                                        if ext not in SUPPORTED_AUDIO_EXTS:
                                            continue
                                        abs_path = os.path.abspath(entry.path)
                                        seen_paths.add(abs_path)
                                        try:
                                            st = entry.stat()
                                        except OSError:
                                            continue

                                        prev = existing_map.get(abs_path)
                                        if not force and prev and abs(prev[0] - st.st_mtime) < 0.5 and prev[1] == st.st_size:
                                            continue

                                        meta = _extract_mutagen_fields(abs_path)
                                        rel_path = os.path.relpath(abs_path, root_dir)
                                        track_id = _make_track_id(abs_path)

                                        conn.execute(
                                            """
                                            INSERT INTO tracks (
                                                track_id, file_path, rel_path, filename,
                                                title, artist, album, norm_title, norm_artist,
                                                duration_sec, bitrate, codec, file_size, mtime, has_artwork
                                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                            ON CONFLICT(track_id) DO UPDATE SET
                                                file_path=excluded.file_path,
                                                rel_path=excluded.rel_path,
                                                filename=excluded.filename,
                                                title=excluded.title,
                                                artist=excluded.artist,
                                                album=excluded.album,
                                                norm_title=excluded.norm_title,
                                                norm_artist=excluded.norm_artist,
                                                duration_sec=excluded.duration_sec,
                                                bitrate=excluded.bitrate,
                                                codec=excluded.codec,
                                                file_size=excluded.file_size,
                                                mtime=excluded.mtime,
                                                has_artwork=excluded.has_artwork
                                            """,
                                            (
                                                track_id,
                                                abs_path,
                                                rel_path,
                                                entry.name,
                                                meta["title"],
                                                meta["artist"],
                                                meta["album"],
                                                _normalize_match_text(meta["title"]),
                                                _normalize_match_text(meta["artist"]),
                                                meta["duration_sec"],
                                                meta["bitrate"],
                                                meta["codec"],
                                                st.st_size,
                                                st.st_mtime,
                                                meta["has_artwork"],
                                            ),
                                        )
                                        added_or_updated += 1
                                        if added_or_updated % 25 == 0:
                                            conn.commit()
                        except OSError as exc:
                            logger.debug("Skipping unreadable directory %s: %s", current, exc)

                    # Remove deleted files that belong under this root
                    root_prefix = os.path.abspath(root_dir)
                    for old_path in list(existing_map.keys()):
                        if old_path.startswith(root_prefix) and old_path not in seen_paths:
                            conn.execute("DELETE FROM tracks WHERE file_path = ?", (old_path,))

                    conn.commit()
                    total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
                    self._last_scan_ts = time.time()
                    logger.info(
                        "NAS scan complete (%s): %d tracks indexed (%d updated) in %.2fs",
                        root_dir,
                        total,
                        added_or_updated,
                        time.time() - started,
                    )
                    return {
                        "status": "ok",
                        "root": root_dir,
                        "total_tracks": total,
                        "updated": added_or_updated,
                        "elapsed_sec": round(time.time() - started, 2),
                    }
            finally:
                self._scanning = False

    def upsert_file(self, filepath: str) -> Optional[Dict[str, Any]]:
        """Immediately indexes a newly saved NAS file without waiting for a full scan."""
        if not filepath or not os.path.exists(filepath):
            return None
        abs_path = os.path.abspath(filepath)
        root_dir = self._get_root()
        try:
            rel_path = os.path.relpath(abs_path, root_dir) if abs_path.startswith(os.path.abspath(root_dir)) else os.path.basename(abs_path)
            st = os.stat(abs_path)
            meta = _extract_mutagen_fields(abs_path)
            track_id = _make_track_id(abs_path)
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO tracks (
                        track_id, file_path, rel_path, filename,
                        title, artist, album, norm_title, norm_artist,
                        duration_sec, bitrate, codec, file_size, mtime, has_artwork
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(track_id) DO UPDATE SET
                        file_path=excluded.file_path,
                        rel_path=excluded.rel_path,
                        filename=excluded.filename,
                        title=excluded.title,
                        artist=excluded.artist,
                        album=excluded.album,
                        norm_title=excluded.norm_title,
                        norm_artist=excluded.norm_artist,
                        duration_sec=excluded.duration_sec,
                        bitrate=excluded.bitrate,
                        codec=excluded.codec,
                        file_size=excluded.file_size,
                        mtime=excluded.mtime,
                        has_artwork=excluded.has_artwork
                    """,
                    (
                        track_id,
                        abs_path,
                        rel_path,
                        os.path.basename(abs_path),
                        meta["title"],
                        meta["artist"],
                        meta["album"],
                        _normalize_match_text(meta["title"]),
                        _normalize_match_text(meta["artist"]),
                        meta["duration_sec"],
                        meta["bitrate"],
                        meta["codec"],
                        st.st_size,
                        st.st_mtime,
                        meta["has_artwork"],
                    ),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM tracks WHERE track_id = ?", (track_id,)).fetchone()
                return self._row_to_track(row) if row else None
        except Exception as exc:
            logger.warning("Failed to upsert NAS track %s: %s", filepath, exc)
            return None

    def ensure_initialized(self) -> None:
        if self.count() == 0 and not self._scanning:
            self.scan(force=False)

    def start_background_scan(self) -> None:
        if self._scanning:
            return
        threading.Thread(target=self.scan, kwargs={"force": False}, daemon=True, name="nas-library-scan").start()

    def count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0])

    def get_status(self) -> Dict[str, Any]:
        root_dir = self._get_root()
        return {
            "root": root_dir,
            "accessible": os.path.exists(root_dir),
            "scanning": self._scanning,
            "total_tracks": self.count(),
            "last_scan_ts": self._last_scan_ts,
        }

    def get_track(self, track_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tracks WHERE track_id = ?", (track_id,)).fetchone()
            return self._row_to_track(row) if row else None

    def list_tracks(self, query: str = "", limit: int = 100, offset: int = 0) -> Dict[str, Any]:
        q = (query or "").strip()
        with self._connect() as conn:
            if q:
                like_q = f"%{q}%"
                total = conn.execute(
                    "SELECT COUNT(*) FROM tracks WHERE title LIKE ? OR artist LIKE ? OR album LIKE ? OR filename LIKE ?",
                    (like_q, like_q, like_q, like_q),
                ).fetchone()[0]
                rows = conn.execute(
                    """
                    SELECT * FROM tracks
                    WHERE title LIKE ? OR artist LIKE ? OR album LIKE ? OR filename LIKE ?
                    ORDER BY mtime DESC
                    LIMIT ? OFFSET ?
                    """,
                    (like_q, like_q, like_q, like_q, limit, offset),
                ).fetchall()
            else:
                total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
                rows = conn.execute(
                    "SELECT * FROM tracks ORDER BY mtime DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
        return {
            "total": int(total),
            "tracks": [self._row_to_track(r) for r in rows],
        }

    def search(self, query: str, limit: int = 30) -> List[Dict[str, Any]]:
        return self.list_tracks(query=query, limit=limit, offset=0)["tracks"]

    def get_home_shelves(self, limit: int = 12) -> List[Dict[str, Any]]:
        shelves: List[Dict[str, Any]] = []
        with self._connect() as conn:
            total_count = int(conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0])
            recent_rows = conn.execute(
                "SELECT * FROM tracks ORDER BY mtime DESC LIMIT ?", (limit,)
            ).fetchall()
            if recent_rows:
                shelves.append({
                    "id": "nas_recent",
                    "title": "Recently Added",
                    "subtitle": f"Local Library • {total_count} tracks",
                    "kind": "tracks",
                    "items": [self._row_to_track(r) for r in recent_rows],
                })

            pick_rows = conn.execute(
                "SELECT * FROM tracks ORDER BY RANDOM() LIMIT ?", (limit,)
            ).fetchall()
            if pick_rows and len(recent_rows) > 3:
                shelves.append({
                    "id": "nas_picks",
                    "title": "Library Quick Picks",
                    "subtitle": "From your saved collection",
                    "kind": "tracks",
                    "items": [self._row_to_track(r) for r in pick_rows],
                })
        return shelves

    def find_existing_track(self, title: str = "", artist: str = "") -> Optional[Dict[str, Any]]:
        """Finds a matching existing NAS track for deduplication and 'On NAS' badges."""
        norm_t = _normalize_match_text(title)
        norm_a = _normalize_match_text(artist)
        if not norm_t:
            return None

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tracks WHERE norm_title = ? LIMIT 10",
                (norm_t,),
            ).fetchall()
            if not rows:
                rows = conn.execute(
                    "SELECT * FROM tracks WHERE norm_title LIKE ? LIMIT 10",
                    (f"%{norm_t}%",),
                ).fetchall()

            for row in rows:
                if not os.path.exists(row["file_path"]):
                    continue
                if not norm_a:
                    return self._row_to_track(row)
                row_artist = row["norm_artist"]
                # Match if primary artist token overlaps either way
                artist_tokens = [tok for tok in norm_a.split() if len(tok) > 2]
                if row_artist in norm_a or norm_a in row_artist or any(tok in row_artist for tok in artist_tokens):
                    return self._row_to_track(row)
        return None

    def get_track_artwork(self, track_id: str) -> Optional[Tuple[bytes, str]]:
        track = self.get_track(track_id)
        if not track:
            return None
        filepath = track["file_path"]
        if not os.path.exists(filepath):
            return None

        try:
            audio = MutagenFile(filepath, easy=False)
            if audio is None:
                return None

            tags = getattr(audio, "tags", None)
            if tags and hasattr(tags, "getall"):
                apics = tags.getall("APIC")
                if apics:
                    return bytes(apics[0].data), apics[0].mime or "image/jpeg"

            if tags and "covr" in tags and tags["covr"]:
                covr = tags["covr"][0]
                mime = "image/png" if getattr(covr, "imageformat", None) == 14 else "image/jpeg"
                return bytes(covr), mime

            if getattr(audio, "pictures", None):
                pic = audio.pictures[0]
                return bytes(pic.data), pic.mime or "image/jpeg"
        except Exception as exc:
            logger.debug("Failed extracting artwork from %s: %s", filepath, exc)
        return None

    def record_qualified_play(
        self,
        song_key: str,
        title: str,
        artist: str,
        video_id: Optional[str],
        client_ip: str,
        window_days: int = 7,
        cooldown_sec: int = 600,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Records a qualified play event (with per-client cooldown) and prunes entries
        older than `window_days`. Returns {"counted": bool, "count_7d": int}.
        """
        now = float(now_ts if now_ts is not None else time.time())
        cutoff = now - (window_days * 86400)
        with self._connect() as conn:
            conn.execute("DELETE FROM song_activity WHERE ts < ?", (cutoff,))
            last_row = conn.execute(
                """
                SELECT ts FROM song_activity
                WHERE song_key = ? AND client_ip = ?
                ORDER BY ts DESC LIMIT 1
                """,
                (song_key, client_ip),
            ).fetchone()

            counted = True
            if last_row and (now - float(last_row["ts"])) < cooldown_sec:
                counted = False
            else:
                conn.execute(
                    """
                    INSERT INTO song_activity (song_key, title, artist, video_id, client_ip, ts)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (song_key, title or "", artist or "", video_id, client_ip, now),
                )

            count_7d = int(
                conn.execute(
                    "SELECT COUNT(*) FROM song_activity WHERE song_key = ? AND ts >= ?",
                    (song_key, cutoff),
                ).fetchone()[0]
            )
            conn.commit()
            return {"counted": counted, "count_7d": count_7d}

    # --- Shared Playlists CRUD ---

    @staticmethod
    def _playlist_track_key(track: Dict[str, Any]) -> str:
        if track.get("id"):
            return str(track["id"])
        if track.get("video_id"):
            return f"ytm:{track['video_id']}"
        nas_id = track.get("nas_track_id") or track.get("track_id")
        if nas_id:
            return f"nas:{nas_id}"
        return f"custom:{_normalize_match_text(track.get('artist'))}::{_normalize_match_text(track.get('title'))}"

    @staticmethod
    def _row_to_playlist_track(row: sqlite3.Row) -> Dict[str, Any]:
        is_nas = row["source"] == "nas"
        nas_id = row["nas_track_id"]
        art_small = row["artwork_small"] or (f"/api/nas/art/{nas_id}" if is_nas and nas_id else "")
        art_url = row["artwork_url"] or art_small
        art_hd = row["artwork_hd"] or art_url
        return {
            "id": row["track_key"],
            "track_key": row["track_key"],
            "source": row["source"],
            "video_id": row["video_id"],
            "track_id": nas_id if is_nas else None,
            "nas_track_id": nas_id,
            "on_nas": bool(is_nas or nas_id),
            "title": row["title"],
            "artist": row["artist"],
            "album": row["album"],
            "duration_sec": row["duration_sec"],
            "duration_text": row["duration_text"] or _format_duration(row["duration_sec"]),
            "artwork_small": art_small,
            "artwork_url": art_url,
            "artwork_hd": art_hd,
            "codec": row["codec"],
            "bitrate": row["bitrate"],
            "yt_url": f"https://music.youtube.com/watch?v={row['video_id']}" if row["video_id"] else None,
        }

    def list_playlists(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM playlists ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
            result = []
            for pl in rows:
                pl_id = pl["playlist_id"]
                track_rows = conn.execute(
                    """
                    SELECT artwork_url, artwork_small FROM playlist_tracks
                    WHERE playlist_id = ?
                    ORDER BY position ASC, id ASC
                    """,
                    (pl_id,),
                ).fetchall()
                artworks = []
                for tr in track_rows:
                    art = tr["artwork_url"] or tr["artwork_small"]
                    if art and art not in artworks:
                        artworks.append(art)
                    if len(artworks) >= 4:
                        break
                result.append({
                    "id": pl_id,
                    "playlist_id": pl_id,
                    "type": "playlist",
                    "name": pl["name"],
                    "title": pl["name"],
                    "description": pl["description"],
                    "track_count": len(track_rows),
                    "artworks": artworks,
                    "artwork_url": artworks[0] if artworks else "",
                    "created_at": pl["created_at"],
                    "updated_at": pl["updated_at"],
                })
            return result

    def create_playlist(self, name: str, description: str = "") -> Dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Playlist name is required")
        now = time.time()
        pl_id = f"pl_{uuid.uuid4().hex[:8]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO playlists (playlist_id, name, description, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pl_id, clean_name, (description or "").strip(), now, now),
            )
            conn.commit()
        return {
            "id": pl_id,
            "playlist_id": pl_id,
            "type": "playlist",
            "name": clean_name,
            "title": clean_name,
            "description": (description or "").strip(),
            "track_count": 0,
            "artworks": [],
            "artwork_url": "",
            "created_at": now,
            "updated_at": now,
        }

    def get_playlist(self, playlist_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            pl = conn.execute(
                "SELECT * FROM playlists WHERE playlist_id = ?", (playlist_id,)
            ).fetchone()
            if not pl:
                return None
            track_rows = conn.execute(
                """
                SELECT * FROM playlist_tracks
                WHERE playlist_id = ?
                ORDER BY position ASC, id ASC
                """,
                (playlist_id,),
            ).fetchall()
            tracks = [self._row_to_playlist_track(r) for r in track_rows]
            artworks = []
            for t in tracks:
                art = t.get("artwork_url") or t.get("artwork_small")
                if art and art not in artworks:
                    artworks.append(art)
                if len(artworks) >= 4:
                    break
            return {
                "id": playlist_id,
                "playlist_id": playlist_id,
                "type": "playlist",
                "name": pl["name"],
                "title": pl["name"],
                "description": pl["description"],
                "track_count": len(tracks),
                "artworks": artworks,
                "artwork_url": artworks[0] if artworks else "",
                "tracks": tracks,
                "created_at": pl["created_at"],
                "updated_at": pl["updated_at"],
            }

    def update_playlist(
        self, playlist_id: str, name: Optional[str] = None, description: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            pl = conn.execute(
                "SELECT * FROM playlists WHERE playlist_id = ?", (playlist_id,)
            ).fetchone()
            if not pl:
                return None
            new_name = (name.strip() if name is not None else pl["name"]) or pl["name"]
            new_desc = description.strip() if description is not None else pl["description"]
            now = time.time()
            conn.execute(
                "UPDATE playlists SET name = ?, description = ?, updated_at = ? WHERE playlist_id = ?",
                (new_name, new_desc, now, playlist_id),
            )
            conn.commit()
        return self.get_playlist(playlist_id)

    def delete_playlist(self, playlist_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM playlists WHERE playlist_id = ?", (playlist_id,))
            conn.commit()
            return cur.rowcount > 0

    def add_track_to_playlist(self, playlist_id: str, track: Dict[str, Any]) -> Dict[str, Any]:
        with self._connect() as conn:
            pl = conn.execute(
                "SELECT 1 FROM playlists WHERE playlist_id = ?", (playlist_id,)
            ).fetchone()
            if not pl:
                raise KeyError("Playlist not found")

            track_key = self._playlist_track_key(track)
            existing = conn.execute(
                "SELECT 1 FROM playlist_tracks WHERE playlist_id = ? AND track_key = ?",
                (playlist_id, track_key),
            ).fetchone()
            if existing:
                count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id = ?",
                        (playlist_id,),
                    ).fetchone()[0]
                )
                return {"added": False, "already_exists": True, "track_key": track_key, "track_count": count}

            max_pos = conn.execute(
                "SELECT COALESCE(MAX(position), -1) FROM playlist_tracks WHERE playlist_id = ?",
                (playlist_id,),
            ).fetchone()[0]
            now = time.time()
            source = track.get("source") or ("nas" if (track.get("nas_track_id") or track.get("track_id")) and not track.get("video_id") else "ytm")
            nas_id = track.get("nas_track_id") or (track.get("track_id") if source == "nas" else None)

            conn.execute(
                """
                INSERT INTO playlist_tracks (
                    playlist_id, position, track_key, source, video_id, nas_track_id,
                    title, artist, album, duration_sec, duration_text,
                    artwork_small, artwork_url, artwork_hd, codec, bitrate, added_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    playlist_id,
                    int(max_pos) + 1,
                    track_key,
                    source,
                    track.get("video_id"),
                    nas_id,
                    track.get("title") or "Untitled Track",
                    track.get("artist") or "Unknown Artist",
                    track.get("album") or "",
                    int(track.get("duration_sec") or 0),
                    track.get("duration_text") or _format_duration(int(track.get("duration_sec") or 0)),
                    track.get("artwork_small") or "",
                    track.get("artwork_url") or "",
                    track.get("artwork_hd") or "",
                    track.get("codec"),
                    track.get("bitrate"),
                    now,
                ),
            )
            conn.execute("UPDATE playlists SET updated_at = ? WHERE playlist_id = ?", (now, playlist_id))
            conn.commit()
            count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id = ?",
                    (playlist_id,),
                ).fetchone()[0]
            )
            return {"added": True, "already_exists": False, "track_key": track_key, "track_count": count}

    def remove_track_from_playlist(self, playlist_id: str, track_key: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM playlist_tracks WHERE playlist_id = ? AND track_key = ?",
                (playlist_id, track_key),
            )
            if cur.rowcount > 0:
                conn.execute(
                    "UPDATE playlists SET updated_at = ? WHERE playlist_id = ?",
                    (time.time(), playlist_id),
                )
            conn.commit()
            return cur.rowcount > 0

    def get_playlist_membership(self, track_key: str) -> List[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT playlist_id FROM playlist_tracks WHERE track_key = ?",
                (track_key,),
            ).fetchall()
            return [r["playlist_id"] for r in rows]


nas_library = NASLibraryIndex()
