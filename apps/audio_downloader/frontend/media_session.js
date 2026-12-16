// media_session.js — Native OS lock-screen, Bluetooth & hardware media key integration

function toAbsoluteUrl(src) {
    if (!src) return '';
    try {
        return new URL(src, window.location.origin).href;
    } catch (_) {
        return src;
    }
}

export function updateMediaSessionMetadata(track, fallbackArtUrl) {
    if (!('mediaSession' in navigator) || !track) return;

    const rawArt = track.artwork_hd || track.artwork_url || track.artwork_small || fallbackArtUrl;
    const absMain = toAbsoluteUrl(rawArt);
    const artwork = absMain
        ? [
              { src: toAbsoluteUrl(track.artwork_small || rawArt), sizes: '226x226', type: 'image/jpeg' },
              { src: toAbsoluteUrl(track.artwork_url || rawArt), sizes: '544x544', type: 'image/jpeg' },
              { src: absMain, sizes: '1000x1000', type: 'image/jpeg' },
          ]
        : [];

    try {
        navigator.mediaSession.metadata = new MediaMetadata({
            title: track.title || 'Unknown Track',
            artist: track.artist || 'SoundVault',
            album: track.album || 'Single',
            artwork,
        });
    } catch (_) {}
}

export function setMediaPlaybackState(isPlaying) {
    if (!('mediaSession' in navigator)) return;
    try {
        navigator.mediaSession.playbackState = isPlaying ? 'playing' : 'paused';
    } catch (_) {}
}

export function syncMediaPositionState(audio) {
    if (!('mediaSession' in navigator) || !('setPositionState' in navigator.mediaSession)) return;
    if (!audio || !Number.isFinite(audio.duration) || audio.duration <= 0) return;

    const position = Math.min(Math.max(0, audio.currentTime || 0), audio.duration);
    try {
        navigator.mediaSession.setPositionState({
            duration: audio.duration,
            playbackRate: audio.playbackRate || 1.0,
            position,
        });
    } catch (_) {}
}

export function registerMediaSessionHandlers(player) {
    if (!('mediaSession' in navigator)) return;

    const actions = {
        play: () => player.play(),
        pause: () => player.pause(),
        previoustrack: () => player.prev(),
        nexttrack: () => player.next(),
        seekbackward: (details) => player.seekRelative(-(details?.seekOffset || 10)),
        seekforward: (details) => player.seekRelative(details?.seekOffset || 10),
        seekto: (details) => {
            if (typeof details?.seekTime === 'number') {
                player.seekTo(details.seekTime);
            }
        },
        stop: () => player.stop(),
    };

    for (const [action, handler] of Object.entries(actions)) {
        try {
            navigator.mediaSession.setActionHandler(action, handler);
        } catch (_) {}
    }
}
