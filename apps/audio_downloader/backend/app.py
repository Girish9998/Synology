import asyncio
import mimetypes
import os
import re
import signal
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
SUBAPP_DIR = os.path.dirname(BACKEND_DIR)
APPS_DIR = os.path.dirname(SUBAPP_DIR)
ROOT_DIR = os.path.dirname(APPS_DIR)

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

load_dotenv(os.path.join(ROOT_DIR, ".env"))

try:
    from .download_limiter import (
        DownloadGateFullError,
        download_gate,
        load_downloader_config,
        rate_limiter,
    )
    from .downloader import (
        DEFAULT_DOWNLOAD_DIR,
        download_audio_to_mp3,
        get_nas_download_dir,
        save_file_to_nas,
    )
    from .nas_library import get_nas_music_dir, nas_library
    from .ytmusic_service import SUPPORTED_REGIONS, ytmusic_service
except (ImportError, ValueError):
    from download_limiter import (
        DownloadGateFullError,
        download_gate,
        load_downloader_config,
        rate_limiter,
    )
    from downloader import (
        DEFAULT_DOWNLOAD_DIR,
        download_audio_to_mp3,
        get_nas_download_dir,
        save_file_to_nas,
    )
    from nas_library import get_nas_music_dir, nas_library
    from ytmusic_service import SUPPORTED_REGIONS, ytmusic_service

from utils.logger import get_logger, log_failure, log_operation, set_trace_id

logger = get_logger("audio_downloader.app")
frontend_logger = get_logger("audio_downloader.frontend")

DEFAULT_SVG_ART = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#1e1b2e"/><stop offset="100%" stop-color="#0b0a12"/>'
    '</linearGradient></defs>'
    '<rect width="256" height="256" rx="24" fill="url(#g)"/>'
    '<circle cx="128" cy="128" r="64" fill="none" stroke="#8b5cf6" stroke-width="6" opacity="0.5"/>'
    '<circle cx="128" cy="128" r="18" fill="#8b5cf6" opacity="0.85"/>'
    '</svg>'
)

_MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
}


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    logger.info("Starting background NAS library scan...")
    nas_library.start_background_scan()

    is_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    if not is_pytest:
        threading.Thread(
            target=ytmusic_service.get_home_recommendations,
            daemon=True,
            name="ytm-home-warm",
        ).start()

    bot_app = None
    enable_bot = os.environ.get("ENABLE_TELEGRAM_BOT", "true").lower() in ("1", "true", "yes")
    if enable_bot and not is_pytest and os.environ.get("TELEGRAM_BOT_TOKEN"):
        try:
            try:
                from .bot import build_bot_application
            except (ImportError, ValueError):
                from bot import build_bot_application

            bot_app = build_bot_application()
            if bot_app is not None:
                logger.info("Starting embedded Telegram Bot inside FastAPI process...")
                await bot_app.initialize()
                await bot_app.start()
                await bot_app.updater.start_polling(drop_pending_updates=False)
        except Exception as exc:
            logger.error("Failed starting embedded Telegram Bot: %s", exc)
            bot_app = None

    try:
        yield
    finally:
        if bot_app is not None:
            try:
                await bot_app.updater.stop()
                await bot_app.stop()
                await bot_app.shutdown()
            except Exception as exc:
                logger.debug("Error shutting down embedded Telegram Bot: %s", exc)


logger.info("Initializing Audio Downloader & Streaming FastAPI backend...")

app = FastAPI(title="SoundVault Audio Player & Downloader API", lifespan=lifespan)


@app.middleware("http")
async def correlation_trace_middleware(request: Request, call_next):
    trace_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:8]
    set_trace_id(f"req_{trace_id}")
    response = await call_next(request)
    response.headers["X-Request-ID"] = trace_id
    return response


FRONTEND_DIR = os.path.join(SUBAPP_DIR, "frontend")
INDEX_HTML = os.path.join(FRONTEND_DIR, "index.html")

if os.path.exists(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-NAS-Archiving", "X-Cache-Hit", "X-Stream-Codec", "X-Stream-Bitrate"],
)


class DownloadRequest(BaseModel):
    url: str
    start_time: int | None = None
    end_time: int | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    artwork_url: str | None = None
    video_id: str | None = None


