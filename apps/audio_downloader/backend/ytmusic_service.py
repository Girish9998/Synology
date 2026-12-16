"""
YouTube Music discovery & yt-dlp audio stream extraction service.

Provides music-only search (songs, albums, artists), regional home/chart
recommendations, continuous watch-radio queues, and cached direct audio stream
resolution via yt-dlp.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import yt_dlp
from ytmusicapi import YTMusic

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(BACKEND_DIR)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from utils.logger import get_logger

logger = get_logger("audio_downloader.ytmusic")

COOKIES_FILE = os.path.join(ROOT_DIR, "cookies.txt")
CONFIG_FILE = os.path.join(ROOT_DIR, "config.json")

SUPPORTED_REGIONS = [
    {"code": "IN", "name": "India"},
    {"code": "US", "name": "United States"},
    {"code": "GB", "name": "United Kingdom"},
    {"code": "CA", "name": "Canada"},
    {"code": "AU", "name": "Australia"},
    {"code": "JP", "name": "Japan"},
    {"code": "KR", "name": "South Korea"},
    {"code": "DE", "name": "Germany"},
    {"code": "FR", "name": "France"},
    {"code": "BR", "name": "Brazil"},
]

_MIME_BY_EXT = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "mp3": "audio/mpeg",
    "webm": "audio/webm",
    "opus": "audio/webm",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
    "wav": "audio/wav",
}


def _load_player_config() -> Dict[str, Any]:
    defaults = {
        "ytmusic_country": "IN",
        "stream_format": "bestaudio[ext=m4a]/bestaudio/best",
        "stream_cache_ttl_seconds": 1800,
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                player_cfg = json.load(f).get("player", {})
                defaults.update({k: v for k, v in player_cfg.items() if v is not None})
        except Exception as exc:
            logger.debug("Failed to load player config: %s", exc)
    return defaults


def _upgrade_thumbnail(url: Optional[str], size: int = 544) -> str:
    """Upgrades YouTube Music thumbnail dimensions for crisp artwork rendering."""
    if not url:
        return ""
    if "googleusercontent.com" in url or "ggpht.com" in url:
        upgraded = re.sub(r"=w\d+-h\d+[^&]*", f"=w{size}-h{size}-l90-rj", url)
        if upgraded == url:
            upgraded = re.sub(r"=s\d+[^&]*", f"=s{size}", url)
        return upgraded
    return url


def _pick_thumbnail(thumbnails: Any, size: int = 544) -> str:
    if not isinstance(thumbnails, list) or not thumbnails:
        return ""
    best = thumbnails[-1].get("url", "")
    return _upgrade_thumbnail(best, size=size)


def _parse_duration_seconds(duration_str: Optional[str]) -> int:
    if not duration_str:
        return 0
    parts = [p for p in str(duration_str).strip().split(":") if p.isdigit()]
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return 0


def _format_duration(seconds: int) -> str:
    if not seconds or seconds <= 0:
        return "0:00"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _extract_artists(raw_artists: Any) -> str:
    if not isinstance(raw_artists, list):
        return str(raw_artists or "Unknown Artist")
    names = [a.get("name", "").strip() for a in raw_artists if isinstance(a, dict) and a.get("name")]
    return ", ".join(names) if names else "Unknown Artist"


def _extract_album_info(raw_album: Any, fallback_album: str = "") -> Dict[str, Optional[str]]:
    if isinstance(raw_album, dict):
        return {
            "name": raw_album.get("name") or fallback_album or "",
            "id": raw_album.get("id"),
        }
    if isinstance(raw_album, str) and raw_album.strip():
        return {"name": raw_album.strip(), "id": None}
    return {"name": fallback_album or "", "id": None}


def normalize_track(
    item: Dict[str, Any],
    fallback_album: str = "",
    fallback_artwork: str = "",
    fallback_artwork_hd: str = "",
) -> Optional[Dict[str, Any]]:
    """Normalizes any ytmusicapi track item (search, home, album, playlist, watch) into a standard dict."""
    video_id = item.get("videoId")
    if not video_id:
        return None

    thumbs = item.get("thumbnails") or item.get("thumbnail")
    art_small = _pick_thumbnail(thumbs, size=226) or fallback_artwork
    art_med = _pick_thumbnail(thumbs, size=544) or fallback_artwork
    art_hd = _pick_thumbnail(thumbs, size=1000) or fallback_artwork_hd or art_med

    duration_text = item.get("duration") or item.get("length") or ""
    duration_sec = item.get("duration_seconds") or _parse_duration_seconds(duration_text)
    if not duration_text and duration_sec:
        duration_text = _format_duration(duration_sec)

    album_info = _extract_album_info(item.get("album"), fallback_album=fallback_album)
    artists_list = item.get("artists") or []
    first_artist_id = (
        artists_list[0].get("id")
        if isinstance(artists_list, list) and artists_list and isinstance(artists_list[0], dict)
        else None
    )

    return {
        "id": f"ytm:{video_id}",
        "source": "ytm",
        "video_id": video_id,
        "title": item.get("title") or "Untitled Track",
        "artist": _extract_artists(artists_list),
        "artist_id": first_artist_id,
        "album": album_info["name"] or "Single",
        "album_id": album_info["id"],
        "duration_sec": int(duration_sec or 0),
        "duration_text": duration_text or "0:00",
        "artwork_small": art_small,
        "artwork_url": art_med,
        "artwork_hd": art_hd,
        "yt_url": f"https://music.youtube.com/watch?v={video_id}",
        "is_explicit": bool(item.get("isExplicit", False)),
        "year": str(item.get("year")) if item.get("year") else None,
        "on_nas": False,
        "nas_track_id": None,
    }


class YTMusicService:
    """Thread-safe service for YouTube Music discovery and yt-dlp audio stream resolution."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: Dict[str, YTMusic] = {}
        self._home_cache: Dict[str, Dict[str, Any]] = {}
        self._stream_cache: Dict[str, Dict[str, Any]] = {}
        self._home_ttl = 900  # 15 minutes

    def _get_client(self, country: str = "IN") -> YTMusic:
        code = (country or "IN").upper()
        with self._lock:
            if code not in self._clients:
                self._clients[code] = YTMusic(location=code)
            return self._clients[code]

    def search(self, query: str, filter_type: str = "songs", limit: int = 25, country: str = "IN") -> List[Dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []

        valid_filter = filter_type if filter_type in ("songs", "albums", "artists") else "songs"
        client = self._get_client(country)
        raw_results = client.search(query, filter=valid_filter, limit=limit)

        if valid_filter == "songs":
            tracks = []
            for item in raw_results:
                norm = normalize_track(item)
                if norm:
                    tracks.append(norm)
            return tracks

        if valid_filter == "albums":
            albums = []
            for item in raw_results:
                browse_id = item.get("browseId")
                if not browse_id:
                    continue
                thumbs = item.get("thumbnails")
                albums.append({
                    "id": browse_id,
                    "browse_id": browse_id,
                    "type": "album",
                    "title": item.get("title") or "Untitled Album",
                    "artist": _extract_artists(item.get("artists")),
                    "year": str(item.get("year")) if item.get("year") else None,
                    "album_type": item.get("type") or "Album",
                    "artwork_small": _pick_thumbnail(thumbs, size=226),
                    "artwork_url": _pick_thumbnail(thumbs, size=544),
                    "artwork_hd": _pick_thumbnail(thumbs, size=1000),
                })
            return albums

        artists = []
        for item in raw_results:
            browse_id = item.get("browseId")
            if not browse_id:
                continue
            thumbs = item.get("thumbnails")
            artists.append({
                "id": browse_id,
                "browse_id": browse_id,
                "type": "artist",
                "name": item.get("artist") or item.get("name") or "Unknown Artist",
                "subscribers": item.get("subscribers"),
                "artwork_small": _pick_thumbnail(thumbs, size=226),
                "artwork_url": _pick_thumbnail(thumbs, size=544),
            })
        return artists

    def _fetch_charts_shelves(self, client: YTMusic, region: str) -> List[Dict[str, Any]]:
        shelves: List[Dict[str, Any]] = []
        try:
            charts = client.get_charts(country=region)
            chart_playlists = charts.get("videos") or charts.get("songs") or []
            if isinstance(chart_playlists, dict):
                chart_playlists = chart_playlists.get("items", [])

            for pl in chart_playlists[:2]:
                pl_id = pl.get("playlistId")
                if not pl_id:
                    continue
                try:
                    pl_data = client.get_playlist(pl_id, limit=15)
                    tracks = [
                        t for t in (normalize_track(raw) for raw in (pl_data.get("tracks") or []))
                        if t is not None
                    ]
                    if tracks:
                        shelves.append({
                            "id": f"chart_{pl_id}",
                            "title": pl.get("title") or f"Top Charts ({region})",
                            "subtitle": f"YouTube Music • {region}",
                            "kind": "tracks",
                            "items": tracks,
                        })
                except Exception as exc:
                    logger.debug("Failed loading chart playlist %s: %s", pl_id, exc)
        except Exception as exc:
            logger.warning("Failed fetching YTM charts for %s: %s", region, exc)
        return shelves

    def _fetch_home_shelves(self, client: YTMusic, region: str) -> List[Dict[str, Any]]:
        shelves: List[Dict[str, Any]] = []
        try:
            home_sections = client.get_home(limit=5)
            for idx, section in enumerate(home_sections):
                sec_title = section.get("title") or "Recommended"
                contents = section.get("contents") or []
                track_items = []
                album_items = []
                for entry in contents:
                    if entry.get("videoId"):
                        t = normalize_track(entry)
                        if t:
                            track_items.append(t)
                    elif entry.get("browseId") and str(entry.get("browseId")).startswith("MPRE"):
                        thumbs = entry.get("thumbnails")
                        album_items.append({
                            "id": entry["browseId"],
                            "browse_id": entry["browseId"],
                            "type": "album",
                            "title": entry.get("title") or "Album",
                            "artist": _extract_artists(entry.get("artists")) if entry.get("artists") else (entry.get("description") or ""),
                            "artwork_small": _pick_thumbnail(thumbs, size=226),
                            "artwork_url": _pick_thumbnail(thumbs, size=544),
                        })

                if track_items:
                    shelves.append({
                        "id": f"home_tracks_{idx}",
                        "title": sec_title,
                        "subtitle": f"YouTube Music • {region}",
                        "kind": "tracks",
                        "items": track_items[:18],
                    })
                elif album_items:
                    shelves.append({
                        "id": f"home_albums_{idx}",
                        "title": sec_title,
                        "subtitle": f"Albums • {region}",
                        "kind": "albums",
                        "items": album_items[:15],
                    })
        except Exception as exc:
            logger.warning("Failed fetching YTM home for %s: %s", region, exc)
        return shelves

    def _refresh_home_recommendations(self, region: str) -> Dict[str, Any]:
        client = self._get_client(region)
        with ThreadPoolExecutor(max_workers=2) as pool:
            charts_fut = pool.submit(self._fetch_charts_shelves, client, region)
            home_fut = pool.submit(self._fetch_home_shelves, client, region)
            shelves = charts_fut.result() + home_fut.result()

        payload = {
            "country": region,
            "shelves": shelves,
            "regions": SUPPORTED_REGIONS,
        }
        if shelves:
            with self._lock:
                self._home_cache[region] = {"ts": time.time(), "data": payload}
        return payload

    def get_home_recommendations(self, country: Optional[str] = None) -> Dict[str, Any]:
        cfg = _load_player_config()
        region = (country or cfg.get("ytmusic_country") or "IN").upper()
        now = time.time()

        with self._lock:
            cached = self._home_cache.get(region)
            if cached:
                if (now - cached["ts"]) < self._home_ttl:
                    return cached["data"]
                # Stale-while-revalidate: serve stale shelves immediately and refresh in background
                if not cached.get("refreshing"):
                    cached["refreshing"] = True
                    threading.Thread(
                        target=self._refresh_home_recommendations,
                        args=(region,),
                        daemon=True,
                        name=f"ytm-refresh-{region}",
                    ).start()
                return cached["data"]

        return self._refresh_home_recommendations(region)

    def get_album_detail(self, browse_id: str, country: str = "IN") -> Dict[str, Any]:
        client = self._get_client(country)
        raw = client.get_album(browse_id)
        thumbs = raw.get("thumbnails")
        art_med = _pick_thumbnail(thumbs, size=544)
        art_hd = _pick_thumbnail(thumbs, size=1000)
        album_title = raw.get("title") or "Untitled Album"

        tracks = []
        for item in raw.get("tracks") or []:
            norm = normalize_track(
                item,
                fallback_album=album_title,
                fallback_artwork=art_med,
                fallback_artwork_hd=art_hd,
            )
            if norm:
                if not norm.get("album_id"):
                    norm["album_id"] = browse_id
                tracks.append(norm)

        return {
            "browse_id": browse_id,
            "title": album_title,
            "artist": _extract_artists(raw.get("artists")),
            "year": str(raw.get("year")) if raw.get("year") else None,
            "type": raw.get("type") or "Album",
            "duration": raw.get("duration"),
            "track_count": raw.get("trackCount") or len(tracks),
            "artwork_url": art_med,
            "artwork_hd": art_hd,
            "tracks": tracks,
        }

    def get_artist_detail(self, browse_id: str, country: str = "IN") -> Dict[str, Any]:
        client = self._get_client(country)
        raw = client.get_artist(browse_id)
        thumbs = raw.get("thumbnails")
        songs_section = (raw.get("songs") or {}).get("results") or []
        albums_section = (raw.get("albums") or {}).get("results") or []
        singles_section = (raw.get("singles") or {}).get("results") or []

        tracks = [t for t in (normalize_track(s) for s in songs_section) if t is not None]
        albums = []
        for al in albums_section + singles_section:
            b_id = al.get("browseId")
            if not b_id:
                continue
            al_thumbs = al.get("thumbnails")
            albums.append({
                "id": b_id,
                "browse_id": b_id,
                "type": "album",
                "title": al.get("title") or "Release",
                "artist": raw.get("name") or "",
                "year": str(al.get("year")) if al.get("year") else None,
                "artwork_small": _pick_thumbnail(al_thumbs, size=226),
                "artwork_url": _pick_thumbnail(al_thumbs, size=544),
            })

        return {
            "browse_id": browse_id,
            "name": raw.get("name") or "Unknown Artist",
            "subscribers": raw.get("subscribers"),
            "monthly_listeners": raw.get("monthlyListeners"),
            "description": raw.get("description"),
            "artwork_url": _pick_thumbnail(thumbs, size=544),
            "artwork_hd": _pick_thumbnail(thumbs, size=1000),
            "tracks": tracks,
            "albums": albums[:20],
        }

    def get_watch_radio(self, video_id: str, limit: int = 20, country: str = "IN") -> List[Dict[str, Any]]:
        client = self._get_client(country)
        watch = client.get_watch_playlist(videoId=video_id, limit=limit, radio=True)
        tracks = []
        for item in watch.get("tracks") or []:
            norm = normalize_track(item)
            if norm and norm["video_id"] != video_id:
                tracks.append(norm)
        return tracks

    def resolve_audio_stream(self, video_id: str, force_refresh: bool = False) -> Dict[str, Any]:
        """Extracts and caches a direct audio stream URL via yt-dlp."""
        cfg = _load_player_config()
        ttl = int(cfg.get("stream_cache_ttl_seconds", 1800))
        now = time.time()

        if not force_refresh:
            with self._lock:
                cached = self._stream_cache.get(video_id)
                if cached and cached["expires_at"] > now:
                    return cached

        stream_format = cfg.get("stream_format", "bestaudio[ext=m4a]/bestaudio/best")
        ydl_opts: Dict[str, Any] = {
            "format": stream_format,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
        }
        if os.path.exists(COOKIES_FILE):
            ydl_opts["cookiefile"] = COOKIES_FILE

        target_url = f"https://music.youtube.com/watch?v={video_id}"
        logger.info("Resolving audio stream via yt-dlp for video_id=%s", video_id)
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
        except Exception:
            # Fallback to any available audio format if strict m4a preference fails
            fallback_opts = {**ydl_opts, "format": "bestaudio/best"}
            with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                info = ydl.extract_info(target_url, download=False)

        if not info:
            raise ValueError(f"Could not extract stream info for {video_id}")

        stream_url = info.get("url")
        if not stream_url and info.get("requested_formats"):
            stream_url = info["requested_formats"][0].get("url")
        if not stream_url:
            raise ValueError(f"No direct audio stream URL returned for {video_id}")

        ext = (info.get("ext") or "m4a").lower()
        mime_type = _MIME_BY_EXT.get(ext, "audio/mp4")
        abr = info.get("abr") or info.get("tbr")
        content_length = info.get("filesize") or info.get("filesize_approx")

        stream_data = {
            "video_id": video_id,
            "url": stream_url,
            "ext": ext,
            "mime_type": mime_type,
            "abr": int(round(abr)) if abr else None,
            "content_length": int(content_length) if content_length else None,
            "http_headers": info.get("http_headers") or {},
            "expires_at": now + ttl,
        }

        with self._lock:
            self._stream_cache[video_id] = stream_data

        return stream_data


ytmusic_service = YTMusicService()
