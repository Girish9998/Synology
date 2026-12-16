// player.js — HTML5 Audio engine, queue/radio manager, Poweramp wavebar & dynamic theme

import { api, Logger } from './api.js';
import { GraphicEqualizer } from './equalizer.js';
import {
    registerMediaSessionHandlers,
    setMediaPlaybackState,
    syncMediaPositionState,
    updateMediaSessionMetadata,
} from './media_session.js';

export const FALLBACK_ART =
    'data:image/svg+xml;utf8,' +
    encodeURIComponent(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">' +
            '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">' +
            '<stop offset="0%" stop-color="#221b3a"/><stop offset="100%" stop-color="#0b0a12"/>' +
            '</linearGradient></defs>' +
            '<rect width="256" height="256" rx="28" fill="url(#g)"/>' +
            '<circle cx="128" cy="128" r="62" fill="none" stroke="#8b5cf6" stroke-width="6" opacity="0.55"/>' +
            '<circle cx="128" cy="128" r="18" fill="#8b5cf6"/></svg>'
    );

export function formatTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) return '0:00';
    const s = Math.floor(sec);
    const mins = Math.floor(s / 60);
    const rem = s % 60;
    return `${mins}:${rem.toString().padStart(2, '0')}`;
}

function buildTrackWaveform(trackId, barCount = 64) {
    let seed = 2166136261;
    const key = String(trackId || 'default');
    for (let i = 0; i < key.length; i++) {
        seed ^= key.charCodeAt(i);
        seed = Math.imul(seed, 16777619);
    }
    const bars = [];
    for (let i = 0; i < barCount; i++) {
        seed ^= seed << 13;
        seed ^= seed >>> 17;
        seed ^= seed << 5;
        const raw = ((seed >>> 0) % 100) / 100;
        const envelope = 0.25 + 0.7 * Math.sin(((i + 1) / (barCount + 2)) * Math.PI);
        bars.push(Math.min(1, Math.max(0.16, raw * 0.65 + envelope * 0.35)));
    }
    return bars;
}

export class MusicPlayer {
    constructor(onStateChange) {
        this.audio = document.getElementById('audioElement');
        this.wavebarCanvas = document.getElementById('wavebarCanvas');
        this.equalizer = new GraphicEqualizer(this.audio);
        this.onStateChange = onStateChange || (() => {});

        this.queue = [];
        this.currentIndex = -1;
        this.nextIndex = -1;
        this.shuffle = false;
        this.repeatMode = 'off'; // 'off' | 'all' | 'one'
        this.autoRadio = true;
        this.country = 'IN';
        this.waveformBars = buildTrackWaveform('init');
        this.isScrubbing = false;
        this._rafId = null;
        this._preloadedTrackId = null;
        this._listenSec = 0;
        this._lastPlaybackTime = null;
        this._playReported = false;

        registerMediaSessionHandlers(this);
        this._bindAudioEvents();
        this._bindWavebarEvents();

        document.addEventListener('visibilitychange', () => {
            if (!document.hidden && this.currentTrack) {
                setMediaPlaybackState(!this.audio.paused);
                syncMediaPositionState(this.audio);
            }
        });
    }

    get currentTrack() {
        if (this.currentIndex < 0 || this.currentIndex >= this.queue.length) return null;
        return this.queue[this.currentIndex];
    }