class ClientLogRequest(BaseModel):
    level: str
    message: str
    timestamp: str
    metadata: dict | None = None


class TrackPlayedRequest(BaseModel):
    video_id: str | None = None
    title: str
    artist: str = ""
    album: str = ""
    artwork_url: str | None = None
    listened_sec: float = 0
    duration_sec: float = 0


class PlaylistTrackPayload(BaseModel):
    id: str | None = None
    track_key: str | None = None
    source: str | None = None
    video_id: str | None = None
    track_id: str | None = None
    nas_track_id: str | None = None
    title: str
    artist: str = "Unknown Artist"
    album: str = ""
    duration_sec: int = 0
    duration_text: str = "0:00"
    artwork_small: str = ""
    artwork_url: str = ""
    artwork_hd: str = ""
    codec: str | None = None
    bitrate: int | None = None


class PlaylistCreateRequest(BaseModel):
    name: str
    description: str = ""
    track: PlaylistTrackPayload | None = None


class PlaylistUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None


_staging_lock = threading.Lock()
_staging_refs: Dict[str, int] = {}


def _get_client_ip(request: Request) -> str:
    fwd = request.headers.get("X-Forwarded-For")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _acquire_staging_ref(filepath: str) -> None:
    abs_path = os.path.abspath(filepath)
    with _staging_lock:
        _staging_refs[abs_path] = _staging_refs.get(abs_path, 0) + 1


def _finalize_staging_file(filepath: str, filename: str, archive_to_nas: bool = False) -> None:
    """Optionally archives staging file to NAS, then removes temp copy once all readers finish."""
    abs_path = os.path.abspath(filepath)
    nas_path = None
    if archive_to_nas:
        try:
            nas_path = save_file_to_nas(filepath)
            if nas_path:
                logger.info("Background NAS archive complete: %s", nas_path)
                log_operation("NAS_ARCHIVE", nas_path, f"Archived {filename} to Synology NAS")
        except Exception as e:
            logger.error("Exception during background NAS archive of %s: %s", filepath, e)
            log_failure("NAS_ARCHIVE", filepath, str(e), exc=e)

    with _staging_lock:
        remaining = _staging_refs.get(abs_path, 1) - 1
        if remaining <= 0:
            _staging_refs.pop(abs_path, None)
        else:
            _staging_refs[abs_path] = remaining

    if remaining <= 0 and os.path.exists(abs_path):
        staging_root = os.path.abspath(DEFAULT_DOWNLOAD_DIR)
        is_staging = abs_path.startswith(staging_root)
        is_same_as_nas = nas_path is not None and os.path.abspath(nas_path) == abs_path
        if is_staging and not is_same_as_nas:
            try:
                os.remove(abs_path)
                logger.debug("Cleaned up temporary staging file: %s", abs_path)
            except OSError as exc:
                logger.debug("Could not delete staging file %s: %s", abs_path, exc)


