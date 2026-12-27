/**
 * GameHub Unified Client SDK
 * static/common/sdk.js
 * 
 * Provides unified, zero-boilerplate client APIs for authentication, cloud save,
 * multiplayer room management, action dispatching, Pusher subscription, and delta patching.
 */
(function (window) {
    'use strict';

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
            let currentState = null;
            let watcher = null;

            function requestOptions() {
                // A stalled connection must not block all subsequent refreshes.
                return window.AbortSignal?.timeout ? { signal: window.AbortSignal.timeout(10000) } : {};
            }

            function unsubscribe() {
                if (!activePusherChannel) return;
                activePusherChannel.unbind_all();
                window.pusherClient.unsubscribe(activePusherChannel.name);
                activePusherChannel = null;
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
                    if (!window.Pusher || !config?.pusherKey) return null;
                    if (!window.pusherClient) {
                        window.pusherClient = new window.Pusher(config.pusherKey, {
                            cluster: config.pusherCluster || 'eu',
                            channelAuthorization: {
                                endpoint: '/pusher/auth',
                                headersProvider() {
                                    const token = GameHub.auth.getToken();
                                    return token ? { 'X-Auth-Token': token } : {};
                                }
                            }
                        });
                    }
                    unsubscribe();
                    const channel = window.pusherClient.subscribe(`${gameId}-${roomCode}`);
                    activePusherChannel = channel;
                    const events = ['state-update', 'delta-state', 'full-state'];
                    const receive = payload => {
                        if (!payload || channel !== activePusherChannel) return;
                        const version = payload._delta ? payload.changes?._room_version : payload._room_version;
                        if (version <= currentState?._room_version) return;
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
                    let timer, channel, connection;
                    let busy = false, pending = false, subscribed = false;
                    const session = { refresh, stop };
                    watcher = session;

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
                            if (!response.ok) return;
                            const state = await response.json();
                            if (watcher !== session || state.error || state._room_version <= currentState?._room_version) return;
                            currentState = state;
                            render(state);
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
                        }, live ? 30000 : 3000);
                    }
                    function connectionChanged({ current }) {
                        if (current !== 'connected' && subscribed) schedule(false);
                    }
                    function stop() {
                        clearInterval(timer);
                        connection?.unbind('state_change', connectionChanged);
                        document.removeEventListener('visibilitychange', refresh);
                        window.removeEventListener('online', refresh);
                    }

                    this.startHeartbeat(roomCode);
                    schedule(false);
                    document.addEventListener('visibilitychange', refresh);
                    window.addEventListener('online', refresh);
                    try {
                        channel = this.subscribe(roomCode, render, onExtraEvent);
                        if (channel) {
                            connection = window.pusherClient.connection;
                            connection.bind('state_change', connectionChanged);
                            channel.bind('pusher:subscription_succeeded', () => {
                                schedule(true);
                                refresh();
                            });
                            channel.bind('pusher:subscription_error', () => schedule(false));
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

                startHeartbeat: function (roomCode, intervalMs) {
                    this.stopHeartbeat();
                    const interval = intervalMs || 15000;
                    let sending = false;
                    const sendHeartbeat = async () => {
                        if (sending) return;
                        sending = true;
                        try {
                            await GameHub.auth.fetch(`${prefix}/${roomCode}/heartbeat`, {
                                method: 'POST', ...requestOptions()
                            });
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
         * Lobby helpers.
         */
        lobby: window.GameLobby || {}
    };

    window.GameHub = GameHub;

})(window);