    _bindAudioEvents() {
        this.audio.addEventListener('play', () => {
            setMediaPlaybackState(true);
            syncMediaPositionState(this.audio);
            this._startRenderLoop();
            this.onStateChange('playback');
        });

        this.audio.addEventListener('pause', () => {
            setMediaPlaybackState(false);
            syncMediaPositionState(this.audio);
            this._stopRenderLoop();
            this._drawWavebar();
            this.onStateChange('playback');
        });

        this.audio.addEventListener('timeupdate', () => {
            const cur = this.audio.currentTime || 0;
            if (!this.audio.paused && this._lastPlaybackTime !== null) {
                const delta = cur - this._lastPlaybackTime;
                if (delta > 0 && delta <= 2.5) {
                    this._listenSec += delta;
                }
            }
            this._lastPlaybackTime = cur;

            // Preload next track after 5s of smooth playback on current track
            if (this._listenSec >= 5) {
                this._preloadNextTrack();
            }

            // Report qualified play once >=45s (or >=50% if short) listened
            const track = this.currentTrack;
            const totalDur = Number.isFinite(this.audio.duration) ? this.audio.duration : track?.duration_sec || 0;
            const minListen = Math.min(45, totalDur > 0 ? Math.max(10, totalDur * 0.5) : 45);
            if (!this._playReported && track && this._listenSec >= minListen) {
                this._playReported = true;
                api.reportTrackPlayed(track, this._listenSec, totalDur)
                    .then((res) => {
                        if (res?.promoted) {
                            this.onStateChange('promoted', track);
                        }
                    })
                    .catch(() => {});
            }

            if (!this.isScrubbing) {
                this._drawWavebar();
                this.onStateChange('time');
            }
        });

        this.audio.addEventListener('loadedmetadata', () => {
            syncMediaPositionState(this.audio);
            this._drawWavebar();
            this.onStateChange('time');
        });

        this.audio.addEventListener('seeked', () => {
            syncMediaPositionState(this.audio);
            this._drawWavebar();
        });

        this.audio.addEventListener('ended', () => {
            if (this.repeatMode === 'one') {
                this.audio.currentTime = 0;
                this.play();
                return;
            }
            this.next(true);
        });

        this.audio.addEventListener('error', () => {
            const track = this.currentTrack;
            Logger.error('HTML5 audio playback error', track ? track.title : 'none');
            this.onStateChange('error', 'Playback stream failed. Trying next track…');
        });
    }

    _bindWavebarEvents() {
        if (!this.wavebarCanvas) return;

        const seekFromClientX = (clientX) => {
            const rect = this.wavebarCanvas.getBoundingClientRect();
            const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
            if (Number.isFinite(this.audio.duration) && this.audio.duration > 0) {
                this.audio.currentTime = ratio * this.audio.duration;
                this._drawWavebar();
                this.onStateChange('time');
            }
        };

        this.wavebarCanvas.addEventListener('pointerdown', (e) => {
            this.isScrubbing = true;
            this.wavebarCanvas.setPointerCapture(e.pointerId);
            seekFromClientX(e.clientX);
        });

        this.wavebarCanvas.addEventListener('pointermove', (e) => {
            if (this.isScrubbing) seekFromClientX(e.clientX);
        });

        const endScrub = () => {
            if (this.isScrubbing) {
                this.isScrubbing = false;
                syncMediaPositionState(this.audio);
            }
        };
        this.wavebarCanvas.addEventListener('pointerup', endScrub);
        this.wavebarCanvas.addEventListener('pointercancel', endScrub);
    }

    _startRenderLoop() {
        if (this._rafId) return;
        const tick = () => {
            this._drawWavebar();
            this._rafId = requestAnimationFrame(tick);
        };
        this._rafId = requestAnimationFrame(tick);
    }

    _stopRenderLoop() {
        if (this._rafId) {
            cancelAnimationFrame(this._rafId);
            this._rafId = null;
        }
    }

    _drawWavebar() {
        const canvas = this.wavebarCanvas;
        if (!canvas) return;
        const ctx = canvas.getContext('2d');
        if (!ctx) return;

        const width = canvas.width;
        const height = canvas.height;
        ctx.clearRect(0, 0, width, height);

        const bars = this.waveformBars;
        const count = bars.length;
        const gap = 3;
        const barWidth = Math.max(2, (width - gap * (count - 1)) / count);

        const progress =
            Number.isFinite(this.audio.duration) && this.audio.duration > 0
                ? this.audio.currentTime / this.audio.duration
                : 0;

        const liveEnergy = !this.audio.paused ? this.equalizer.getEnergyBars(count) : null;
        const accentRgb = getComputedStyle(document.documentElement).getPropertyValue('--accent-rgb').trim() || '139, 92, 246';

        for (let i = 0; i < count; i++) {
            const x = i * (barWidth + gap);
            const ratio = i / count;
            let amp = bars[i];
            if (liveEnergy && ratio <= progress + 0.03) {
                amp = Math.min(1, amp * 0.72 + liveEnergy[i] * 0.48);
            }
            const barH = Math.max(6, amp * (height - 10));
            const y = (height - barH) / 2;

            if (ratio <= progress) {
                ctx.fillStyle = `rgb(${accentRgb})`;
            } else {
                ctx.fillStyle = 'rgba(255, 255, 255, 0.22)';
            }

            ctx.beginPath();
            ctx.roundRect(x, y, barWidth, barH, barWidth / 2);
            ctx.fill();
        }
    }

