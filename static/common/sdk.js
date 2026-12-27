/**
 * GameHub Unified Client SDK
 * static/common/sdk.js
 * 
 * Provides unified, zero-boilerplate client APIs for authentication, cloud save,
 * multiplayer room management, action dispatching, Pusher subscription, and delta patching.
 */
(function (window) {
    'use strict';

    const pendingSaves = new Map();
    let savePageHideBound = false;

    function onSavePageHide() {
        GameHub.storage.flushSaves().catch(() => {});
    }

    function syncSavePageHideListener() {
        if (typeof window.addEventListener !== 'function') return;
        if (pendingSaves.size > 0 && !savePageHideBound) {
            window.addEventListener('pagehide', onSavePageHide);
            savePageHideBound = true;
        } else if (pendingSaves.size === 0 && savePageHideBound) {
            window.removeEventListener('pagehide', onSavePageHide);
            savePageHideBound = false;
        }
    }

    const GameHub = {
        version: '2.0.0',

        /**
         * Authentication and session management.
         */
        auth: {
            getToken: function () {
                if (window.getAuthToken) return window.getAuthToken();
                return (window.GAMEHUB_CONFIG && window.GAMEHUB_CONFIG.token) ||
                    sessionStorage.getItem('gamehub_auth_token') || null;
            },

            getUser: function () {
                if (window.getCurrentUser) return window.getCurrentUser();
                return (window.GAMEHUB_CONFIG && window.GAMEHUB_CONFIG.user) || null;
            },

            fetch: function (url, options) {
                options = options || {};
                options.headers = options.headers || {};
                const token = this.getToken();
                if (token && !options.headers['X-Auth-Token']) {
                    options.headers['X-Auth-Token'] = token;
                }
                if (!options.headers['Accept']) {
                    options.headers['Accept'] = 'application/json';
                }
                return fetch(url, options);
            },

            logout: function () {
                return this.fetch('/api/auth/logout', { method: 'POST' })
                    .then(res => res.json())
                    .then(data => {
                        sessionStorage.removeItem('gamehub_auth_token');
                        window.location.href = '/?login=1';
                        return data;
                    });
            }
        },

        /**
         * User-scoped Cloud Save for singleplayer games.
         */
        storage: {
            save: function (gameId, state) {
                return GameHub.auth.fetch(`/api/save/${gameId}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ state: state })
                }).then(res => res.json());
            },

            load: function (gameId) {
                return GameHub.auth.fetch(`/api/save/${gameId}`)
                    .then(res => res.json());
            },

            saveDebounced: function (gameId, state, delayMs) {
                const delay = typeof delayMs === 'number' ? delayMs : 800;
                let entry = pendingSaves.get(gameId);
                if (!entry) {
                    entry = { state: state, timer: null, resolvers: [] };
                    pendingSaves.set(gameId, entry);
                } else {
                    entry.state = state;
                    if (entry.timer !== null) {
                        clearTimeout(entry.timer);
                        entry.timer = null;
                    }
                }

                const promise = new Promise((resolve, reject) => {
                    entry.resolvers.push({ resolve, reject });
                });

                if (delay <= 0) {
                    this.flushSaves(gameId);
                    return promise;
                }

                entry.timer = setTimeout(() => {
                    this.flushSaves(gameId);
                }, delay);
                syncSavePageHideListener();
                return promise;
            },

            flushSaves: function (gameId) {
                const keys = gameId !== undefined
                    ? (pendingSaves.has(gameId) ? [gameId] : [])
                    : Array.from(pendingSaves.keys());
                if (keys.length === 0) return Promise.resolve([]);

                const promises = keys.map(id => {
                    const entry = pendingSaves.get(id);
                    if (!entry) return Promise.resolve(null);
                    if (entry.timer !== null) {
                        clearTimeout(entry.timer);
                        entry.timer = null;
                    }
                    pendingSaves.delete(id);

                    return GameHub.storage.save(id, entry.state).then(
                        result => {
                            entry.resolvers.forEach(r => r.resolve(result));
                            return result;
                        },
                        err => {
                            entry.resolvers.forEach(r => r.reject(err));
                            throw err;
                        }
                    );
                });

                syncSavePageHideListener();
                return Promise.all(promises);
            }
        },

        /**
         * Multiplayer room management and real-time state synchronization.
         */
        multiplayer: function (gameId, options) {
            options = options || {};
            const prefix = options.routePrefix || `/${gameId.replace(/_/g, '-')}`;
            let activeHeartbeatInterval = null;
            let activePusherChannel = null;
            let activeEventSource = null;
            let currentState = null;
            let watcher = null;

            function isSseMode() {
                const config = window.GAMEHUB_CONFIG;
                return config?.realtimeTransport === 'sse' || Boolean(config?.sseAvailable);
            }

            function requestOptions() {
                // A stalled connection must not block all subsequent refreshes.
                return window.AbortSignal?.timeout ? { signal: window.AbortSignal.timeout(10000) } : {};
            }

            function unsubscribe() {
                if (activeEventSource) {
                    activeEventSource.close();
                    activeEventSource = null;
                }
                if (!activePusherChannel) return;
                activePusherChannel.unbind_all();
                window.pusherClient.unsubscribe(activePusherChannel.name);
                activePusherChannel = null;
            }

            function applyIncomingPayload(payload, onStateUpdate) {
                if (!payload) return;
                const version = payload._delta ? payload.changes?._room_version : payload._room_version;
                if (version <= currentState?._room_version) return;
                if (options.playerView && watcher) {
                    watcher.refresh();
                    return;
                }
                if (payload._delta && watcher && (!currentState ||
                    payload._base_version !== currentState._room_version)) {
                    watcher.refresh();
                    return;
                }
                if (payload._delta) {
                    const apply = window.GameDelta?.apply || window.applyStateDelta;
                    currentState = apply ? apply({ ...currentState }, payload)
                        : { ...currentState, ...payload.changes };
                } else {
                    currentState = payload;
                }
                if (onStateUpdate) onStateUpdate(currentState, payload);
            }

            return {
                getPrefix: function () {
                    return prefix;
                },

                getState: function (roomCode) {
                    return GameHub.auth.fetch(`${prefix}/${roomCode}/state`)
                        .then(res => res.json())
                        .then(state => {
                            currentState = state;
                            return state;
                        });
                },

                createRoom: function (customData) {
                    const opts = { method: 'POST' };
                    if (customData) {
                        opts.headers = { 'Content-Type': 'application/json' };
                        opts.body = JSON.stringify(customData);
                    }
                    return GameHub.auth.fetch(`${prefix}/create`, opts)
                        .then(res => res.json());
                },

                joinRoom: function (roomCode, customData) {
                    const opts = { method: 'POST' };
                    if (customData) {
                        opts.headers = { 'Content-Type': 'application/json' };
                        opts.body = JSON.stringify(customData);
                    }
                    return GameHub.auth.fetch(`${prefix}/${roomCode}/join`, opts)
                        .then(res => res.json())
                        .then(res => {
                            if (res && res.state) currentState = res.state;
                            return res;
                        });
                },

                leaveRoom: function (roomCode) {
                    this.stopWatching();
                    return GameHub.auth.fetch(`${prefix}/${roomCode}/leave`, { method: 'POST' })
                        .then(res => res.json());
                },

                /**
                 * Dispatches an action to POST /<prefix>/<roomCode>/action
                 */
                action: function (roomCode, actionName, payload) {
                    const session = watcher;
                    return GameHub.auth.fetch(`${prefix}/${roomCode}/action`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ ...payload, action: actionName })
                    }).then(async response => {
                        const reply = await response.json();
                        if (session !== watcher) return { error: 'Raum gewechselt' };
                        if (response.status === 409 && session) session.refresh();
                        if (reply.state) {
                            if (session && reply.state._room_version < currentState?._room_version) {
                                reply.state = currentState;
                            } else if (session && options.renderActions) {
                                session.accept(reply.state);
                            } else {
                                currentState = reply.state;
                            }
                        }
                        return reply;
                    });
                },

                // Keep the low-level subscription API available to custom games.
                subscribe: function (roomCode, onStateUpdate, onExtraEvent) {
                    const config = window.GAMEHUB_CONFIG;
                    if (isSseMode()) {
                        if (typeof window.EventSource !== 'function') return null;
                        unsubscribe();
                        const token = GameHub.auth.getToken();
                        const url = `/api/events/${encodeURIComponent(gameId)}/${encodeURIComponent(roomCode)}` +
                            (token ? `?token=${encodeURIComponent(token)}` : '');
                        const es = new window.EventSource(url);
                        activeEventSource = es;
                        const parseEvent = event => {
                            if (!event || !event.data) return null;
                            try {
                                return JSON.parse(event.data);
                            } catch {
                                return null;
                            }
                        };
                        const events = ['state-update', 'delta-state', 'full-state'];
                        events.forEach(event => {
                            es.addEventListener(event, message => {
                                if (es !== activeEventSource) return;
                                applyIncomingPayload(parseEvent(message), onStateUpdate);
                            });
                        });
                        es.addEventListener('room-closed', () => {
                            if (es !== activeEventSource) return;
                            es.close();
                            activeEventSource = null;
                            options.onRoomClosed?.();
                        });
                        if (onExtraEvent) {
                            es.onmessage = message => {
                                if (es !== activeEventSource) return;
                                onExtraEvent('message', parseEvent(message));
                            };
                            if (Array.isArray(options.extraEvents)) {
                                options.extraEvents.forEach(eventName => {
                                    es.addEventListener(eventName, message => {
                                        if (es !== activeEventSource) return;
                                        onExtraEvent(eventName, parseEvent(message));
                                    });
                                });
                            }
                        }
                        return es;
                    }
                    if (!window.Pusher || !config?.pusherKey || config.pusherAvailable === false) return null;
                    if (!window.pusherClient) {
                        const authHeaders = () => {
                            const token = GameHub.auth.getToken();
                            return token ? { 'X-Auth-Token': token } : {};
                        };
                        window.pusherClient = new window.Pusher(config.pusherKey, {
                            cluster: config.pusherCluster || 'eu',
                            // Song Guesser loads Pusher 7.0, which uses the legacy auth options.
                            authEndpoint: '/pusher/auth',
                            auth: { headers: authHeaders() },
                            channelAuthorization: {
                                endpoint: '/pusher/auth',
                                headersProvider: authHeaders
                            }
                        });
                    }
                    unsubscribe();
                    const channel = window.pusherClient.subscribe(`${gameId}-${roomCode}`);
                    activePusherChannel = channel;
                    const events = ['state-update', 'delta-state', 'full-state'];
                    const receive = payload => {
                        if (!payload || channel !== activePusherChannel) return;
                        applyIncomingPayload(payload, onStateUpdate);
                    };
                    events.forEach(event => channel.bind(event, receive));
                    if (onExtraEvent) {
                        channel.bind_global((event, data) => {
                            if (!events.includes(event) && !event.startsWith('pusher:')) onExtraEvent(event, data);
                        });
                    }
                    return channel;
                },

                // Own all timers and listeners for one room. No move is ever retried.
                watchRoom: function (roomCode, render, onExtraEvent) {
                    this.stopWatching();
                    const api = this;
                    let timer, channel, connection, presence;
                    let busy = false, pending = false, subscribed = false, presenceLive = false;
                    const session = { refresh, stop, accept };
                    watcher = session;

                    function onPageHide() {
                        api.stopWatching();
                    }

                    function accept(state) {
                        if (watcher !== session || !state || state.error ||
                            state._room_version <= currentState?._room_version) return;
                        currentState = state;
                        render(state);
                    }

                    async function refresh() {
                        if (watcher !== session || document.hidden) return;
                        if (busy) {
                            pending = true;
                            return;
                        }
                        busy = true;
                        try {
                            const response = await GameHub.auth.fetch(`${prefix}/${roomCode}/state`, {
                                cache: 'no-store', ...requestOptions()
                            });
                            if (response.status === 404 && watcher === session) options.onRoomClosed?.();
                            if (!response.ok) return;
                            const state = await response.json();
                            accept(state);
                        } catch (error) {
                            console.warn('[GameHub] Room refresh failed', error);
                        } finally {
                            busy = false;
                            if (pending) {
                                pending = false;
                                refresh();
                            }
                        }
                    }

                    function schedule(live) {
                        subscribed = live;
                        clearInterval(timer);
                        timer = setInterval(() => {
                            if (!busy) refresh();
                        }, live ? (options.syncInterval || 30000) : (options.fallbackInterval || 3000));
                    }
                    function connectionChanged({ current }) {
                        if (current !== 'connected' && subscribed) schedule(false);
                    }
                    function stop() {
                        clearInterval(timer);
                        presenceLive = false;
                        connection?.unbind('state_change', connectionChanged);
                        if (presence) {
                            presence.unbind_all();
                            window.pusherClient.unsubscribe(presence.name);
                        }
                        document.removeEventListener('visibilitychange', refresh);
                        window.removeEventListener('online', refresh);
                        window.removeEventListener('pagehide', onPageHide);
                    }

                    this.startHeartbeat(roomCode, options.heartbeatInterval, options.onHeartbeat && (reply => {
                        if (watcher !== session) return;
                        accept(reply.state);
                        options.onHeartbeat(reply, !!presence?.subscribed || presenceLive);
                    }));
                    schedule(false);
                    document.addEventListener('visibilitychange', refresh);
                    window.addEventListener('online', refresh);
                    window.addEventListener('pagehide', onPageHide);
                    try {
                        if (isSseMode()) {
                            const es = this.subscribe(roomCode, render, onExtraEvent);
                            if (es) {
                                const markSseOpen = () => {
                                    if (watcher !== session || es !== activeEventSource) return;
                                    const wasLive = subscribed;
                                    schedule(true);
                                    if (!wasLive) refresh();
                                };
                                es.onopen = markSseOpen;
                                es.addEventListener('connected', markSseOpen);
                                es.addEventListener('presence', event => {
                                    if (watcher !== session || es !== activeEventSource) return;
                                    try {
                                        const data = JSON.parse(event.data);
                                        presenceLive = true;
                                        if (options.onPresence && Array.isArray(data?.users)) {
                                            options.onPresence(data.users);
                                        }
                                    } catch {
                                        // Ignore malformed presence payloads.
                                    }
                                });
                                es.onerror = () => {
                                    if (watcher !== session || es !== activeEventSource) return;
                                    presenceLive = false;
                                    schedule(false);
                                };
                            }
                        } else {
                            channel = this.subscribe(roomCode, render, onExtraEvent);
                            if (channel) {
                                connection = window.pusherClient.connection;
                                connection.bind('state_change', connectionChanged);
                                channel.bind('pusher:subscription_succeeded', () => {
                                    schedule(true);
                                    refresh();
                                });
                                channel.bind('pusher:subscription_error', () => schedule(false));
                                if (options.onPresence) {
                                    presence = window.pusherClient.subscribe(`presence-${gameId}-${roomCode}`);
                                    const report = () => {
                                        const users = [];
                                        presence.members.each(member => {
                                            if (member.info?.username) users.push(member.info.username);
                                        });
                                        options.onPresence(users);
                                    };
                                    for (const event of ['subscription_succeeded', 'member_added', 'member_removed']) {
                                        presence.bind('pusher:' + event, report);
                                    }
                                }
                            }
                        }
                    } catch (error) {
                        console.warn('[GameHub] Using polling', error);
                    }
                    return refresh();
                },

                stopWatching: function () {
                    watcher?.stop();
                    watcher = null;
                    this.stopHeartbeat();
                    unsubscribe();
                    currentState = null;
                },

                startHeartbeat: function (roomCode, intervalMs, onReply) {
                    this.stopHeartbeat();
                    const interval = intervalMs || 15000;
                    let sending = false;
                    const sendHeartbeat = async () => {
                        if (sending) return;
                        sending = true;
                        try {
                            const response = await GameHub.auth.fetch(`${prefix}/${roomCode}/heartbeat`, {
                                method: 'POST', ...requestOptions()
                            });
                            if (response.ok && onReply) onReply(await response.json());
                        } catch {
                            // Keep the next scheduled attempt after network loss.
                        } finally {
                            sending = false;
                        }
                    };
                    sendHeartbeat();
                    activeHeartbeatInterval = setInterval(sendHeartbeat, interval);
                },

                stopHeartbeat: function () {
                    if (activeHeartbeatInterval) {
                        clearInterval(activeHeartbeatInterval);
                        activeHeartbeatInterval = null;
                    }
                }
            };
        },

        /**
         * Resolves a /static/... asset URL against GAMEHUB_CONFIG.assetBaseUrl when configured.
         * Rewrites trailing .png -> .webp by default in CDN mode (override with { webp: false }).
         */
        asset: function (path, opts) {
            if (!path || typeof path !== 'string') return path;
            const base = (window.GAMEHUB_CONFIG?.assetBaseUrl || '').replace(/\/+$/, '');
            if (!base || !path.startsWith('/static/')) return path;
            let resolved = path;
            if ((!opts || opts.webp !== false) && /\.png(\?|$)/i.test(resolved)) {
                resolved = resolved.replace(/\.png(\?|$)/i, '.webp$1');
            }
            return `${base}${resolved}`;
        },

        /**
         * Lobby helpers.
         */
        lobby: window.GameLobby || {}
    };

    window.GameHub = GameHub;

})(window);
