/**
 * static/common/game-lobby.js
 * Centralized client-side helper for multiplayer lobbies across GameHub.
 * DRY implementation for room discovery, code sharing, and heartbeat timers.
 */
(function (window) {
    'use strict';

    const GameLobby = {
        /**
         * Fetch active rooms for any game and render them cleanly into a container.
         * @param {string} gameId - e.g. 'geobingo', 'song', 'secret'
         * @param {string|HTMLElement} container - DOM element or selector
         * @param {Object} options - { onJoin: function(code), maxPlayers: number }
         */
        loadRooms: function (gameId, container, options) {
            options = options || {};
            const $el = typeof container === 'string' ? document.querySelector(container) : container;
            if (!$el) return;

            const url = `/${gameId}/rooms`;
            fetch(url, { headers: { 'Accept': 'application/json' } })
                .then(res => res.json())
                .then(data => {
                    const rooms = data.rooms || [];
                    if (rooms.length === 0) {
                        $el.innerHTML = '<div style="text-align:center; padding:16px; color:#94a3b8; font-size:0.85rem;">Keine aktiven Räume gefunden.<br>Erstelle oben deinen eigenen!</div>';
                        return;
                    }

                    let html = '';
                    rooms.forEach(r => {
                        const isLobby = r.status === 'lobby';
                        const statusBadge = isLobby
                            ? '<span class="status-badge badge-lobby" style="background:#22c55e; color:#000; padding:2px 8px; font-weight:800; border-radius:4px; font-size:0.75rem;">LOBBY</span>'
                            : '<span class="status-badge badge-running" style="background:#eab308; color:#000; padding:2px 8px; font-weight:800; border-radius:4px; font-size:0.75rem;">SPIELT</span>';

                        const max = options.maxPlayers || (window.GAME_CONFIG && window.GAME_CONFIG.max_players) || 4;
                        const btnText = isLobby ? 'BEITRETEN' : 'ZUSCHAUEN';

                        html += `
                            <div class="lobby-room-row" style="display:flex; justify-content:space-between; align-items:center; padding:12px; margin-bottom:8px; background:rgba(255,255,255,0.05); border:1px solid rgba(255,255,255,0.1); border-radius:6px;">
                                <div>
                                    <div style="display:flex; align-items:center; gap:8px;">
                                        <strong style="font-size:1.1rem; letter-spacing:1px;">#${r.room_code}</strong>
                                        ${statusBadge}
                                    </div>
                                    <div style="font-size:0.78rem; color:#94a3b8; margin-top:2px;">
                                        Host: <strong>${r.host_username || 'Unbekannt'}</strong> • ${r.player_count || 1}/${max} Spieler
                                    </div>
                                </div>
                                <button type="button" class="btn-lobby-join" data-code="${r.room_code}" style="padding:8px 16px; font-weight:800; cursor:pointer;">
                                    ${btnText}
                                </button>
                            </div>
                        `;
                    });

                    $el.innerHTML = html;

                    // Bind click handlers
                    $el.querySelectorAll('.btn-lobby-join').forEach(btn => {
                        btn.addEventListener('click', function () {
                            const code = this.getAttribute('data-code');
                            if (typeof options.onJoin === 'function') {
                                options.onJoin(code);
                            } else if (typeof window.joinRoom === 'function') {
                                window.joinRoom(code);
                            } else if (typeof window.joinRoomDirect === 'function') {
                                window.joinRoomDirect(code);
                            }
                        });
                    });
                })
                .catch(err => {
                    console.error('[GameLobby] Failed to fetch rooms:', err);
                    $el.innerHTML = '<div style="text-align:center; padding:12px; color:#ef4444; font-size:0.85rem;">Fehler beim Laden der Räume.</div>';
                });
        },

        /**
         * Copy room code or invite URL to clipboard.
         * @param {string} text - Room code or URL
         * @param {Function} onSuccess - Callback when copy succeeded
         * @param {Function} onFailure - Optional callback when copy failed
         */
        copyCode: function (text, onSuccess, onFailure) {
            if (!text) return;
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(() => {
                    if (typeof onSuccess === 'function') onSuccess(text);
                }).catch(() => {
                    this._fallbackCopy(text, onSuccess, onFailure);
                });
            } else {
                this._fallbackCopy(text, onSuccess, onFailure);
            }
        },

        _fallbackCopy: function (text, onSuccess, onFailure) {
            const temp = document.createElement('textarea');
            temp.value = text;
            temp.style.position = 'fixed';
            temp.style.left = '-9999px';
            document.body.appendChild(temp);
            temp.select();
            let copied = false;
            try {
                copied = document.execCommand('copy');
            } catch (e) {
                console.error('[GameLobby] Fallback copy failed:', e);
            }
            document.body.removeChild(temp);
            if (copied) {
                if (typeof onSuccess === 'function') onSuccess(text);
            } else if (typeof onFailure === 'function') {
                onFailure(text);
            }
        },

        /**
         * Create a managed lobby room-list loader and poller.
         * Preserves caller markup classes while preventing polling when hidden,
         * overlapping requests, and duplicate timers/listeners.
         * @param {Object} options
         * @returns {{ load: Function, start: Function, stop: Function }}
         */
        createRoomListController: function (options) {
            options = options || {};
            const routePrefix = String(options.routePrefix || '').replace(/\/+$/, '');
            const roomsUrl = options.roomsUrl || `${routePrefix}/rooms`;
            const containerRef = options.container || '#room-list-container';
            const screenRef = options.screen === undefined ? '#screen-entry' : options.screen;
            const maxPlayers = options.maxPlayers || 2;
            const intervalMs = options.intervalMs || 3000;

            let timer = null;
            let started = false;
            let listenersBound = false;
            let inFlight = false;
            let inFlightPromise = null;

            function resolveElement(ref) {
                if (!ref) return null;
                return typeof ref === 'string' ? document.querySelector(ref) : ref;
            }

            function escapeHtml(value) {
                return String(value == null ? '' : value)
                    .replace(/&/g, '&amp;')
                    .replace(/</g, '&lt;')
                    .replace(/>/g, '&gt;')
                    .replace(/"/g, '&quot;')
                    .replace(/'/g, '&#39;');
            }

            function getAuthToken() {
                if (typeof options.getAuthToken === 'function') {
                    return options.getAuthToken();
                }
                if (window.GameHub && window.GameHub.auth && typeof window.GameHub.auth.getToken === 'function') {
                    return window.GameHub.auth.getToken();
                }
                return window.GAMEHUB_TOKEN || (window.sessionStorage && window.sessionStorage.getItem('gamehub_token')) || '';
            }

            function isScreenActive() {
                if (!screenRef) return true;
                const screen = resolveElement(screenRef);
                return Boolean(screen && screen.classList.contains('active'));
            }

            function clearTimer() {
                if (timer !== null) {
                    clearInterval(timer);
                    timer = null;
                }
            }

            function scheduleTimer() {
                if (!started || document.hidden || timer !== null) return;
                timer = setInterval(function () {
                    if (document.hidden || !isScreenActive()) return;
                    load(true);
                }, intervalMs);
            }

            function handleVisibilityChange() {
                if (document.hidden) {
                    clearTimer();
                    return;
                }
                if (started) {
                    scheduleTimer();
                    if (isScreenActive()) {
                        load(true);
                    }
                }
            }

            function handlePageHide() {
                clearTimer();
            }

            function handlePageShow() {
                if (started && !document.hidden) {
                    scheduleTimer();
                    if (isScreenActive()) {
                        load(true);
                    }
                }
            }

            function renderRooms(container, rooms) {
                if (!rooms || rooms.length === 0) {
                    container.innerHTML = '<div class="room-list-empty">Keine offenen Räume.<br>Erstelle oben den ersten Raum!</div>';
                    return;
                }

                let html = '';
                rooms.forEach(function (r) {
                    const code = r.room_code || '';
                    const escapedCode = escapeHtml(code);
                    const host = escapeHtml(r.host_username || 'Host');
                    const playerCount = r.player_count || 1;
                    const isLobby = r.status === 'lobby';
                    const statusClass = isLobby ? 'status-lobby' : 'status-playing';
                    const statusText = isLobby ? 'LOBBY' : 'IN SPIEL';
                    const btnText = (isLobby && playerCount < maxPlayers) ? 'BEITRETEN' : 'ZUSCHAUEN';
                    html += `
                        <div class="lobby-room-row">
                            <div class="lobby-room-info">
                                <div class="lobby-room-header">
                                    <span class="lobby-room-code">${escapedCode}</span>
                                    <span class="lobby-room-badge ${statusClass}">${statusText}</span>
                                </div>
                                <div class="lobby-room-meta">Host: <strong>${host}</strong> • ${playerCount}/${maxPlayers} Spieler</div>
                            </div>
                            <button type="button" class="btn-lobby-join" data-code="${escapedCode}">${btnText} ➜</button>
                        </div>
                    `;
                });
                container.innerHTML = html;

                container.querySelectorAll('.btn-lobby-join').forEach(function (btn) {
                    btn.addEventListener('click', function () {
                        const code = this.getAttribute('data-code');
                        if (!code) return;
                        if (typeof options.onJoin === 'function') {
                            options.onJoin(code);
                        } else {
                            window.location.href = `${routePrefix}/${encodeURIComponent(code)}`;
                        }
                    });
                });
            }

            function load(silent) {
                const container = resolveElement(containerRef);
                if (!container) return Promise.resolve();
                if (inFlight) return inFlightPromise;

                if (!silent) {
                    container.innerHTML = '<div class="room-list-empty">Lade offene Räume...</div>';
                }

                const headers = {};
                const token = getAuthToken();
                if (token) {
                    headers['X-Auth-Token'] = token;
                }

                inFlight = true;
                let requestPromise;
                try {
                    requestPromise = fetch(roomsUrl, { headers: headers });
                } catch (err) {
                    inFlight = false;
                    inFlightPromise = null;
                    if (!silent) {
                        container.innerHTML = '<div class="room-list-empty" style="color:#e63946;">Fehler beim Laden der Räume.</div>';
                    }
                    return Promise.resolve();
                }

                inFlightPromise = requestPromise
                    .then(function (res) {
                        if (!res.ok) throw new Error('HTTP ' + res.status);
                        return res.json();
                    })
                    .then(function (data) {
                        const currentContainer = resolveElement(containerRef);
                        if (currentContainer) {
                            renderRooms(currentContainer, (data && data.rooms) || []);
                        }
                    })
                    .catch(function () {
                        if (!silent) {
                            const currentContainer = resolveElement(containerRef);
                            if (currentContainer) {
                                currentContainer.innerHTML = '<div class="room-list-empty" style="color:#e63946;">Fehler beim Laden der Räume.</div>';
                            }
                        }
                    })
                    .finally(function () {
                        inFlight = false;
                        inFlightPromise = null;
                    });

                return inFlightPromise;
            }

            function start() {
                started = true;
                if (!listenersBound) {
                    document.addEventListener('visibilitychange', handleVisibilityChange);
                    window.addEventListener('pagehide', handlePageHide);
                    window.addEventListener('pageshow', handlePageShow);
                    listenersBound = true;
                }
                scheduleTimer();
            }

            function stop() {
                started = false;
                clearTimer();
                if (listenersBound) {
                    document.removeEventListener('visibilitychange', handleVisibilityChange);
                    window.removeEventListener('pagehide', handlePageHide);
                    window.removeEventListener('pageshow', handlePageShow);
                    listenersBound = false;
                }
            }

            return { load: load, start: start, stop: stop };
        }
    };

    window.GameLobby = GameLobby;
})(window);
