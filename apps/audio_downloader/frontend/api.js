// api.js — Backend REST API client & remote frontend logger

export const Logger = {
    _send(level, message, args) {
        const payload = {
            level,
            message,
            timestamp: new Date().toISOString(),
            metadata: args.length > 0 ? { args: args.map((a) => (typeof a === 'object' ? JSON.stringify(a) : a)) } : null,
        };
        fetch('/api/log', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        }).catch(() => {});
    },
    debug(msg, ...args) {
        console.debug(`[DEBUG] ${msg}`, ...args);
        this._send('debug', msg, args);
    },
    info(msg, ...args) {
        console.info(`[INFO] ${msg}`, ...args);
        this._send('info', msg, args);
    },
    warn(msg, ...args) {
        console.warn(`[WARN] ${msg}`, ...args);
        this._send('warn', msg, args);
    },
    error(msg, ...args) {
        console.error(`[ERROR] ${msg}`, ...args);
        this._send('error', msg, args);
    },
};

async function fetchJson(url, options = {}) {
    const resp = await fetch(url, options);
    if (!resp.ok) {
        let detail = `HTTP ${resp.status}`;
        try {
            const data = await resp.json();
            detail = data.detail || detail;
        } catch (_) {}
        throw new Error(detail);
    }
    return resp.json();
}

export const api = {
    getHome(country = 'IN') {
        return fetchJson(`/api/home?country=${encodeURIComponent(country)}`);
    },
    search(query, filter = 'songs', country = 'IN') {
        return fetchJson(`/api/search?q=${encodeURIComponent(query)}&filter=${encodeURIComponent(filter)}&country=${encodeURIComponent(country)}`);
    },
    getAlbum(browseId, country = 'IN') {
        return fetchJson(`/api/album/${encodeURIComponent(browseId)}?country=${encodeURIComponent(country)}`);
    },
    getArtist(browseId, country = 'IN') {
        return fetchJson(`/api/artist/${encodeURIComponent(browseId)}?country=${encodeURIComponent(country)}`);
    },
    getRadio(videoId, country = 'IN') {
        return fetchJson(`/api/radio/${encodeURIComponent(videoId)}?country=${encodeURIComponent(country)}`);
    },
    getNasLibrary(query = '', limit = 250, offset = 0) {
        return fetchJson(`/api/nas/library?q=${encodeURIComponent(query)}&limit=${limit}&offset=${offset}`);
    },
    rescanNas(force = false) {
        return fetchJson(`/api/nas/rescan?force=${force}`, { method: 'POST' });
    },
    getPlaylists() {
        return fetchJson('/api/playlists');
    },
    getPlaylist(playlistId) {
        return fetchJson(`/api/playlists/${encodeURIComponent(playlistId)}`);
    },
    createPlaylist(name, description = '', track = null) {
        return fetchJson('/api/playlists', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, description, track }),
        });
    },
    updatePlaylist(playlistId, name, description = '') {
        return fetchJson(`/api/playlists/${encodeURIComponent(playlistId)}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, description }),
        });
    },
    deletePlaylist(playlistId) {
        return fetchJson(`/api/playlists/${encodeURIComponent(playlistId)}`, { method: 'DELETE' });
    },
    addTrackToPlaylist(playlistId, track) {
        return fetchJson(`/api/playlists/${encodeURIComponent(playlistId)}/tracks`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(track),
        });
    },
    removeTrackFromPlaylist(playlistId, trackKey) {
        return fetchJson(
            `/api/playlists/${encodeURIComponent(playlistId)}/tracks/${encodeURIComponent(trackKey)}`,
            { method: 'DELETE' }
        );
    },
    getPlaylistMembership(trackKey) {
        return fetchJson(`/api/playlists/membership?track_key=${encodeURIComponent(trackKey)}`);
    },
    getHealth() {
        return fetchJson('/health');
    },
    prepareStream(track) {
        if (!track || track.source === 'nas' || track.nas_track_id || !track.video_id) {
            return Promise.resolve({ status: 'local' });
        }
        return fetchJson(`/api/stream/yt/${encodeURIComponent(track.video_id)}/prepare`, {
            method: 'POST',
        });
    },
    reportTrackPlayed(track, listenedSec, durationSec) {
        if (!track || track.source === 'nas' || track.nas_track_id || !track.video_id) {
            return Promise.resolve({ counted: false });
        }
        return fetchJson('/api/track/played', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                video_id: track.video_id,
                title: track.title || '',
                artist: track.artist || '',
                album: track.album || '',
                artwork_url: track.artwork_hd || track.artwork_url || '',
                listened_sec: listenedSec,
                duration_sec: durationSec || track.duration_sec || 0,
            }),
        });
    },
    getStreamUrl(track) {
        if (!track) return '';
        if (track.source === 'nas' || track.nas_track_id) {
            const id = track.nas_track_id || track.track_id;
            if (id) return `/api/stream/nas/${encodeURIComponent(id)}`;
        }
        return `/api/stream/yt/${encodeURIComponent(track.video_id)}`;
    },
};