    _extractDynamicAccent(artUrl) {
        const setAccent = (r, g, b) => {
            document.documentElement.style.setProperty('--accent-rgb', `${r}, ${g}, ${b}`);
        };
        if (!artUrl || artUrl.startsWith('data:')) {
            setAccent(139, 92, 246);
            return;
        }
        const probe = new Image();
        probe.crossOrigin = 'anonymous';
        probe.onload = () => {
            try {
                const c = document.createElement('canvas');
                c.width = 16;
                c.height = 16;
                const ctx = c.getContext('2d');
                ctx.drawImage(probe, 0, 0, 16, 16);
                const data = ctx.getImageData(0, 0, 16, 16).data;
                let r = 0, g = 0, b = 0, hits = 0;
                for (let i = 0; i < data.length; i += 4) {
                    const lum = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
                    if (lum > 35 && lum < 225) {
                        r += data[i];
                        g += data[i + 1];
                        b += data[i + 2];
                        hits++;
                    }
                }
                if (hits > 0) {
                    const boost = 1.15;
                    setAccent(
                        Math.min(245, Math.round((r / hits) * boost)),
                        Math.min(245, Math.round((g / hits) * boost)),
                        Math.min(245, Math.round((b / hits) * boost))
                    );
                }
            } catch (_) {
                setAccent(139, 92, 246);
            }
        };
        probe.onerror = () => setAccent(139, 92, 246);
        probe.src = artUrl;
    }

    async playTrackList(tracks, startIndex = 0, fetchRadioIfSingle = false) {
        if (!Array.isArray(tracks) || tracks.length === 0) return;
        this.queue = tracks.map((t) => ({ ...t }));
        this.currentIndex = Math.max(0, Math.min(startIndex, this.queue.length - 1));
        await this._loadAndPlayCurrent();

        const track = this.currentTrack;
        if (fetchRadioIfSingle && this.autoRadio && track?.video_id) {
            this._appendRadio(track.video_id);
        }
    }

    _computeNextIndex(fromEnded = false) {
        if (this.queue.length === 0) return -1;
        if (this.shuffle && this.queue.length > 1) {
            let pick;
            do {
                pick = Math.floor(Math.random() * this.queue.length);
            } while (pick === this.currentIndex);
            return pick;
        }
        const candidate = this.currentIndex + 1;
        if (candidate >= this.queue.length) {
            return this.repeatMode === 'all' || !fromEnded ? 0 : -1;
        }
        return candidate;
    }

    _preloadNextTrack() {
        if (this.nextIndex < 0 || this.nextIndex >= this.queue.length) {
            this.nextIndex = this._computeNextIndex(false);
        }
        const nextTrack = this.nextIndex >= 0 ? this.queue[this.nextIndex] : null;
        if (!nextTrack || this._preloadedTrackId === nextTrack.id) return;
        this._preloadedTrackId = nextTrack.id;

        api.prepareStream(nextTrack)
            .then(() => {
                const url = api.getStreamUrl(nextTrack);
                if (url) {
                    fetch(url, { headers: { Range: 'bytes=0-262143' } }).catch(() => {});
                }
            })
            .catch(() => {});
    }

    async _appendRadio(videoId) {
        try {
            const data = await api.getRadio(videoId, this.country);
            const existingIds = new Set(this.queue.map((t) => t.id));
            const additions = (data.tracks || []).filter((t) => !existingIds.has(t.id));
            if (additions.length > 0) {
                this.queue.push(...additions);
                if (this.nextIndex === -1) {
                    this.nextIndex = this._computeNextIndex(false);
                }
                this.onStateChange('queue');
            }
        } catch (err) {
            Logger.warn('Radio queue fetch skipped:', err.message);
        }
    }