def _enrich_tracks_with_nas(tracks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Annotates YouTube Music tracks with on_nas/nas_track_id if already archived on NAS."""
    for track in tracks:
        if track.get("source") == "nas":
            continue
        match = nas_library.find_existing_track(
            title=track.get("title", ""),
            artist=track.get("artist", ""),
        )
        if match:
            track["on_nas"] = True
            track["nas_track_id"] = match["track_id"]
            track["codec"] = match.get("codec")
            track["bitrate"] = match.get("bitrate")
        else:
            track["on_nas"] = False
            track["nas_track_id"] = None
    return tracks


def _stream_local_file_range(filepath: str, request: Request, media_type: str) -> Response:
    """Serves a local audio file with strict HTTP 206 Range support for smooth HTML5 seeking."""
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="Audio file not found on NAS")

    file_size = os.path.getsize(filepath)
    range_header = request.headers.get("range")

    if not range_header:
        return FileResponse(
            path=filepath,
            media_type=media_type,
            headers={"Accept-Ranges": "bytes", "Content-Length": str(file_size)},
        )

    match = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
    if not match:
        raise HTTPException(status_code=416, detail="Invalid Range header")

    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else file_size - 1
    end = min(end, file_size - 1)
    if start >= file_size or start > end:
        raise HTTPException(
            status_code=416,
            detail="Requested range not satisfiable",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    chunk_total = end - start + 1

    def file_iterator():
        with open(filepath, "rb") as f:
            f.seek(start)
            remaining = chunk_total
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(chunk_total),
    }
    return StreamingResponse(file_iterator(), status_code=206, media_type=media_type, headers=headers)


def _archive_to_nas(filepath: str, filename: str) -> None:
    """Background task to archive downloaded audio file to Synology NAS without delaying response."""
    try:
        nas_path = save_file_to_nas(filepath)
        if nas_path:
            logger.info("Background NAS archive complete: %s", nas_path)
            log_operation("NAS_ARCHIVE", nas_path, f"Archived {filename} to Synology NAS")
        else:
            logger.warning("Background NAS archive returned None for file: %s", filepath)
    except Exception as e:
        logger.error("Exception during background NAS archive of %s: %s", filepath, e)
        log_failure("NAS_ARCHIVE", filepath, str(e), exc=e)


@app.get("/", response_class=HTMLResponse)
async def serve_frontend(request: Request):
    client_host = request.client.host if request.client else "unknown"
    logger.info("Serving frontend homepage index.html to %s", client_host)
    if os.path.exists(INDEX_HTML):
        with open(INDEX_HTML, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>Audio Downloader Frontend Not Found</h1>"


@app.get("/manifest.webmanifest")
async def serve_manifest():
    manifest_path = os.path.join(FRONTEND_DIR, "manifest.webmanifest")
    if not os.path.exists(manifest_path):
        raise HTTPException(status_code=404, detail="Manifest not found")
    return FileResponse(manifest_path, media_type="application/manifest+json")


@app.get("/sw.js")
async def serve_service_worker():
    sw_path = os.path.join(FRONTEND_DIR, "sw.js")
    if not os.path.exists(sw_path):
        raise HTTPException(status_code=404, detail="Service worker not found")
    return FileResponse(
        sw_path,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.post("/api/log")
async def log_client_message(request: ClientLogRequest):
    level_upper = request.level.upper()
    log_msg = f"[CLIENT] {request.message} (Client Time: {request.timestamp}) | Metadata: {request.metadata}"
    if level_upper == "DEBUG":
        frontend_logger.debug(log_msg)
    elif level_upper in ("WARN", "WARNING"):
        frontend_logger.warning(log_msg)
    elif level_upper == "ERROR":
        frontend_logger.error(log_msg)
    else:
        frontend_logger.info(log_msg)
    return {"status": "success"}


@app.get("/api/home")
async def get_home(country: Optional[str] = Query(default=None, min_length=2, max_length=2)):
    """Returns combined NAS library shelves, shared playlists, and YouTube Music regional recommendations."""
    nas_shelves = await asyncio.to_thread(nas_library.get_home_shelves, 12)
    playlists = await asyncio.to_thread(nas_library.list_playlists)
    playlist_shelves = []
    if playlists:
        playlist_shelves.append({
            "id": "shared_playlists",
            "title": "Shared Playlists",
            "subtitle": f"{len(playlists)} playlist{'s' if len(playlists) != 1 else ''}",
            "kind": "playlists",
            "items": playlists,
        })

    try:
        ytm_data = await asyncio.to_thread(ytmusic_service.get_home_recommendations, country)
    except Exception as exc:
        logger.warning("Failed fetching YTM home recommendations: %s", exc)
        ytm_data = {"country": (country or "IN").upper(), "shelves": [], "regions": SUPPORTED_REGIONS}

    for shelf in ytm_data.get("shelves", []):
        if shelf.get("kind") == "tracks":
            _enrich_tracks_with_nas(shelf.get("items", []))

    return {
        "country": ytm_data.get("country", "IN"),
        "regions": ytm_data.get("regions", SUPPORTED_REGIONS),
        "nas_status": nas_library.get_status(),
        "shelves": playlist_shelves + nas_shelves + ytm_data.get("shelves", []),
    }


@app.get("/api/search")
async def search_music(
    q: str = Query(..., min_length=1),
    filter: str = Query(default="songs"),
    country: str = Query(default="IN", min_length=2, max_length=2),
    limit: int = Query(default=25, ge=1, le=50),
):
    """Music-only search across YouTube Music (songs/albums/artists) or local NAS library."""
    filter_norm = filter.lower().strip()
    if filter_norm == "nas":
        results = await asyncio.to_thread(nas_library.search, q, limit)
        return {"query": q, "filter": "nas", "results": results}

    if filter_norm not in ("songs", "albums", "artists"):
        filter_norm = "songs"

    try:
        results = await asyncio.to_thread(ytmusic_service.search, q, filter_norm, limit, country)
    except Exception as exc:
        logger.error("YTMusic search failed for '%s': %s", q, exc)
        raise HTTPException(status_code=502, detail=f"YouTube Music search failed: {exc}")

    if filter_norm == "songs":
        _enrich_tracks_with_nas(results)

    return {"query": q, "filter": filter_norm, "results": results}


@app.get("/api/album/{browse_id}")
async def get_album(browse_id: str, country: str = Query(default="IN")):
    try:
        album = await asyncio.to_thread(ytmusic_service.get_album_detail, browse_id, country)
    except Exception as exc:
        logger.error("Failed fetching album %s: %s", browse_id, exc)
        raise HTTPException(status_code=502, detail=f"Failed loading album: {exc}")
    _enrich_tracks_with_nas(album.get("tracks", []))
    return album


@app.get("/api/artist/{browse_id}")
async def get_artist(browse_id: str, country: str = Query(default="IN")):
    try:
        artist = await asyncio.to_thread(ytmusic_service.get_artist_detail, browse_id, country)
    except Exception as exc:
        logger.error("Failed fetching artist %s: %s", browse_id, exc)
        raise HTTPException(status_code=502, detail=f"Failed loading artist: {exc}")
    _enrich_tracks_with_nas(artist.get("tracks", []))
    return artist


@app.get("/api/radio/{video_id}")
async def get_radio(video_id: str, country: str = Query(default="IN"), limit: int = Query(default=20, ge=5, le=40)):
    try:
        tracks = await asyncio.to_thread(ytmusic_service.get_watch_radio, video_id, limit, country)
    except Exception as exc:
        logger.warning("Failed fetching watch radio for %s: %s", video_id, exc)
        return {"video_id": video_id, "tracks": []}
    _enrich_tracks_with_nas(tracks)
    return {"video_id": video_id, "tracks": tracks}


@app.get("/api/stream/yt/{video_id}")
async def stream_yt_audio(
    video_id: str,
    request: Request,
    nas_track_id: Optional[str] = Query(default=None),
):
    """
    Streams YouTube Music audio via yt-dlp extraction + Range-supporting async proxy.
    Short-circuits to local NAS file when available.
    """
    if nas_track_id:
        nas_track = nas_library.get_track(nas_track_id)
        if nas_track and os.path.exists(nas_track["file_path"]):
            ext = Path(nas_track["file_path"]).suffix.lower()
            return _stream_local_file_range(
                nas_track["file_path"],
                request,
                _MEDIA_TYPES.get(ext, "audio/mpeg"),
            )

    try:
        stream_info = await asyncio.to_thread(ytmusic_service.resolve_audio_stream, video_id, False)
    except Exception as exc:
        logger.error("Stream extraction failed for %s: %s", video_id, exc)
        raise HTTPException(status_code=502, detail=f"Could not resolve audio stream: {exc}")

    range_header = request.headers.get("range")
    upstream_headers = dict(stream_info.get("http_headers") or {})
    if range_header:
        upstream_headers["Range"] = range_header

    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=None))
    try:
        req = client.build_request("GET", stream_info["url"], headers=upstream_headers)
        upstream_resp = await client.send(req, stream=True)

        if upstream_resp.status_code == 403:
            await upstream_resp.aclose()
            stream_info = await asyncio.to_thread(ytmusic_service.resolve_audio_stream, video_id, True)
            upstream_headers = dict(stream_info.get("http_headers") or {})
            if range_header:
                upstream_headers["Range"] = range_header
            req = client.build_request("GET", stream_info["url"], headers=upstream_headers)
            upstream_resp = await client.send(req, stream=True)

        if upstream_resp.status_code >= 400:
            status = upstream_resp.status_code
            await upstream_resp.aclose()
            await client.aclose()
            raise HTTPException(status_code=502, detail=f"Upstream audio stream returned {status}")

        resp_headers = {
            "Accept-Ranges": upstream_resp.headers.get("Accept-Ranges", "bytes"),
            "Cache-Control": "private, max-age=900",
        }
        if upstream_resp.headers.get("Content-Length"):
            resp_headers["Content-Length"] = upstream_resp.headers["Content-Length"]
        if upstream_resp.headers.get("Content-Range"):
            resp_headers["Content-Range"] = upstream_resp.headers["Content-Range"]
        if stream_info.get("ext"):
            resp_headers["X-Stream-Codec"] = stream_info["ext"].upper()
        if stream_info.get("abr"):
            resp_headers["X-Stream-Bitrate"] = f"{stream_info['abr']}k"

        content_type = upstream_resp.headers.get("Content-Type") or stream_info.get("mime_type") or "audio/mp4"

        async def stream_bytes():
            try:
                async for chunk in upstream_resp.aiter_bytes(chunk_size=65536):
                    yield chunk
            finally:
                await upstream_resp.aclose()
                await client.aclose()

        return StreamingResponse(
            stream_bytes(),
            status_code=upstream_resp.status_code,
            media_type=content_type,
            headers=resp_headers,
        )
    except HTTPException:
        raise
    except Exception as exc:
        await client.aclose()
        logger.error("Error proxying audio stream for %s: %s", video_id, exc)
        raise HTTPException(status_code=502, detail=f"Audio streaming error: {exc}")


@app.post("/api/stream/yt/{video_id}/prepare")
async def prepare_yt_audio(video_id: str, nas_track_id: Optional[str] = Query(default=None)):
    """Pre-resolves yt-dlp stream URL into cache so next-track playback starts immediately."""
    if nas_track_id and nas_library.get_track(nas_track_id):
        return {"status": "local", "video_id": video_id}
    try:
        info = await asyncio.to_thread(ytmusic_service.resolve_audio_stream, video_id, False)
        return {
            "status": "ready",
            "video_id": video_id,
            "codec": (info.get("ext") or "m4a").upper(),
            "abr": info.get("abr"),
        }
    except Exception as exc:
        logger.debug("Pre-resolve skipped for %s: %s", video_id, exc)
        return {"status": "unavailable", "video_id": video_id}


@app.get("/api/nas/library")
async def get_nas_library(
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    data = await asyncio.to_thread(nas_library.list_tracks, q, limit, offset)
    return {
        "status": nas_library.get_status(),
        "total": data["total"],
        "tracks": data["tracks"],
    }


@app.post("/api/nas/rescan")
async def rescan_nas_library(force: bool = Query(default=False)):
    result = await asyncio.to_thread(nas_library.scan, force)
    return result


@app.get("/api/stream/nas/{track_id}")
async def stream_nas_track(track_id: str, request: Request):
    track = nas_library.get_track(track_id)
    if not track or not os.path.exists(track["file_path"]):
        raise HTTPException(status_code=404, detail="NAS track not found")
    ext = Path(track["file_path"]).suffix.lower()
    return _stream_local_file_range(
        track["file_path"],
        request,
        _MEDIA_TYPES.get(ext, "audio/mpeg"),
    )


@app.get("/api/nas/art/{track_id}")
async def get_nas_art(track_id: str):
    art = await asyncio.to_thread(nas_library.get_track_artwork, track_id)
    if art:
        data, mime = art
        return Response(content=data, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})
    return Response(content=DEFAULT_SVG_ART, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/nas/download/{track_id}")
async def download_nas_track(track_id: str):
    track = nas_library.get_track(track_id)
    if not track or not os.path.exists(track["file_path"]):
        raise HTTPException(status_code=404, detail="NAS track not found")
    filename = os.path.basename(track["file_path"])
    mime_type, _ = mimetypes.guess_type(filename)
    return FileResponse(
        path=track["file_path"],
        filename=filename,
        media_type=mime_type or "audio/mpeg",
        headers={"X-Cache-Hit": "true", "X-NAS-Archiving": "cached"},
    )


# --- Shared Playlists Endpoints ---

@app.get("/api/playlists")
async def get_playlists():
    items = await asyncio.to_thread(nas_library.list_playlists)
    return {"playlists": items}


@app.get("/api/playlists/membership")
async def get_playlist_membership(track_key: str = Query(..., min_length=1)):
    ids = await asyncio.to_thread(nas_library.get_playlist_membership, track_key)
    return {"track_key": track_key, "playlist_ids": ids}


@app.post("/api/playlists")
async def create_playlist(payload: PlaylistCreateRequest):
    try:
        pl = await asyncio.to_thread(nas_library.create_playlist, payload.name, payload.description)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if payload.track is not None:
        await asyncio.to_thread(nas_library.add_track_to_playlist, pl["playlist_id"], payload.track.model_dump())
        pl = await asyncio.to_thread(nas_library.get_playlist, pl["playlist_id"])
    return pl


@app.get("/api/playlists/{playlist_id}")
async def get_playlist(playlist_id: str):
    pl = await asyncio.to_thread(nas_library.get_playlist, playlist_id)
    if not pl:
        raise HTTPException(status_code=404, detail="Playlist not found")
    _enrich_tracks_with_nas(pl.get("tracks", []))
    return pl


@app.patch("/api/playlists/{playlist_id}")
async def update_playlist(playlist_id: str, payload: PlaylistUpdateRequest):
    pl = await asyncio.to_thread(nas_library.update_playlist, playlist_id, payload.name, payload.description)
    if not pl:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return pl


@app.delete("/api/playlists/{playlist_id}")
async def delete_playlist(playlist_id: str):
    deleted = await asyncio.to_thread(nas_library.delete_playlist, playlist_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"status": "deleted", "playlist_id": playlist_id}


@app.post("/api/playlists/{playlist_id}/tracks")
async def add_playlist_track(playlist_id: str, payload: PlaylistTrackPayload):
    try:
        res = await asyncio.to_thread(nas_library.add_track_to_playlist, playlist_id, payload.model_dump())
        return res
    except KeyError:
        raise HTTPException(status_code=404, detail="Playlist not found")


@app.delete("/api/playlists/{playlist_id}/tracks/{track_key:path}")
async def remove_playlist_track(playlist_id: str, track_key: str):
    removed = await asyncio.to_thread(nas_library.remove_track_from_playlist, playlist_id, track_key)
    if not removed:
        raise HTTPException(status_code=404, detail="Track not found in playlist")
    return {"status": "removed", "playlist_id": playlist_id, "track_key": track_key}


async def _promote_track_to_nas(payload: TrackPlayedRequest) -> None:
    """Background promotion of a frequently repeated track to Synology NAS."""
    if not payload.video_id:
        return
    url = f"https://music.youtube.com/watch?v={payload.video_id}"
    pref = {
        "title": payload.title,
        "artist": payload.artist,
        "album": payload.album,
        "art_url": payload.artwork_url,
    }
    try:
        filepath, _ = await download_gate.run_deduped(
            f"promote:{payload.video_id}",
            lambda: asyncio.to_thread(
                download_audio_to_mp3,
                url,
                preferred_metadata=pref,
            ),
        )
        if filepath and os.path.exists(filepath):
            _acquire_staging_ref(filepath)
            await asyncio.to_thread(_finalize_staging_file, filepath, os.path.basename(filepath), True)
    except DownloadGateFullError:
        logger.debug("Skipping background NAS promotion for %s: download gate busy", payload.video_id)
    except Exception as exc:
        logger.warning("Background NAS promotion failed for %s: %s", payload.video_id, exc)


@app.post("/api/track/played")
async def record_track_played(
    payload: TrackPlayedRequest,
    raw_request: Request,
    background_tasks: BackgroundTasks,
):
    """Records qualified listens and promotes songs repeated >=5 times in 7 days to NAS."""
    cfg = load_downloader_config()
    min_listen = min(
        float(cfg.get("play_min_listen_seconds", 45)),
        max(10.0, float(payload.duration_sec or 0) * 0.5) if payload.duration_sec else float(cfg.get("play_min_listen_seconds", 45)),
    )
    if payload.listened_sec < min_listen:
        return {"counted": False, "reason": "listen_threshold_not_met", "promoted": False}

    client_ip = _get_client_ip(raw_request)
    song_key = payload.video_id or f"{payload.artist.strip().lower()}::{payload.title.strip().lower()}"
    res = await asyncio.to_thread(
        nas_library.record_qualified_play,
        song_key,
        payload.title,
        payload.artist,
        payload.video_id,
        client_ip,
        int(cfg.get("nas_auto_save_window_days", 7)),
        int(cfg.get("play_cooldown_seconds", 600)),
    )

    threshold = int(cfg.get("nas_auto_save_threshold", 5))
    promoted = False
    if res["count_7d"] >= threshold and payload.video_id:
        existing = await asyncio.to_thread(nas_library.find_existing_track, payload.title, payload.artist)
        if not existing:
            promoted = True
            background_tasks.add_task(_promote_track_to_nas, payload)

    return {
        "counted": res["counted"],
        "count_7d": res["count_7d"],
        "threshold": threshold,
        "promoted": promoted,
    }


@app.post("/api/download")
async def download_audio(
    request: DownloadRequest,
    raw_request: Request,
    background_tasks: BackgroundTasks,
):
    logger.info("Received download request for URL: %s", request.url)

    if not request.url:
        raise HTTPException(status_code=400, detail="URL is required")

    # 1. Unrestricted cache hit: serve existing NAS track immediately
    if request.start_time is None and request.end_time is None and request.title:
        cached_track = nas_library.find_existing_track(
            title=request.title,
            artist=request.artist or "",
        )
        if cached_track and os.path.exists(cached_track["file_path"]):
            cached_path = cached_track["file_path"]
            cached_name = os.path.basename(cached_path)
            logger.info("Serving existing track from cache: %s", cached_path)
            return FileResponse(
                path=cached_path,
                filename=cached_name,
                media_type="audio/mpeg",
                headers={"X-Cache-Hit": "true", "X-NAS-Archiving": "cached"},
            )

    # 2. Enforce per-IP rate limit on uncached external downloads
    client_ip = _get_client_ip(raw_request)
    allowed, retry_after, reason = rate_limiter.check_and_record(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=reason,
            headers={"Retry-After": str(retry_after)},
        )

    preferred_metadata = None
    if request.title:
        preferred_metadata = {
            "title": request.title,
            "artist": request.artist or "",
            "album": request.album or "",
            "art_url": request.artwork_url,
        }

    dedup_key = f"dl:{request.video_id or request.url}:{request.start_time}:{request.end_time}"
    cfg = load_downloader_config()
    save_to_nas_default = bool(cfg.get("save_to_nas_by_default", False))

    try:
        filepath, _ = await download_gate.run_deduped(
            dedup_key,
            lambda: asyncio.to_thread(
                download_audio_to_mp3,
                request.url,
                start_time=request.start_time,
                end_time=request.end_time,
                preferred_metadata=preferred_metadata,
            ),
        )

        if not filepath or not os.path.exists(filepath):
            raise HTTPException(status_code=500, detail="File download failed or file not found.")

        filename = os.path.basename(filepath)
        logger.info("Successfully processed local audio download: %s -> %s", request.url, filename)
        _acquire_staging_ref(filepath)
        background_tasks.add_task(_finalize_staging_file, filepath, filename, save_to_nas_default)

        return FileResponse(
            path=filepath,
            filename=filename,
            media_type="audio/mpeg",
            headers={
                "X-NAS-Archiving": "true" if save_to_nas_default else "false",
                "X-Cache-Hit": "false",
            },
        )

    except DownloadGateFullError as exc:
        raise HTTPException(
            status_code=429,
            detail=str(exc),
            headers={"Retry-After": "15"},
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("An error occurred during audio download processing:")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/system/restart")
def restart_system():
    logger.info("Received system restart request. Sending SIGTERM to PID 1...")

    def _do_exit():
        time.sleep(0.5)
        try:
            os.kill(1, signal.SIGTERM)
        except Exception as e:
            logger.error("Failed to kill PID 1: %s", e)
            os._exit(0)

    threading.Thread(target=_do_exit).start()
    return {"status": "restarting", "message": "Docker container PID 1 signaled to restart."}


@app.get("/health")
def health():
    nas_dir = get_nas_download_dir()
    music_dir = get_nas_music_dir()
    return {
        "status": "ok",
        "message": "SoundVault Audio Player & Downloader API is running.",
        "nas_download_dir": nas_dir,
        "nas_dir_accessible": os.path.exists(nas_dir),
        "nas_music_dir": music_dir,
        "nas_music_accessible": os.path.exists(music_dir),
        "nas_library_tracks": nas_library.count(),
        **download_gate.stats,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=True)
