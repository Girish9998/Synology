import os
import sys
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SUBAPP_DIR = os.path.dirname(TESTS_DIR)
BACKEND_DIR = os.path.join(SUBAPP_DIR, "backend")
ROOT_DIR = os.path.dirname(os.path.dirname(SUBAPP_DIR))

for p in (BACKEND_DIR, ROOT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import app as backend_app  # noqa: E402
from nas_library import NASLibraryIndex  # noqa: E402


@pytest.fixture()
def isolated_env(tmp_path):
    music_dir = tmp_path / "nas_music"
    music_dir.mkdir()
    sample_mp3 = music_dir / "Naatu Naatu.mp3"
    sample_mp3.write_bytes(b"ID3" + b"\x00" * 1024)

    db_path = tmp_path / "nas_test.db"
    test_index = NASLibraryIndex(db_path=str(db_path), music_dir=str(music_dir))
    test_index.scan(force=True)

    with test_index._connect() as conn:
        conn.execute(
            "UPDATE tracks SET title = ?, artist = ?, norm_title = ?, norm_artist = ?",
            ("Naatu Naatu", "Rahul Sipligunj", "naatu naatu", "rahul sipligunj"),
        )
        conn.commit()

    backend_app.rate_limiter.reset()
    with patch.object(backend_app, "nas_library", test_index):
        yield test_index, sample_mp3, tmp_path


def test_health_frontend_and_pwa_assets(isolated_env):
    with TestClient(backend_app.app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "ok"
        assert body["nas_library_tracks"] == 1
        assert "active_downloads" in body

        home_html = client.get("/")
        assert home_html.status_code == 200
        assert "SoundVault" in home_html.text
        assert "wavebarCanvas" in home_html.text
        assert "miniPrevBtn" in home_html.text
        assert "miniDownloadBtn" not in home_html.text
        assert "npDownloadBtn" in home_html.text
        assert "Synology" not in home_html.text
        assert "NAS" not in home_html.text
        assert "poweramp" not in home_html.text.lower()
        assert "powernas" not in home_html.text.lower()

        app_js_res = client.get("/static/app.js")
        assert app_js_res.status_code == 200
        assert "card-mini-btn dl" not in app_js_res.text
        assert "dl-btn" not in app_js_res.text
        assert "popstate" in app_js_res.text
        assert "pushState" in app_js_res.text
        assert "plInlineSearchInput" in app_js_res.text

        downloader_src = open(os.path.join(BACKEND_DIR, "downloader.py"), "r", encoding="utf-8").read()
        assert "['web', 'ios', 'android']" not in downloader_src

        assert client.get("/manifest.webmanifest").status_code == 200
        sw_res = client.get("/sw.js")
        assert sw_res.status_code == 200
        assert sw_res.headers.get("service-worker-allowed") == "/"
        assert client.get("/static/icon-192.png").status_code == 200


def test_home_and_search_with_nas_enrichment(isolated_env):
    mock_home = {
        "country": "IN",
        "regions": [{"code": "IN", "name": "India"}],
        "shelves": [
            {
                "id": "chart_1",
                "title": "Trending India",
                "subtitle": "YouTube Music • IN",
                "kind": "tracks",
                "items": [
                    {
                        "id": "ytm:AbaAxgufFA8",
                        "source": "ytm",
                        "video_id": "AbaAxgufFA8",
                        "title": "Naatu Naatu",
                        "artist": "Rahul Sipligunj",
                        "album": "Rrr",
                        "duration_sec": 215,
                        "duration_text": "3:35",
                        "artwork_small": "https://example.com/s.jpg",
                        "artwork_url": "https://example.com/m.jpg",
                        "artwork_hd": "https://example.com/h.jpg",
                        "yt_url": "https://music.youtube.com/watch?v=AbaAxgufFA8",
                    }
                ],
            }
        ],
    }

    with patch.object(backend_app.ytmusic_service, "get_home_recommendations", return_value=mock_home), \
         patch.object(backend_app.ytmusic_service, "search", return_value=[dict(mock_home["shelves"][0]["items"][0])]):
        with TestClient(backend_app.app) as client:
            home_res = client.get("/api/home?country=IN")
            assert home_res.status_code == 200
            home_data = home_res.json()
            assert home_data["country"] == "IN"
            ytm_shelf = [s for s in home_data["shelves"] if s["id"] == "chart_1"][0]
            assert ytm_shelf["items"][0]["on_nas"] is True

            search_res = client.get("/api/search?q=Naatu&filter=songs&country=IN")
            assert search_res.status_code == 200
            search_data = search_res.json()
            assert search_data["filter"] == "songs"
            assert search_data["results"][0]["on_nas"] is True


def test_nas_range_streaming_and_art_fallback(isolated_env):
    test_index, _, _ = isolated_env
    track = test_index.list_tracks()["tracks"][0]
    track_id = track["track_id"]

    with TestClient(backend_app.app) as client:
        stream_res = client.get(
            f"/api/stream/nas/{track_id}",
            headers={"Range": "bytes=0-15"},
        )
        assert stream_res.status_code == 206
        assert stream_res.headers["content-range"].startswith("bytes 0-15/")
        assert len(stream_res.content) == 16

        art_res = client.get(f"/api/nas/art/{track_id}")
        assert art_res.status_code == 200
        assert "image/svg+xml" in art_res.headers["content-type"]


def test_download_device_only_by_default_and_rate_limit(isolated_env):
    _, _, tmp_path = isolated_env
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    def fake_download(url, start_time=None, end_time=None, preferred_metadata=None):
        f = staging_dir / f"track_{abs(hash(url)) % 10000}.mp3"
        f.write_bytes(b"ID3" + b"\x01" * 256)
        return str(f)

    with patch.object(backend_app, "DEFAULT_DOWNLOAD_DIR", str(staging_dir)), \
         patch.object(backend_app, "download_audio_to_mp3", side_effect=fake_download), \
         patch.object(backend_app, "save_file_to_nas") as mock_save_nas:
        with TestClient(backend_app.app) as client:
            for i in range(3):
                r = client.post(
                    "/api/download",
                    json={"url": f"https://music.youtube.com/watch?v=vid{i}", "title": f"Song {i}"},
                )
                assert r.status_code == 200
                assert r.headers.get("x-nas-archiving") == "false"
                assert r.headers.get("x-cache-hit") == "false"

            # Never saved to NAS by default
            mock_save_nas.assert_not_called()
            # Staging files cleaned up after response
            assert list(staging_dir.iterdir()) == []

            # 4th uncached download within 1 minute hits rate limit (429)
            r4 = client.post(
                "/api/download",
                json={"url": "https://music.youtube.com/watch?v=vid99", "title": "Song 99"},
            )
            assert r4.status_code == 429
            assert "retry-after" in r4.headers

            # Cached NAS track remains exempt from rate limit
            cached = client.post(
                "/api/download",
                json={
                    "url": "https://music.youtube.com/watch?v=AbaAxgufFA8",
                    "title": "Naatu Naatu",
                    "artist": "Rahul Sipligunj",
                },
            )
            assert cached.status_code == 200
            assert cached.headers.get("x-cache-hit") == "true"


def test_repeated_plays_auto_promote_on_5th_in_7_days(isolated_env):
    test_index, _, tmp_path = isolated_env
    base_ts = time.time()

    # Pre-seed an expired play 8 days ago (should be pruned & ignored)
    expired = test_index.record_qualified_play(
        "vid_fav", "Fav Song", "Artist", "vid_fav", "testclient",
        window_days=7, cooldown_sec=600, now_ts=base_ts - (8 * 86400),
    )
    assert expired["count_7d"] == 1

    # Add 4 recent qualified plays spaced >10 min apart -> total 4 in 7d (last at base_ts - 1200)
    for i in range(1, 5):
        res = test_index.record_qualified_play(
            "vid_fav", "Fav Song", "Artist", "vid_fav", "testclient",
            window_days=7, cooldown_sec=600, now_ts=base_ts - (5 - i) * 1200,
        )
    assert res["count_7d"] == 4

    # Same-client play within 10-min cooldown (300s after base_ts - 1200) is not counted
    dup = test_index.record_qualified_play(
        "vid_fav", "Fav Song", "Artist", "vid_fav", "testclient",
        window_days=7, cooldown_sec=600, now_ts=base_ts - 900,
    )
    assert dup["counted"] is False
    assert dup["count_7d"] == 4

    staged = tmp_path / "fav.mp3"
    staged.write_bytes(b"ID3" + b"\x02" * 128)

    with patch.object(backend_app, "download_audio_to_mp3", return_value=str(staged)), \
         patch.object(backend_app, "save_file_to_nas", return_value=str(staged)) as mock_nas:
        with TestClient(backend_app.app) as client:
            # Too short (<45s) -> ignored
            short_res = client.post(
                "/api/track/played",
                json={"video_id": "vid_fav", "title": "Fav Song", "artist": "Artist", "listened_sec": 12, "duration_sec": 200},
            )
            assert short_res.status_code == 200
            assert short_res.json()["counted"] is False
            assert short_res.json()["promoted"] is False

            # 5th qualified play -> auto-promotes to NAS!
            res5 = client.post(
                "/api/track/played",
                json={"video_id": "vid_fav", "title": "Fav Song", "artist": "Artist", "listened_sec": 60, "duration_sec": 200},
            )
            assert res5.status_code == 200
            body = res5.json()
            assert body["counted"] is True
            assert body["count_7d"] == 5
            assert body["promoted"] is True
            mock_nas.assert_called_once()


def test_stream_prepare_endpoint(isolated_env):
    mock_info = {"video_id": "vid123", "ext": "m4a", "abr": 130}
    with patch.object(backend_app.ytmusic_service, "resolve_audio_stream", return_value=mock_info) as mock_res:
        with TestClient(backend_app.app) as client:
            res = client.post("/api/stream/yt/vid123/prepare")
            assert res.status_code == 200
            assert res.json() == {"status": "ready", "video_id": "vid123", "codec": "M4A", "abr": 130}
            mock_res.assert_called_once_with("vid123", False)


def test_shared_playlists_crud_and_home_shelf(isolated_env):
    with patch.object(backend_app.ytmusic_service, "get_home_recommendations", return_value={"country": "IN", "shelves": [], "regions": []}):
        with TestClient(backend_app.app) as client:
            # Create playlist with initial track matching NAS track
            create_res = client.post(
                "/api/playlists",
                json={
                    "name": "Road Trip",
                    "description": "Shared drive mix",
                    "track": {
                        "id": "ytm:AbaAxgufFA8",
                        "source": "ytm",
                        "video_id": "AbaAxgufFA8",
                        "title": "Naatu Naatu",
                        "artist": "Rahul Sipligunj",
                        "duration_sec": 215,
                        "duration_text": "3:35",
                        "artwork_url": "https://example.com/art1.jpg",
                    },
                },
            )
            assert create_res.status_code == 200
            pl = create_res.json()
            pl_id = pl["playlist_id"]
            assert pl["name"] == "Road Trip"
            assert pl["track_count"] == 1

            # List & detail enrich on_nas state
            list_res = client.get("/api/playlists")
            assert list_res.status_code == 200
            assert len(list_res.json()["playlists"]) == 1

            detail_res = client.get(f"/api/playlists/{pl_id}")
            assert detail_res.status_code == 200
            assert detail_res.json()["tracks"][0]["on_nas"] is True

            # Duplicate add returns already_exists=True
            dup_res = client.post(
                f"/api/playlists/{pl_id}/tracks",
                json={"id": "ytm:AbaAxgufFA8", "video_id": "AbaAxgufFA8", "title": "Naatu Naatu", "artist": "Rahul Sipligunj"},
            )
            assert dup_res.status_code == 200
            assert dup_res.json()["already_exists"] is True

            # Membership lookup
            mem_res = client.get("/api/playlists/membership?track_key=ytm:AbaAxgufFA8")
            assert mem_res.status_code == 200
            assert pl_id in mem_res.json()["playlist_ids"]

            # Home includes Shared Playlists shelf
            home_res = client.get("/api/home?country=IN")
            assert home_res.status_code == 200
            assert any(s["id"] == "shared_playlists" for s in home_res.json()["shelves"])

            # Rename
            patch_res = client.patch(f"/api/playlists/{pl_id}", json={"name": "Late Night Drive"})
            assert patch_res.status_code == 200
            assert patch_res.json()["name"] == "Late Night Drive"

            # Remove track with colon in track_key
            rm_res = client.delete(f"/api/playlists/{pl_id}/tracks/ytm:AbaAxgufFA8")
            assert rm_res.status_code == 200
            assert client.get(f"/api/playlists/{pl_id}").json()["track_count"] == 0

            # Delete playlist
            del_res = client.delete(f"/api/playlists/{pl_id}")
            assert del_res.status_code == 200
            assert client.get(f"/api/playlists/{pl_id}").status_code == 404
