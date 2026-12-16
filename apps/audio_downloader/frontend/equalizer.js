// equalizer.js — Poweramp-inspired 5-band Web Audio Graphic Equalizer (iOS lock-screen safe)

const STORAGE_KEY = 'powernas_eq_v1';

export const isIOSDevice = () =>
    /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);

export const EQ_BANDS = [
    { freq: 60, label: '60Hz' },
    { freq: 230, label: '230Hz' },
    { freq: 910, label: '910Hz' },
    { freq: 3600, label: '3.6k' },
    { freq: 14000, label: '14k' },
];

export const EQ_PRESETS = {
    flat: { preamp: 0, gains: [0, 0, 0, 0, 0] },
    bass: { preamp: -1.5, gains: [6.5, 4.0, 0.5, 1.0, 2.0] },
    treble_bass: { preamp: -2.0, gains: [5.5, 2.0, -1.5, 3.0, 5.5] },
    vocal: { preamp: -1.0, gains: [-2.0, 0.5, 4.5, 3.5, 1.0] },
    rock: { preamp: -1.5, gains: [4.5, 2.0, -1.0, 2.5, 4.5] },
    electronic: { preamp: -2.0, gains: [6.0, 3.0, 0.0, 3.5, 5.0] },
};

export class GraphicEqualizer {
    constructor(audioElement) {
        this.audio = audioElement;
        this.ctx = null;
        this.source = null;
        this.preampNode = null;
        this.filters = [];
        this.analyser = null;
        this.freqData = null;

        this.state = this._loadState();

        // Resume Web Audio if OS suspended it during background/lock transitions
        document.addEventListener('visibilitychange', () => {
            if (this.ctx && this.ctx.state === 'suspended' && !this.audio.paused) {
                this.ctx.resume().catch(() => {});
            }
        });
    }

    _loadState() {
        const defaults = {
            // Leave Web Audio un-attached by default on iOS so screen-lock audio plays natively
            enabled: !isIOSDevice(),
            preset: 'flat',
            preamp: 0,
            gains: [0, 0, 0, 0, 0],
        };
        try {
            const raw = localStorage.getItem(STORAGE_KEY);
            if (raw) {
                const parsed = JSON.parse(raw);
                return { ...defaults, ...parsed };
            }
        } catch (_) {}
        return defaults;
    }

    _saveState() {
        try {
            localStorage.setItem(STORAGE_KEY, JSON.stringify(this.state));
        } catch (_) {}
    }

    initOnGesture() {
        // Keep <audio> natively routed until EQ is actually enabled (critical for iOS lock-screen audio)
        if (!this.state.enabled && !this.ctx) {
            return;
        }

        if (!this.ctx) {
            const AudioCtx = window.AudioContext || window.webkitAudioContext;
            if (!AudioCtx) return;

            this.ctx = new AudioCtx();
            this.source = this.ctx.createMediaElementSource(this.audio);
            this.preampNode = this.ctx.createGain();
            this.analyser = this.ctx.createAnalyser();
            this.analyser.fftSize = 128;
            this.freqData = new Uint8Array(this.analyser.frequencyBinCount);

            this.filters = EQ_BANDS.map((band) => {
                const filter = this.ctx.createBiquadFilter();
                filter.type = 'peaking';
                filter.frequency.value = band.freq;
                filter.Q.value = 1.1;
                filter.gain.value = 0;
                return filter;
            });

            let prev = this.source;
            prev.connect(this.preampNode);
            prev = this.preampNode;
            for (const f of this.filters) {
                prev.connect(f);
                prev = f;
            }
            prev.connect(this.analyser);
            this.analyser.connect(this.ctx.destination);
        }

        if (this.ctx && this.ctx.state === 'suspended') {
            this.ctx.resume().catch(() => {});
        }
        this._applyToNodes();
    }

    _applyToNodes() {
        if (!this.ctx || !this.preampNode) return;
        const active = this.state.enabled;
        const preampGain = active ? Math.pow(10, (this.state.preamp || 0) / 20) : 1.0;
        this.preampNode.gain.setTargetAtTime(preampGain, this.ctx.currentTime, 0.02);

        this.filters.forEach((filter, idx) => {
            const db = active ? (this.state.gains[idx] || 0) : 0;
            filter.gain.setTargetAtTime(db, this.ctx.currentTime, 0.02);
        });
    }

    setEnabled(enabled) {
        this.state.enabled = Boolean(enabled);
        this._saveState();
        if (this.state.enabled && !this.audio.paused) {
            this.initOnGesture();
        }
        this._applyToNodes();
    }

    setPreamp(db) {
        this.state.preamp = Number(db);
        this.state.preset = 'custom';
        this._saveState();
        this._applyToNodes();
    }

    setBandGain(index, db) {
        this.state.gains[index] = Number(db);
        this.state.preset = 'custom';
        this._saveState();
        this._applyToNodes();
    }

    applyPreset(presetName) {
        const preset = EQ_PRESETS[presetName];
        if (!preset) return;
        this.state.preset = presetName;
        this.state.preamp = preset.preamp;
        this.state.gains = [...preset.gains];
        this._saveState();
        this._applyToNodes();
    }

    getEnergyBars(barCount = 48) {
        if (!this.analyser || !this.freqData || !this.state.enabled) return null;
        this.analyser.getByteFrequencyData(this.freqData);
        const step = Math.max(1, Math.floor(this.freqData.length / barCount));
        const bars = [];
        for (let i = 0; i < barCount; i++) {
            const idx = Math.min(this.freqData.length - 1, i * step);
            bars.push(this.freqData[idx] / 255);
        }
        return bars;
    }
}