    enqueueTrack(track) {
        if (!track) return;
        this.queue.push({ ...track });
        this.onStateChange('queue');
        if (this.currentIndex === -1) {
            this.currentIndex = 0;
            this._loadAndPlayCurrent();
        }
    }

    removeFromQueue(index) {
        if (index < 0 || index >= this.queue.length || index === this.currentIndex) return;
        this.queue.splice(index, 1);
        if (index < this.currentIndex) this.currentIndex--;
        this.onStateChange('queue');
    }

    async jumpToIndex(index) {
        if (index < 0 || index >= this.queue.length) return;
        this.currentIndex = index;
        await this._loadAndPlayCurrent();
    }

    async _loadAndPlayCurrent() {
        const track = this.currentTrack;
        if (!track) return;

        this._listenSec = 0;
        this._lastPlaybackTime = null;
        this._playReported = false;
        this._preloadedTrackId = null;
        this.nextIndex = this._computeNextIndex(false);

        this.waveformBars = buildTrackWaveform(track.id);
        this._drawWavebar();

        const streamUrl = api.getStreamUrl(track);
        this.audio.src = streamUrl;
        this.audio.load();

        const artUrl = track.artwork_hd || track.artwork_url || track.artwork_small || FALLBACK_ART;
        this._extractDynamicAccent(track.artwork_small || artUrl);
        updateMediaSessionMetadata(track, FALLBACK_ART);
        this.onStateChange('track');

        await this.play();
    }

    async play() {
        if (!this.currentTrack) return;
        this.equalizer.initOnGesture();
        try {
            await this.audio.play();
        } catch (err) {
            Logger.warn('Audio play interrupted:', err.message);
        }
    }

    pause() {
        this.audio.pause();
    }

    togglePlay() {
        if (this.audio.paused) {
            this.play();
        } else {
            this.pause();
        }
    }

    stop() {
        this.audio.pause();
        this.audio.currentTime = 0;
        setMediaPlaybackState(false);
        this.onStateChange('playback');
    }

    seekTo(seconds) {
        if (!Number.isFinite(this.audio.duration)) return;
        this.audio.currentTime = Math.min(Math.max(0, seconds), this.audio.duration);
        syncMediaPositionState(this.audio);
        this._drawWavebar();
        this.onStateChange('time');
    }

    seekRelative(delta) {
        this.seekTo((this.audio.currentTime || 0) + delta);
    }

    next(fromEnded = false) {
        if (this.queue.length === 0) return;

        let nextIdx = this.nextIndex;
        if (nextIdx < 0 || nextIdx >= this.queue.length || nextIdx === this.currentIndex) {
            nextIdx = this._computeNextIndex(fromEnded);
        } else if (fromEnded && this.repeatMode === 'off' && !this.shuffle && this.currentIndex === this.queue.length - 1) {
            nextIdx = -1;
        }

        if (nextIdx === -1) {
            this.pause();
            return;
        }

        this.currentIndex = nextIdx;
        this._loadAndPlayCurrent();

        // Top up radio if nearing end of queue
        const track = this.currentTrack;
        if (this.autoRadio && track?.video_id && this.queue.length - this.currentIndex <= 2) {
            this._appendRadio(track.video_id);
        }
    }

    prev() {
        if (this.queue.length === 0) return;
        if ((this.audio.currentTime || 0) > 4) {
            this.seekTo(0);
            return;
        }
        this.currentIndex = this.currentIndex > 0 ? this.currentIndex - 1 : this.queue.length - 1;
        this._loadAndPlayCurrent();
    }

    toggleShuffle() {
        this.shuffle = !this.shuffle;
        this.nextIndex = this._computeNextIndex(false);
        this._preloadedTrackId = null;
        this.onStateChange('modes');
    }

    cycleRepeat() {
        const order = ['off', 'all', 'one'];
        this.repeatMode = order[(order.indexOf(this.repeatMode) + 1) % order.length];
        this.nextIndex = this._computeNextIndex(false);
        this.onStateChange('modes');
    }

    setPlaybackRate(rate) {
        this.audio.playbackRate = Number(rate) || 1.0;
        syncMediaPositionState(this.audio);
    }
}
