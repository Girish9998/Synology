// app.js — SoundVault Music App Orchestrator (Views, Search, Library, Download, EQ & Gestures)

import { api, Logger } from './api.js';
import { EQ_BANDS, isIOSDevice } from './equalizer.js';
import { FALLBACK_ART, formatTime, MusicPlayer } from './player.js';

const SETTINGS_KEY = 'soundvault_settings_v1';
const MAX_CLIENT_CONCURRENT_DOWNLOADS = 2;

function loadSettings() {
    const defaults = {
        country: 'IN',
        eqEnabled: !isIOSDevice(),
        autoRadio: true,
        playbackRate: 1.0,
    };
    try {
        const raw = localStorage.getItem(SETTINGS_KEY);
        if (raw) return { ...defaults, ...JSON.parse(raw) };
    } catch (_) {}
    return defaults;
}

function saveSettings(settings) {
    try {
        localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings));
    } catch (_) {}
}

function showToast(message) {
    const container = document.getElementById('toastContainer');
    if (!container) return;
    const el = document.createElement('div');
    el.className = 'toast';
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => el.remove(), 3800);
}

function escapeHtml(text) {
    return String(text || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

(function initApp() {
    Logger.info('SoundVault frontend initialized.');

    if ('serviceWorker' in navigator) {
        navigator.serviceWorker.register('/sw.js').catch(() => {});
    }

    const settings = loadSettings();
    let currentView = 'home';
    let previousView = 'home';
    let currentSearchFilter = 'songs';
    let lastSearchResults = [];
    let nasTracksCache = [];
    let downloadingIds = new Set();

    const player = new MusicPlayer((eventType, payload) => {
        if (eventType === 'track') {
            renderPlayerTrack();
            ensurePlaybackHistoryGuard();
        }
        if (eventType === 'playback') renderPlaybackButtons();
        if (eventType === 'time') renderPlayerTime();
        if (eventType === 'modes') renderModeButtons();
        if (eventType === 'queue') renderQueueDrawer();
        if (eventType === 'promoted' && payload) {
            payload.on_nas = true;
            nasTracksCache = [];
        }
        if (eventType === 'error' && payload) showToast(`⚠️ ${payload}`);
    });

    player.country = settings.country;
    player.autoRadio = settings.autoRadio;
    player.equalizer.setEnabled(settings.eqEnabled);
    player.setPlaybackRate(settings.playbackRate);

    // --- View Navigation & Mobile History Stack ---
    function applyDrawerState(drawerName) {
        if (drawerName === 'eq') {
            queueDrawer?.classList.add('hidden');
            eqDrawer?.classList.remove('hidden');
            renderEqBands();
        } else if (drawerName === 'queue') {
            eqDrawer?.classList.add('hidden');
            queueDrawer?.classList.remove('hidden');
            renderQueueDrawer();
        } else {
            eqDrawer?.classList.add('hidden');
            queueDrawer?.classList.add('hidden');
        }
    }

    function applyNowPlayingState(isOpen) {
        if (isOpen) {
            npSheet?.classList.add('open');
            npSheet?.setAttribute('aria-hidden', 'false');
        } else {
            npSheet?.classList.remove('open');
            npSheet?.setAttribute('aria-hidden', 'true');
            applyDrawerState(null);
        }
    }

    function pushUiHistory(state) {
        try {
            history.pushState({ ...state, isRoot: false }, '');
        } catch (_) {}
    }

    function ensurePlaybackHistoryGuard() {
        if (history.state?.isRoot) {
            try {
                history.pushState({ view: 'home', nowPlayingOpen: false, drawer: null, playbackGuard: true }, '');
            } catch (_) {}
        }
    }

    try {
        history.replaceState({ view: 'home', nowPlayingOpen: false, drawer: null, isRoot: true }, '');
    } catch (_) {}

    function switchView(viewName, pushHist = true) {
        if (viewName === currentView) {
            applyNowPlayingState(false);
            return;
        }
        if (viewName !== 'detail') previousView = currentView;
        currentView = viewName;

        document.querySelectorAll('.view').forEach((v) => v.classList.remove('active'));
        const target = document.getElementById(`view-${viewName}`);
        if (target) target.classList.add('active');

        document.querySelectorAll('.nav-btn').forEach((btn) => {
            btn.classList.toggle('active', btn.dataset.view === viewName);
        });

        applyNowPlayingState(false);

        if (pushHist) {
            pushUiHistory({ view: currentView, nowPlayingOpen: false, drawer: null });
        }

        if (viewName === 'library' && nasTracksCache.length === 0) {
            loadNasLibrary();
        }
        if (viewName === 'playlists') {
            loadPlaylists();
        }
    }

    window.addEventListener('popstate', (event) => {
        const st = event.state || { view: 'home', nowPlayingOpen: false, drawer: null, isRoot: true };
        const targetView = st.view || 'home';
        if (targetView !== currentView) {
            currentView = targetView;
            document.querySelectorAll('.view').forEach((v) => v.classList.remove('active'));
            document.getElementById(`view-${targetView}`)?.classList.add('active');
            document.querySelectorAll('.nav-btn').forEach((btn) => {
                btn.classList.toggle('active', btn.dataset.view === targetView);
            });
            if (targetView === 'library' && nasTracksCache.length === 0) {
                loadNasLibrary();
            }
            if (targetView === 'playlists') {
                loadPlaylists();
            }
        }
        applyNowPlayingState(Boolean(st.nowPlayingOpen));
        if (st.nowPlayingOpen) {
            applyDrawerState(st.drawer || null);
        }
        if (st.isRoot && !player.audio.paused) {
            showToast('Swipe Home to minimize app — music keeps playing');
        }
    });

    document.querySelectorAll('.nav-btn').forEach((btn) => {
        btn.addEventListener('click', () => switchView(btn.dataset.view));
    });

    document.getElementById('homeRegionBtn')?.addEventListener('click', () => switchView('settings'));
    document.getElementById('homeSettingsBtn')?.addEventListener('click', () => switchView('settings'));
    document.getElementById('detailBackBtn')?.addEventListener('click', () => {
        if (history.state?.view === 'detail') {
            history.back();
        } else {
            switchView(previousView || 'home', false);
        }
    });

    // --- Download Track (Device-Only by Default + Deduplication + Throttling) ---
    async function downloadTrack(track, btnEl = null) {
        if (!track) return;
        const lockKey = track.id || track.url;
        if (downloadingIds.has(lockKey)) return;

        const isCachedLocal = track.source === 'nas' || Boolean(track.nas_track_id);
        if (!isCachedLocal && downloadingIds.size >= MAX_CLIENT_CONCURRENT_DOWNLOADS) {
            showToast(`⏳ Max ${MAX_CLIENT_CONCURRENT_DOWNLOADS} active downloads — please wait a moment.`);
            return;
        }
        downloadingIds.add(lockKey);

        const origText = btnEl ? btnEl.textContent : '';
        if (btnEl) {
            btnEl.textContent = '⏳';
            btnEl.disabled = true;
        }

        try {
            let response;
            if (isCachedLocal) {
                const nasId = track.nas_track_id || track.track_id;
                showToast(`⚡ Serving "${track.title}" from local library…`);
                response = await fetch(`/api/nas/download/${encodeURIComponent(nasId)}`);
            } else {
                showToast(`⬇ Preparing MP3 for "${track.title}"…`);
                response = await fetch('/api/download', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', Accept: 'audio/mpeg' },
                    body: JSON.stringify({
                        url: track.yt_url || `https://music.youtube.com/watch?v=${track.video_id}`,
                        video_id: track.video_id,
                        title: track.title,
                        artist: track.artist,
                        album: track.album,
                        artwork_url: track.artwork_hd || track.artwork_url,
                    }),
                });
            }

            if (!response.ok) {
                let errMsg = `Download failed (${response.status})`;
                try {
                    const errJson = await response.json();
                    errMsg = errJson.detail || errMsg;
                } catch (_) {}
                throw new Error(errMsg);
            }

            const blob = await response.blob();
            const blobUrl = URL.createObjectURL(blob);
            const disp = response.headers.get('content-disposition') || '';
            const match = disp.match(/filename\*?=(?:UTF-8'')?["']?([^"';]+)["']?/i);
            const filename = match && match[1] ? decodeURIComponent(match[1]) : `${track.title || 'track'}.mp3`;

            const a = document.createElement('a');
            a.href = blobUrl;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            URL.revokeObjectURL(blobUrl);

            const cacheHit = response.headers.get('x-cache-hit') === 'true';
            const nasArchiving = response.headers.get('x-nas-archiving') === 'true';
            if (cacheHit) {
                showToast(`⚡ Saved "${track.title}" (Instant local copy)`);
            } else if (nasArchiving) {
                showToast(`✅ Saved "${track.title}" to your device & library`);
                track.on_nas = true;
                nasTracksCache = [];
            } else {
                showToast(`✅ Downloaded "${track.title}" to your device`);
            }
        } catch (err) {
            Logger.error('Track download failed:', err);
            showToast(`❌ ${err.message}`);
        } finally {
            downloadingIds.delete(lockKey);
            if (btnEl) {
                btnEl.textContent = origText;
                btnEl.disabled = false;
            }
        }
    }

    // --- Reusable UI Builders ---
    function createTrackRow(track, index, trackList, fetchRadioOnClick = false, options = {}) {
        const row = document.createElement('div');
        const isPlaying = player.currentTrack?.id === track.id;
        row.className = `track-row${isPlaying ? ' playing' : ''}`;
        const art = track.artwork_small || track.artwork_url || FALLBACK_ART;
        const localDot = track.on_nas ? '<span class="local-dot" title="Available in local library"></span>' : '';
        const codecText = track.codec ? `${track.codec}${track.bitrate ? ` ${track.bitrate}k` : ''}` : '';
        const removeBtnHtml = options.onRemove
            ? '<button class="icon-btn small pl-rm-btn" type="button" title="Remove from Playlist">✕</button>'
            : '';

        row.innerHTML = `
            <img class="track-thumb" src="${escapeHtml(art)}" alt="" loading="lazy" />
            <div class="track-info">
                <div class="track-title-line">
                    <span class="track-title">${escapeHtml(track.title)}</span>
                    ${localDot}
                </div>
                <div class="track-sub">${escapeHtml(track.artist)}${track.album ? ` • ${escapeHtml(track.album)}` : ''}${codecText ? ` • ${escapeHtml(codecText)}` : ''}</div>
            </div>
            <div class="track-actions">
                <span class="track-dur">${escapeHtml(track.duration_text || '')}</span>
                <button class="icon-btn small pl-add-btn" type="button" title="Add to Playlist">♫+</button>
                <button class="icon-btn small queue-add-btn" type="button" title="Add to Queue">+</button>
                ${removeBtnHtml}
            </div>
        `;

        row.querySelector('.track-thumb').onerror = (e) => {
            e.target.src = FALLBACK_ART;
        };

        row.addEventListener('click', (e) => {
            if (e.target.closest('.queue-add-btn') || e.target.closest('.pl-add-btn') || e.target.closest('.pl-rm-btn')) return;
            player.playTrackList(trackList, index, fetchRadioOnClick);
        });

        row.querySelector('.pl-add-btn').addEventListener('click', (e) => {
            e.stopPropagation();
            openPlaylistModal(track);
        });

        row.querySelector('.queue-add-btn').addEventListener('click', (e) => {
            e.stopPropagation();
            player.enqueueTrack(track);
            showToast(`➕ Queued "${track.title}"`);
        });

        if (options.onRemove) {
            row.querySelector('.pl-rm-btn')?.addEventListener('click', (e) => {
                e.stopPropagation();
                options.onRemove(track, row);
            });
        }

        return row;
    }

    function buildCardArtworkMarkup(item, kind) {
        if (kind === 'playlists' && Array.isArray(item.artworks) && item.artworks.length >= 4) {
            const imgs = item.artworks
                .slice(0, 4)
                .map((u) => `<img src="${escapeHtml(u)}" alt="" loading="lazy" />`)
                .join('');
            return `<div class="playlist-mosaic">${imgs}</div>`;
        }
        const art = item.artwork_url || item.artwork_small || FALLBACK_ART;
        return `<img src="${escapeHtml(art)}" alt="" loading="lazy" />`;
    }

    function createMediaCard(item, index, list, kind) {
        const card = document.createElement('div');
        card.className = 'media-card';
        const subText =
            kind === 'playlists'
                ? `${item.track_count ?? 0} song${(item.track_count ?? 0) === 1 ? '' : 's'}`
                : kind === 'albums'
                ? `${item.artist || ''}${item.year ? ` • ${item.year}` : ''}`
                : item.artist || item.subscribers || '';
        const titleText = item.title || item.name || 'Untitled';
        const localDot = item.on_nas ? '<span class="card-local-dot" title="Available in local library"></span>' : '';
        const showPlayOverlay = kind === 'tracks' || kind === 'playlists';

        card.innerHTML = `
            <div class="card-art-wrap">
                ${buildCardArtworkMarkup(item, kind)}
                ${localDot}
                ${
                    showPlayOverlay
                        ? `<div class="card-overlay-actions">
                            <button class="card-mini-btn play" type="button" title="Play">▶</button>
                           </div>`
                        : ''
                }
            </div>
            <div class="card-title">${escapeHtml(titleText)}</div>
            <div class="card-sub">${escapeHtml(subText)}</div>
        `;

        card.querySelectorAll('img').forEach((img) => {
            img.onerror = (e) => {
                e.target.src = FALLBACK_ART;
            };
        });

        card.addEventListener('click', async (e) => {
            if (kind === 'playlists') {
                if (e.target.closest('.card-mini-btn.play')) {
                    e.stopPropagation();
                    try {
                        const pl = await api.getPlaylist(item.playlist_id);
                        if (pl.tracks?.length) {
                            player.playTrackList(pl.tracks, 0, false);
                        } else {
                            showToast('Playlist has no songs yet.');
                        }
                    } catch (err) {
                        showToast(`❌ ${err.message}`);
                    }
                    return;
                }
                openPlaylistDetail(item.playlist_id);
            } else if (kind === 'tracks') {
                player.playTrackList(list, index, item.source === 'ytm');
            } else if (item.type === 'album' || kind === 'albums') {
                openAlbumDetail(item.browse_id);
            } else if (item.type === 'artist' || kind === 'artists') {
                openArtistDetail(item.browse_id);
            }
        });

        return card;
    }

    // --- Home View ---
    async function loadHome() {
        const shelvesEl = document.getElementById('homeShelves');
        const regionLabel = document.getElementById('activeRegionLabel');
        if (regionLabel) regionLabel.textContent = settings.country;
        if (shelvesEl) shelvesEl.innerHTML = '<div class="skeleton-block">Loading library &amp; music recommendations…</div>';

        try {
            const data = await api.getHome(settings.country);
            updateNasStatusIndicators(data.nas_status);
            shelvesEl.innerHTML = '';

            if (!data.shelves || data.shelves.length === 0) {
                shelvesEl.innerHTML = '<div class="empty-state">No recommendations loaded yet. Try searching or rescanning your library.</div>';
                return;
            }

            data.shelves.forEach((shelf) => {
                const section = document.createElement('section');
                section.className = 'shelf';
                section.innerHTML = `
                    <div class="shelf-head">
                        <h2>${escapeHtml(shelf.title)}</h2>
                        <span>${escapeHtml(shelf.subtitle || '')}</span>
                    </div>
                `;
                const row = document.createElement('div');
                row.className = 'shelf-row';
                (shelf.items || []).forEach((item, idx) => {
                    row.appendChild(createMediaCard(item, idx, shelf.items, shelf.kind || 'tracks'));
                });
                section.appendChild(row);
                shelvesEl.appendChild(section);
            });
        } catch (err) {
            Logger.error('Home load failed:', err);
            shelvesEl.innerHTML = `<div class="empty-state">Failed loading Home: ${escapeHtml(err.message)}</div>`;
        }
    }

    function updateNasStatusIndicators(status) {
        if (!status) return;
        const navCount = document.getElementById('navNasCount');
        const navBadge = document.getElementById('navNasBadge');
        if (navCount) {
            navCount.textContent = status.accessible ? `Library • ${status.total_tracks} tracks` : 'Library Offline';
        }
        if (navBadge) {
            navBadge.classList.toggle('offline', !status.accessible);
        }
        const diagStatus = document.getElementById('diagLibStatus');
        const diagCount = document.getElementById('diagTrackCount');
        if (diagStatus) {
            diagStatus.innerHTML = status.accessible
                ? '<span class="local-dot"></span> Connected'
                : 'Offline';
        }
        if (diagCount) diagCount.textContent = String(status.total_tracks ?? 0);
    }

    document.getElementById('homeRefreshBtn')?.addEventListener('click', loadHome);

    // --- Search View ---
    const searchInput = document.getElementById('searchInput');
    const searchClearBtn = document.getElementById('searchClearBtn');
    const searchResultsEl = document.getElementById('searchResults');

    async function runSearch() {
        const q = (searchInput?.value || '').trim();
        if (!q) return;
        searchResultsEl.innerHTML = '<div class="skeleton-block">Searching clean music catalog…</div>';

        try {
            const data = await api.search(q, currentSearchFilter, settings.country);
            lastSearchResults = data.results || [];
            renderSearchResults();
        } catch (err) {
            searchResultsEl.innerHTML = `<div class="empty-state">Search error: ${escapeHtml(err.message)}</div>`;
        }
    }

    function renderSearchResults() {
        searchResultsEl.innerHTML = '';
        if (!lastSearchResults.length) {
            searchResultsEl.innerHTML = '<div class="empty-state">No matching music results found.</div>';
            return;
        }

        if (currentSearchFilter === 'songs' || currentSearchFilter === 'nas') {
            lastSearchResults.forEach((track, idx) => {
                searchResultsEl.appendChild(createTrackRow(track, idx, lastSearchResults, currentSearchFilter === 'songs'));
            });
        } else {
            const grid = document.createElement('div');
            grid.className = 'grid-cards';
            lastSearchResults.forEach((item, idx) => {
                grid.appendChild(createMediaCard(item, idx, lastSearchResults, currentSearchFilter));
            });
            searchResultsEl.appendChild(grid);
        }
    }

    document.getElementById('searchForm')?.addEventListener('submit', (e) => {
        e.preventDefault();
        runSearch();
    });

    searchInput?.addEventListener('input', () => {
        if (searchClearBtn) searchClearBtn.style.display = searchInput.value ? 'inline-block' : 'none';
    });

    searchClearBtn?.addEventListener('click', () => {
        searchInput.value = '';
        searchClearBtn.style.display = 'none';
        searchResultsEl.innerHTML = '<div class="empty-state">Search clean music tracks or browse your saved local library.</div>';
    });

    document.querySelectorAll('#searchFilters .chip').forEach((chip) => {
        chip.addEventListener('click', () => {
            document.querySelectorAll('#searchFilters .chip').forEach((c) => c.classList.remove('active'));
            chip.classList.add('active');
            currentSearchFilter = chip.dataset.filter;
            if (searchInput?.value.trim()) runSearch();
        });
    });

    // --- Album & Artist Detail ---
    async function openAlbumDetail(browseId) {
        switchView('detail');
        const container = document.getElementById('detailContent');
        container.innerHTML = '<div class="skeleton-block">Loading album tracks…</div>';
        try {
            const album = await api.getAlbum(browseId, settings.country);
            container.innerHTML = `
                <div class="detail-hero">
                    <img src="${escapeHtml(album.artwork_url || FALLBACK_ART)}" alt="" />
                    <div class="detail-hero-meta">
                        <p class="eyebrow">${escapeHtml(album.type || 'ALBUM')}${album.year ? ` • ${escapeHtml(album.year)}` : ''}</p>
                        <h1>${escapeHtml(album.title)}</h1>
                        <p>${escapeHtml(album.artist)} • ${album.track_count} tracks</p>
                        <div class="header-actions">
                            <button id="albumPlayBtn" class="pill-btn accent" type="button">▶ Play Album</button>
                            <button id="albumShuffleBtn" class="pill-btn" type="button">🔀 Shuffle</button>
                        </div>
                    </div>
                </div>
                <div id="albumTrackList" class="track-list"></div>
            `;
            const listEl = document.getElementById('albumTrackList');
            (album.tracks || []).forEach((t, idx) => listEl.appendChild(createTrackRow(t, idx, album.tracks, false)));

            document.getElementById('albumPlayBtn')?.addEventListener('click', () => {
                player.shuffle = false;
                player.playTrackList(album.tracks, 0, false);
            });
            document.getElementById('albumShuffleBtn')?.addEventListener('click', () => {
                player.shuffle = true;
                renderModeButtons();
                const startIdx = Math.floor(Math.random() * album.tracks.length);
                player.playTrackList(album.tracks, startIdx, false);
            });
        } catch (err) {
            container.innerHTML = `<div class="empty-state">Failed loading album: ${escapeHtml(err.message)}</div>`;
        }
    }

    async function openArtistDetail(browseId) {
        switchView('detail');
        const container = document.getElementById('detailContent');
        container.innerHTML = '<div class="skeleton-block">Loading artist profile…</div>';
        try {
            const artist = await api.getArtist(browseId, settings.country);
            container.innerHTML = `
                <div class="detail-hero">
                    <img src="${escapeHtml(artist.artwork_url || FALLBACK_ART)}" alt="" />
                    <div class="detail-hero-meta">
                        <p class="eyebrow">ARTIST</p>
                        <h1>${escapeHtml(artist.name)}</h1>
                        <p>${escapeHtml(artist.monthly_listeners || artist.subscribers || '')}</p>
                        <button id="artistPlayBtn" class="pill-btn accent" type="button">▶ Play Top Songs</button>
                    </div>
                </div>
                <div class="shelf-head"><h2>Top Songs</h2></div>
                <div id="artistTrackList" class="track-list" style="margin-bottom:26px;"></div>
                <div class="shelf-head"><h2>Albums &amp; Singles</h2></div>
                <div id="artistAlbumsGrid" class="grid-cards"></div>
            `;
            const trackEl = document.getElementById('artistTrackList');
            (artist.tracks || []).forEach((t, idx) => trackEl.appendChild(createTrackRow(t, idx, artist.tracks, true)));

            const albumsEl = document.getElementById('artistAlbumsGrid');
            (artist.albums || []).forEach((al, idx) => albumsEl.appendChild(createMediaCard(al, idx, artist.albums, 'albums')));

            document.getElementById('artistPlayBtn')?.addEventListener('click', () => {
                if (artist.tracks?.length) player.playTrackList(artist.tracks, 0, true);
            });
        } catch (err) {
            container.innerHTML = `<div class="empty-state">Failed loading artist: ${escapeHtml(err.message)}</div>`;
        }
    }

    // --- Shared Playlists View, Detail & Modal ---
    const playlistModal = document.getElementById('playlistModal');
    const plModalTitle = document.getElementById('plModalTitle');
    const plModalSub = document.getElementById('plModalSub');
    const plModalList = document.getElementById('plModalList');
    const plQuickCreateForm = document.getElementById('plQuickCreateForm');
    const plNewNameInput = document.getElementById('plNewNameInput');
    let pendingModalTrack = null;

    function closePlaylistModal() {
        playlistModal?.classList.add('hidden');
        playlistModal?.setAttribute('aria-hidden', 'true');
        pendingModalTrack = null;
    }

    async function openPlaylistModal(track = null) {
        pendingModalTrack = track;
        if (!playlistModal) return;
        playlistModal.classList.remove('hidden');
        playlistModal.setAttribute('aria-hidden', 'false');

        if (track) {
            plModalTitle.textContent = 'Add to Playlist';
            plModalSub.style.display = 'block';
            plModalSub.textContent = `${track.title} • ${track.artist || ''}`;
            plModalList.innerHTML = '<div class="muted-meta">Loading playlists…</div>';
            try {
                const trackKey = track.track_key || track.id || (track.video_id ? `ytm:${track.video_id}` : `nas:${track.nas_track_id || track.track_id}`);
                const [plData, memData] = await Promise.all([
                    api.getPlaylists(),
                    api.getPlaylistMembership(trackKey).catch(() => ({ playlist_ids: [] })),
                ]);
                const memberSet = new Set(memData.playlist_ids || []);
                const playlists = plData.playlists || [];
                plModalList.innerHTML = '';

                if (!playlists.length) {
                    plModalList.innerHTML = '<div class="muted-meta">No playlists yet. Create one below!</div>';
                } else {
                    playlists.forEach((pl) => {
                        const isAdded = memberSet.has(pl.playlist_id);
                        const btn = document.createElement('button');
                        btn.type = 'button';
                        btn.className = `pl-pick-row${isAdded ? ' added' : ''}`;
                        btn.innerHTML = `
                            <span><strong>${escapeHtml(pl.name)}</strong> <span class="muted-meta">(${pl.track_count})</span></span>
                            <span>${isAdded ? '✓ Added' : '+ Add'}</span>
                        `;
                        btn.addEventListener('click', async () => {
                            if (btn.classList.contains('added')) {
                                await api.removeTrackFromPlaylist(pl.playlist_id, trackKey);
                                btn.classList.remove('added');
                                btn.lastElementChild.textContent = '+ Add';
                                showToast(`Removed from "${pl.name}"`);
                            } else {
                                await api.addTrackToPlaylist(pl.playlist_id, track);
                                btn.classList.add('added');
                                btn.lastElementChild.textContent = '✓ Added';
                                showToast(`✅ Added to "${pl.name}"`);
                            }
                            if (currentView === 'playlists') loadPlaylists();
                        });
                        plModalList.appendChild(btn);
                    });
                }
            } catch (err) {
                plModalList.innerHTML = `<div class="muted-meta">Error: ${escapeHtml(err.message)}</div>`;
            }
        } else {
            plModalTitle.textContent = 'Create Shared Playlist';
            plModalSub.style.display = 'none';
            plModalList.innerHTML = '';
        }
        plNewNameInput.value = '';
        setTimeout(() => plNewNameInput?.focus(), 60);
    }

    document.getElementById('newPlaylistBtn')?.addEventListener('click', () => openPlaylistModal(null));
    document.getElementById('plModalCloseBtn')?.addEventListener('click', closePlaylistModal);
    playlistModal?.addEventListener('click', (e) => {
        if (e.target === playlistModal) closePlaylistModal();
    });

    plQuickCreateForm?.addEventListener('submit', async (e) => {
        e.preventDefault();
        const name = plNewNameInput?.value.trim();
        if (!name) return;
        try {
            await api.createPlaylist(name, '', pendingModalTrack);
            showToast(
                pendingModalTrack
                    ? `✅ Created "${name}" & added "${pendingModalTrack.title}"`
                    : `✅ Created playlist "${name}"`
            );
            closePlaylistModal();
            loadHome();
            if (currentView === 'playlists') loadPlaylists();
        } catch (err) {
            showToast(`❌ ${err.message}`);
        }
    });

    async function loadPlaylists() {
        const gridEl = document.getElementById('playlistsGrid');
        if (!gridEl) return;
        gridEl.innerHTML = '<div class="skeleton-block">Loading shared playlists…</div>';
        try {
            const data = await api.getPlaylists();
            const items = data.playlists || [];
            gridEl.innerHTML = '';
            if (!items.length) {
                gridEl.innerHTML = '<div class="empty-state" style="grid-column:1/-1;">No shared playlists yet. Tap <strong>+ New Playlist</strong> or <strong>♫+</strong> on any song!</div>';
                return;
            }
            items.forEach((pl, idx) => gridEl.appendChild(createMediaCard(pl, idx, items, 'playlists')));
        } catch (err) {
            gridEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">Failed loading playlists: ${escapeHtml(err.message)}</div>`;
        }
    }

    async function openPlaylistDetail(playlistId) {
        switchView('detail');
        const container = document.getElementById('detailContent');
        container.innerHTML = '<div class="skeleton-block">Loading playlist…</div>';
        try {
            let pl = await api.getPlaylist(playlistId);
            const artHtml =
                Array.isArray(pl.artworks) && pl.artworks.length >= 4
                    ? `<div class="detail-mosaic-wrap">${buildCardArtworkMarkup(pl, 'playlists')}</div>`
                    : `<img src="${escapeHtml(pl.artwork_url || FALLBACK_ART)}" alt="" />`;

            container.innerHTML = `
                <div class="detail-hero">
                    ${artHtml}
                    <div class="detail-hero-meta">
                        <p class="eyebrow">SHARED PLAYLIST</p>
                        <h1>${escapeHtml(pl.name)}</h1>
                        <p id="plDetailCount">${pl.track_count} song${pl.track_count === 1 ? '' : 's'}</p>
                        <div class="header-actions" style="flex-wrap:wrap;">
                            <button id="plPlayBtn" class="pill-btn accent" type="button">▶ Play All</button>
                            <button id="plShuffleBtn" class="pill-btn" type="button">🔀 Shuffle</button>
                            <button id="plRenameBtn" class="chip-btn" type="button">✎ Rename</button>
                            <button id="plDeleteBtn" class="chip-btn" type="button">🗑 Delete</button>
                        </div>
                    </div>
                </div>
                <div class="pl-inline-search">
                    <form id="plInlineSearchForm" class="search-box">
                        <span class="search-icon">🔍</span>
                        <input id="plInlineSearchInput" type="search" placeholder="Search songs to add to this playlist…" autocomplete="off" />
                        <button id="plInlineClearBtn" class="clear-btn" type="button" style="display:none;">✕</button>
                    </form>
                    <div class="filter-chips" id="plInlineFilterChips">
                        <button class="chip active" data-filter="songs" type="button">Songs</button>
                        <button class="chip" data-filter="nas" type="button"><span class="local-dot"></span> Library</button>
                    </div>
                    <div id="plInlineSearchResults" class="pl-inline-results" style="display:none;"></div>
                </div>
                <div id="plTrackList" class="track-list"></div>
            `;

            const countEl = document.getElementById('plDetailCount');
            const listEl = document.getElementById('plTrackList');
            let existingKeys = new Set((pl.tracks || []).map((t) => t.track_key || t.id));

            function renderPlaylistTracks(currentPl) {
                pl = currentPl;
                existingKeys = new Set((pl.tracks || []).map((t) => t.track_key || t.id));
                if (countEl) {
                    countEl.textContent = `${pl.track_count} song${pl.track_count === 1 ? '' : 's'}`;
                }
                listEl.innerHTML = '';
                if (!pl.tracks?.length) {
                    listEl.innerHTML = '<div class="empty-state">This playlist is empty. Search above or tap ♫+ on any song to add it!</div>';
                    return;
                }
                pl.tracks.forEach((t, idx) => {
                    listEl.appendChild(
                        createTrackRow(t, idx, pl.tracks, false, {
                            onRemove: async (track) => {
                                try {
                                    await api.removeTrackFromPlaylist(playlistId, track.track_key || track.id);
                                    showToast(`Removed "${track.title}"`);
                                    const updated = await api.getPlaylist(playlistId);
                                    renderPlaylistTracks(updated);
                                    loadHome();
                                } catch (err) {
                                    showToast(`❌ ${err.message}`);
                                }
                            },
                        })
                    );
                });
            }

            renderPlaylistTracks(pl);

            // Inline Search inside Playlist
            let plSearchFilter = 'songs';
            const plSearchInput = document.getElementById('plInlineSearchInput');
            const plSearchClear = document.getElementById('plInlineClearBtn');
            const plSearchResultsEl = document.getElementById('plInlineSearchResults');

            async function runPlaylistInlineSearch() {
                const q = (plSearchInput?.value || '').trim();
                if (!q) {
                    plSearchResultsEl.style.display = 'none';
                    plSearchResultsEl.innerHTML = '';
                    return;
                }
                plSearchResultsEl.style.display = 'flex';
                plSearchResultsEl.innerHTML = '<div class="muted-meta">Searching songs…</div>';
                try {
                    const data = await api.search(q, plSearchFilter, settings.country);
                    const results = data.results || [];
                    plSearchResultsEl.innerHTML = '';
                    if (!results.length) {
                        plSearchResultsEl.innerHTML = '<div class="muted-meta">No matching songs found.</div>';
                        return;
                    }
                    results.forEach((track, idx) => {
                        const row = document.createElement('div');
                        row.className = 'track-row';
                        const art = track.artwork_small || track.artwork_url || FALLBACK_ART;
                        const localDot = track.on_nas ? '<span class="local-dot" title="Available in local library"></span>' : '';
                        const trackKey = track.track_key || track.id;
                        const isAdded = existingKeys.has(trackKey);

                        row.innerHTML = `
                            <img class="track-thumb" src="${escapeHtml(art)}" alt="" loading="lazy" />
                            <div class="track-info">
                                <div class="track-title-line">
                                    <span class="track-title">${escapeHtml(track.title)}</span>
                                    ${localDot}
                                </div>
                                <div class="track-sub">${escapeHtml(track.artist)}${track.duration_text ? ` • ${escapeHtml(track.duration_text)}` : ''}</div>
                            </div>
                            <div class="track-actions">
                                <button class="chip-btn pl-inline-toggle${isAdded ? ' added' : ''}" type="button">${isAdded ? '✓ Added' : '+ Add'}</button>
                            </div>
                        `;
                        row.querySelector('.track-thumb').onerror = (e) => (e.target.src = FALLBACK_ART);

                        row.addEventListener('click', (e) => {
                            if (e.target.closest('.pl-inline-toggle')) return;
                            player.playTrackList(results, idx, plSearchFilter === 'songs');
                        });

                        const toggleBtn = row.querySelector('.pl-inline-toggle');
                        toggleBtn.addEventListener('click', async (e) => {
                            e.stopPropagation();
                            toggleBtn.disabled = true;
                            try {
                                if (toggleBtn.classList.contains('added')) {
                                    await api.removeTrackFromPlaylist(playlistId, trackKey);
                                    toggleBtn.classList.remove('added');
                                    toggleBtn.textContent = '+ Add';
                                    showToast(`Removed "${track.title}"`);
                                } else {
                                    await api.addTrackToPlaylist(playlistId, track);
                                    toggleBtn.classList.add('added');
                                    toggleBtn.textContent = '✓ Added';
                                    showToast(`✅ Added "${track.title}"`);
                                }
                                const updated = await api.getPlaylist(playlistId);
                                renderPlaylistTracks(updated);
                                loadHome();
                            } catch (err) {
                                showToast(`❌ ${err.message}`);
                            } finally {
                                toggleBtn.disabled = false;
                            }
                        });

                        plSearchResultsEl.appendChild(row);
                    });
                } catch (err) {
                    plSearchResultsEl.innerHTML = `<div class="muted-meta">Search error: ${escapeHtml(err.message)}</div>`;
                }
            }

            document.getElementById('plInlineSearchForm')?.addEventListener('submit', (e) => {
                e.preventDefault();
                runPlaylistInlineSearch();
            });
            plSearchInput?.addEventListener('input', () => {
                if (plSearchClear) plSearchClear.style.display = plSearchInput.value ? 'inline-block' : 'none';
            });
            plSearchClear?.addEventListener('click', () => {
                plSearchInput.value = '';
                plSearchClear.style.display = 'none';
                plSearchResultsEl.style.display = 'none';
                plSearchResultsEl.innerHTML = '';
            });
            document.querySelectorAll('#plInlineFilterChips .chip').forEach((chip) => {
                chip.addEventListener('click', () => {
                    document.querySelectorAll('#plInlineFilterChips .chip').forEach((c) => c.classList.remove('active'));
                    chip.classList.add('active');
                    plSearchFilter = chip.dataset.filter;
                    if (plSearchInput?.value.trim()) runPlaylistInlineSearch();
                });
            });

            document.getElementById('plPlayBtn')?.addEventListener('click', () => {
                if (pl.tracks?.length) {
                    player.shuffle = false;
                    renderModeButtons();
                    player.playTrackList(pl.tracks, 0, false);
                }
            });
            document.getElementById('plShuffleBtn')?.addEventListener('click', () => {
                if (pl.tracks?.length) {
                    player.shuffle = true;
                    renderModeButtons();
                    player.playTrackList(pl.tracks, Math.floor(Math.random() * pl.tracks.length), false);
                }
            });
            document.getElementById('plRenameBtn')?.addEventListener('click', async () => {
                const nextName = prompt('Rename playlist:', pl.name);
                if (!nextName || !nextName.trim()) return;
                await api.updatePlaylist(playlistId, nextName.trim(), pl.description || '');
                openPlaylistDetail(playlistId);
                loadHome();
            });
            document.getElementById('plDeleteBtn')?.addEventListener('click', async () => {
                if (!confirm(`Delete shared playlist "${pl.name}"?`)) return;
                await api.deletePlaylist(playlistId);
                showToast(`Deleted "${pl.name}"`);
                switchView('playlists');
                loadHome();
            });
        } catch (err) {
            container.innerHTML = `<div class="empty-state">Failed loading playlist: ${escapeHtml(err.message)}</div>`;
        }
    }

    // --- NAS Library View ---
    async function loadNasLibrary(filterText = '') {
        const listEl = document.getElementById('libraryTrackList');
        const countEl = document.getElementById('libraryMetaCount');
        if (!listEl) return;
        listEl.innerHTML = '<div class="skeleton-block">Loading library tracks…</div>';

        try {
            const data = await api.getNasLibrary(filterText, 300, 0);
            nasTracksCache = data.tracks || [];
            updateNasStatusIndicators(data.status);
            if (countEl) countEl.textContent = `${data.total} tracks`;

            listEl.innerHTML = '';
            if (!nasTracksCache.length) {
                listEl.innerHTML = '<div class="empty-state">No audio tracks indexed in your library yet. Click Rescan or download songs first.</div>';
                return;
            }
            nasTracksCache.forEach((t, idx) => listEl.appendChild(createTrackRow(t, idx, nasTracksCache, false)));
        } catch (err) {
            listEl.innerHTML = `<div class="empty-state">Failed loading library: ${escapeHtml(err.message)}</div>`;
        }
    }

    let libFilterTimer = null;
    document.getElementById('libraryFilterInput')?.addEventListener('input', (e) => {
        clearTimeout(libFilterTimer);
        libFilterTimer = setTimeout(() => loadNasLibrary(e.target.value.trim()), 250);
    });

    document.getElementById('libPlayAllBtn')?.addEventListener('click', () => {
        if (nasTracksCache.length) {
            player.shuffle = false;
            renderModeButtons();
            player.playTrackList(nasTracksCache, 0, false);
        }
    });

    document.getElementById('libShuffleBtn')?.addEventListener('click', () => {
        if (nasTracksCache.length) {
            player.shuffle = true;
            renderModeButtons();
            player.playTrackList(nasTracksCache, Math.floor(Math.random() * nasTracksCache.length), false);
        }
    });

    async function triggerNasRescan() {
        showToast('↻ Scanning local music library…');
        try {
            const res = await api.rescanNas(false);
            showToast(`✅ Library scan complete: ${res.total_tracks} tracks (${res.updated} updated)`);
            await loadNasLibrary(document.getElementById('libraryFilterInput')?.value.trim() || '');
            loadHome();
        } catch (err) {
            showToast(`❌ Rescan failed: ${err.message}`);
        }
    }

    document.getElementById('libRescanBtn')?.addEventListener('click', triggerNasRescan);
    document.getElementById('settingsRescanBtn')?.addEventListener('click', triggerNasRescan);

    // --- Mini-Player & Full-Screen Now Playing Sheet ---
    const miniPlayer = document.getElementById('miniPlayer');
    const npSheet = document.getElementById('nowPlayingSheet');
    const eqDrawer = document.getElementById('eqDrawer');
    const queueDrawer = document.getElementById('queueDrawer');

    function openNowPlaying() {
        if (npSheet?.classList.contains('open')) return;
        applyNowPlayingState(true);
        pushUiHistory({ view: currentView, nowPlayingOpen: true, drawer: null });
    }

    function closeNowPlaying() {
        if (!npSheet?.classList.contains('open')) return;
        if (history.state?.nowPlayingOpen) {
            history.back();
        } else {
            applyNowPlayingState(false);
        }
    }

    document.getElementById('miniExpandArea')?.addEventListener('click', openNowPlaying);
    document.getElementById('npCollapseBtn')?.addEventListener('click', closeNowPlaying);

    document.getElementById('miniPrevBtn')?.addEventListener('click', () => player.prev());
    document.getElementById('miniPlayBtn')?.addEventListener('click', () => player.togglePlay());
    document.getElementById('npPlayBtn')?.addEventListener('click', () => player.togglePlay());
    document.getElementById('miniNextBtn')?.addEventListener('click', () => player.next());
    document.getElementById('npNextBtn')?.addEventListener('click', () => player.next());
    document.getElementById('npPrevBtn')?.addEventListener('click', () => player.prev());
    document.getElementById('npShuffleBtn')?.addEventListener('click', () => player.toggleShuffle());
    document.getElementById('npRepeatBtn')?.addEventListener('click', () => player.cycleRepeat());

    document.getElementById('npAddPlaylistBtn')?.addEventListener('click', () => {
        if (player.currentTrack) openPlaylistModal(player.currentTrack);
    });
    document.getElementById('npDownloadBtn')?.addEventListener('click', (e) => {
        if (player.currentTrack) downloadTrack(player.currentTrack, e.currentTarget);
    });

    // Swipe gestures on Now Playing artwork stage
    const swipeZone = document.getElementById('npSwipeZone');
    let touchStartX = 0;
    let touchStartY = 0;
    swipeZone?.addEventListener('touchstart', (e) => {
        if (e.target.closest('#wavebarCanvas')) return;
        touchStartX = e.touches[0].clientX;
        touchStartY = e.touches[0].clientY;
    }, { passive: true });
    swipeZone?.addEventListener('touchend', (e) => {
        if (e.target.closest('#wavebarCanvas') || !touchStartX) return;
        const dx = e.changedTouches[0].clientX - touchStartX;
        const dy = e.changedTouches[0].clientY - touchStartY;
        touchStartX = 0;
        touchStartY = 0;
        if (Math.abs(dx) > 65 && Math.abs(dx) > Math.abs(dy)) {
            if (dx < 0) player.next();
            else player.prev();
        } else if (dy > 90 && Math.abs(dy) > Math.abs(dx)) {
            closeNowPlaying();
        }
    }, { passive: true });

    function renderPlayerTrack() {
        const track = player.currentTrack;
        if (!track) return;
        miniPlayer?.classList.remove('hidden');

        const art = track.artwork_hd || track.artwork_url || track.artwork_small || FALLBACK_ART;
        const miniArt = document.getElementById('miniArt');
        const npArt = document.getElementById('npArt');
        const npBackdrop = document.getElementById('npBackdrop');

        if (miniArt) {
            miniArt.src = track.artwork_small || art;
            miniArt.onerror = () => (miniArt.src = FALLBACK_ART);
        }
        if (npArt) {
            npArt.src = art;
            npArt.onerror = () => (npArt.src = FALLBACK_ART);
        }
        if (npBackdrop) {
            npBackdrop.style.backgroundImage = `url("${art}")`;
        }

        document.getElementById('miniTitle').textContent = track.title || 'Unknown';
        document.getElementById('miniArtist').textContent = track.artist || '';
        document.getElementById('npTitle').textContent = track.title || 'Unknown';
        document.getElementById('npArtist').textContent = track.artist || '';
        document.getElementById('npAlbum').textContent = track.album || '';

        const isLocal = track.source === 'nas' || Boolean(track.nas_track_id);
        const codecLabel = escapeHtml(track.codec || 'MP3');
        const bitrateLabel = track.bitrate ? ` • ${escapeHtml(track.bitrate)}k` : '';
        document.getElementById('miniFormatBadge').innerHTML = isLocal
            ? `<span class="local-dot"></span> ${codecLabel}`
            : 'STREAM';
        document.getElementById('npSourcePill').innerHTML = isLocal
            ? `<span class="local-dot"></span> ${codecLabel}${bitrateLabel}`
            : 'STREAM • M4A';

        const localStatusDot = document.getElementById('npNasStatusBadge');
        if (localStatusDot) localStatusDot.style.display = track.on_nas ? 'inline-block' : 'none';

        // Highlight active row across lists
        document.querySelectorAll('.track-row').forEach((r) => r.classList.remove('playing'));
        renderQueueDrawer();
    }

    function renderPlaybackButtons() {
        const icon = player.audio.paused ? '▶' : '⏸';
        const miniBtn = document.getElementById('miniPlayBtn');
        const npBtn = document.getElementById('npPlayBtn');
        if (miniBtn) miniBtn.textContent = icon;
        if (npBtn) npBtn.textContent = icon;
    }

    function renderPlayerTime() {
        const cur = player.audio.currentTime || 0;
        const dur = Number.isFinite(player.audio.duration) ? player.audio.duration : player.currentTrack?.duration_sec || 0;
        document.getElementById('npCurrentTime').textContent = formatTime(cur);
        document.getElementById('npDuration').textContent = formatTime(dur);
        const pct = dur > 0 ? Math.min(100, (cur / dur) * 100) : 0;
        const fill = document.getElementById('miniProgressFill');
        if (fill) fill.style.width = `${pct}%`;
    }

    function renderModeButtons() {
        const shufBtn = document.getElementById('npShuffleBtn');
        const repBtn = document.getElementById('npRepeatBtn');
        shufBtn?.classList.toggle('active', player.shuffle);
        repBtn?.classList.toggle('active', player.repeatMode !== 'off');
        if (repBtn) repBtn.textContent = player.repeatMode === 'one' ? '🔂' : '🔁';
    }

    // --- Equalizer & Queue Drawers ---
    function renderEqBands() {
        const container = document.getElementById('eqBandsContainer');
        if (!container) return;
        const eq = player.equalizer;
        document.getElementById('eqDrawerToggle').checked = eq.state.enabled;
        const presetSel = document.getElementById('eqPresetSelect');
        if (presetSel && presetSel.querySelector(`option[value="${eq.state.preset}"]`)) {
            presetSel.value = eq.state.preset;
        }

        container.innerHTML = '';

        const buildCol = (label, value, onChange) => {
            const col = document.createElement('div');
            col.className = 'eq-band-col';
            const dbLabel = document.createElement('span');
            dbLabel.className = 'eq-db';
            dbLabel.textContent = `${value > 0 ? '+' : ''}${Number(value).toFixed(1)}`;
            const slider = document.createElement('input');
            slider.type = 'range';
            slider.className = 'eq-slider';
            slider.min = '-12';
            slider.max = '12';
            slider.step = '0.5';
            slider.value = String(value);
            slider.addEventListener('input', () => {
                const v = Number(slider.value);
                dbLabel.textContent = `${v > 0 ? '+' : ''}${v.toFixed(1)}`;
                onChange(v);
            });
            const freqLabel = document.createElement('span');
            freqLabel.className = 'eq-freq';
            freqLabel.textContent = label;
            col.append(dbLabel, slider, freqLabel);
            return col;
        };

        container.appendChild(buildCol('PRE', eq.state.preamp, (v) => eq.setPreamp(v)));
        EQ_BANDS.forEach((b, idx) => {
            container.appendChild(buildCol(b.label, eq.state.gains[idx] || 0, (v) => eq.setBandGain(idx, v)));
        });
    }

    function renderQueueDrawer() {
        const listEl = document.getElementById('queueList');
        const countEl = document.getElementById('queueCountLabel');
        if (!listEl) return;
        if (countEl) countEl.textContent = `${player.queue.length} tracks`;
        listEl.innerHTML = '';

        player.queue.forEach((track, idx) => {
            const row = document.createElement('div');
            row.className = `track-row${idx === player.currentIndex ? ' playing' : ''}`;
            row.innerHTML = `
                <img class="track-thumb" src="${escapeHtml(track.artwork_small || track.artwork_url || FALLBACK_ART)}" alt="" />
                <div class="track-info">
                    <div class="track-title">${escapeHtml(track.title)}</div>
                    <div class="track-sub">${escapeHtml(track.artist)}</div>
                </div>
                <div class="track-actions">
                    ${idx !== player.currentIndex ? '<button class="icon-btn small rm-q-btn" type="button">✕</button>' : '<span class="codec-pill glow">NOW</span>'}
                </div>
            `;
            row.addEventListener('click', (e) => {
                if (e.target.closest('.rm-q-btn')) {
                    e.stopPropagation();
                    player.removeFromQueue(idx);
                    return;
                }
                player.jumpToIndex(idx);
            });
            listEl.appendChild(row);
        });
    }

    document.getElementById('npEqToggleBtn')?.addEventListener('click', () => {
        const opening = eqDrawer?.classList.contains('hidden');
        if (opening) {
            applyDrawerState('eq');
            if (!history.state?.drawer) {
                pushUiHistory({ view: currentView, nowPlayingOpen: true, drawer: 'eq' });
            } else {
                history.replaceState({ view: currentView, nowPlayingOpen: true, drawer: 'eq' }, '');
            }
        } else if (history.state?.drawer === 'eq') {
            history.back();
        } else {
            applyDrawerState(null);
        }
    });
    document.getElementById('eqCloseBtn')?.addEventListener('click', () => {
        if (history.state?.drawer) history.back();
        else applyDrawerState(null);
    });
    document.getElementById('npQueueToggleBtn')?.addEventListener('click', () => {
        const opening = queueDrawer?.classList.contains('hidden');
        if (opening) {
            applyDrawerState('queue');
            if (!history.state?.drawer) {
                pushUiHistory({ view: currentView, nowPlayingOpen: true, drawer: 'queue' });
            } else {
                history.replaceState({ view: currentView, nowPlayingOpen: true, drawer: 'queue' }, '');
            }
        } else if (history.state?.drawer === 'queue') {
            history.back();
        } else {
            applyDrawerState(null);
        }
    });
    document.getElementById('queueCloseBtn')?.addEventListener('click', () => {
        if (history.state?.drawer) history.back();
        else applyDrawerState(null);
    });

    document.getElementById('eqDrawerToggle')?.addEventListener('change', (e) => {
        settings.eqEnabled = e.target.checked;
        saveSettings(settings);
        player.equalizer.setEnabled(settings.eqEnabled);
        document.getElementById('settingEqEnabled').checked = settings.eqEnabled;
    });

    document.getElementById('eqPresetSelect')?.addEventListener('change', (e) => {
        player.equalizer.applyPreset(e.target.value);
        renderEqBands();
    });

    // --- Settings View ---
    const regionSelect = document.getElementById('settingRegionSelect');
    const eqSettingChk = document.getElementById('settingEqEnabled');
    const autoRadioChk = document.getElementById('settingAutoRadio');
    const rateSelect = document.getElementById('settingPlaybackRate');

    if (regionSelect) regionSelect.value = settings.country;
    if (eqSettingChk) eqSettingChk.checked = settings.eqEnabled;
    if (autoRadioChk) autoRadioChk.checked = settings.autoRadio;
    if (rateSelect) rateSelect.value = String(settings.playbackRate);

    regionSelect?.addEventListener('change', () => {
        settings.country = regionSelect.value;
        player.country = settings.country;
        saveSettings(settings);
        showToast(`🌍 YouTube Music region set to ${settings.country}`);
        loadHome();
    });

    eqSettingChk?.addEventListener('change', () => {
        settings.eqEnabled = eqSettingChk.checked;
        saveSettings(settings);
        player.equalizer.setEnabled(settings.eqEnabled);
    });

    autoRadioChk?.addEventListener('change', () => {
        settings.autoRadio = autoRadioChk.checked;
        player.autoRadio = settings.autoRadio;
        saveSettings(settings);
    });

    rateSelect?.addEventListener('change', () => {
        settings.playbackRate = Number(rateSelect.value);
        saveSettings(settings);
        player.setPlaybackRate(settings.playbackRate);
    });

    // --- Legacy URL / Clip Downloader Form ---
    const legacyForm = document.getElementById('downloadForm');
    legacyForm?.addEventListener('submit', async (e) => {
        e.preventDefault();
        const rawInput = document.getElementById('url')?.value.trim() || '';
        const urlMatch = rawInput.match(/https?:\/\/\S+/i);
        const url = urlMatch ? urlMatch[0] : rawInput;
        const start = document.getElementById('start_time')?.value;
        const end = document.getElementById('end_time')?.value;
        const statusDiv = document.getElementById('status');
        const progressWrapper = document.getElementById('progressWrapper');
        const progressBar = document.getElementById('progressBar');
        const progressStage = document.getElementById('progressStage');
        const submitBtn = legacyForm.querySelector('button[type="submit"]');

        if (!/^https?:\/\/\S+/i.test(url)) {
            statusDiv.textContent = '❌ Please enter a valid http(s) media URL.';
            statusDiv.style.color = '#f87171';
            return;
        }
        const payload = { url };
        if (start) payload.start_time = parseInt(start, 10);
        if (end) payload.end_time = parseInt(end, 10);

        if (submitBtn) {
            submitBtn.disabled = true;
            submitBtn.textContent = '⏳ Downloading…';
        }
        statusDiv.textContent = '⏳ Processing audio…';
        statusDiv.style.color = '#f5f3ff';
        progressWrapper.style.display = 'block';
        progressBar.style.width = '15%';
        progressStage.textContent = 'Downloading & matching high-res metadata…';

        let pct = 15;
        const timer = setInterval(() => {
            if (pct < 88) {
                pct += 4;
                progressBar.style.width = `${pct}%`;
            }
        }, 650);

        try {
            const resp = await fetch('/api/download', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'audio/mpeg' },
                body: JSON.stringify(payload),
            });
            clearInterval(timer);

            if (!resp.ok) {
                let errMessage = 'Download failed';
                try {
                    const errData = await resp.json();
                    errMessage = errData.detail || errMessage;
                } catch (_) {}
                throw new Error(errMessage);
            }

            progressBar.style.width = '100%';
            progressStage.textContent = 'Done!';
            const blob = await resp.blob();
            const objUrl = URL.createObjectURL(blob);
            const disp = resp.headers.get('content-disposition') || '';
            const m = disp.match(/filename\*?=(?:UTF-8'')?["']?([^"';]+)["']?/i);
            const filename = m && m[1] ? decodeURIComponent(m[1]) : 'audio.mp3';

            const a = document.createElement('a');
            a.href = objUrl;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            URL.revokeObjectURL(objUrl);

            const nasArchiving = resp.headers.get('x-nas-archiving') === 'true';
            statusDiv.textContent = nasArchiving
                ? '✅ Downloaded & saved to library!'
                : '✅ Downloaded MP3 to your device!';
            statusDiv.style.color = '#34d399';
            setTimeout(() => (progressWrapper.style.display = 'none'), 2500);
        } catch (err) {
            clearInterval(timer);
            progressWrapper.style.display = 'none';
            statusDiv.textContent = `❌ ${err.message}`;
            statusDiv.style.color = '#f87171';
        } finally {
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.textContent = 'Download MP3';
            }
        }
    });

    // Global Keyboard Shortcuts (Space play/pause, Left/Right seek)
    document.addEventListener('keydown', (e) => {
        if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)) return;
        if (e.code === 'Space' && player.currentTrack) {
            e.preventDefault();
            player.togglePlay();
        } else if (e.code === 'ArrowRight' && player.currentTrack) {
            player.seekRelative(5);
        } else if (e.code === 'ArrowLeft' && player.currentTrack) {
            player.seekRelative(-5);
        }
    });

    // Boot diagnostics + Home recommendations
    api.getHealth().then((h) => {
        const statusEl = document.getElementById('diagLibStatus');
        if (statusEl) {
            statusEl.innerHTML = h.nas_music_accessible
                ? '<span class="local-dot"></span> Connected'
                : 'Offline';
        }
    }).catch(() => {});

    renderEqBands();
    loadHome();
})();
