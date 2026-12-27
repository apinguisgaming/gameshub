'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '..');
const DELTA_SRC = fs.readFileSync(path.join(ROOT, 'static', 'common', 'game-delta.js'), 'utf8');
const SDK_SRC = fs.readFileSync(path.join(ROOT, 'static', 'common', 'sdk.js'), 'utf8');
const LOBBY_SRC = fs.readFileSync(path.join(ROOT, 'static', 'common', 'game-lobby.js'), 'utf8');

function makeSnapshot(version, extra = {}) {
    return {
        _room_version: version,
        status: 'playing',
        players: ['alice', 'bob'],
        ...extra,
    };
}

function makeDelta(baseVersion, changes, extra = {}) {
    return {
        _delta: true,
        _base_version: baseVersion,
        changes,
        ...extra,
    };
}

function createEmitter() {
    const handlers = new Map();
    const globalHandlers = new Set();
    return {
        bind(event, fn) {
            if (!handlers.has(event)) handlers.set(event, new Set());
            handlers.get(event).add(fn);
        },
        unbind(event, fn) {
            if (!event) {
                handlers.clear();
                return;
            }
            if (!fn) {
                handlers.delete(event);
                return;
            }
            const set = handlers.get(event);
            if (set) set.delete(fn);
        },
        unbind_all() {
            handlers.clear();
            globalHandlers.clear();
        },
        bind_global(fn) {
            globalHandlers.add(fn);
        },
        emit(event, data) {
            const set = handlers.get(event);
            if (set) {
                for (const fn of [...set]) fn(data);
            }
            for (const fn of [...globalHandlers]) fn(event, data);
        },
        listenerCount() {
            let count = globalHandlers.size;
            for (const set of handlers.values()) count += set.size;
            return count;
        },
    };
}

function createListenerTarget(extra = {}) {
    const listeners = new Map();
    return {
        ...extra,
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, new Set());
            listeners.get(type).add(fn);
        },
        removeEventListener(type, fn) {
            const set = listeners.get(type);
            if (set) set.delete(fn);
        },
        dispatchEvent(type, event = {}) {
            const set = listeners.get(type);
            if (!set) return;
            for (const fn of [...set]) fn(event);
        },
        listenerCount() {
            let count = 0;
            for (const set of listeners.values()) count += set.size;
            return count;
        },
    };
}

function createClock() {
    let now = 0;
    let nextId = 1;
    const timers = new Map();

    function schedule(fn, ms, repeat) {
        const id = nextId++;
        const delay = Math.max(0, Number(ms) || 0);
        timers.set(id, { id, fn, delay, repeat, nextAt: now + delay });
        return id;
    }

    function cancel(id) {
        timers.delete(id);
    }

    async function flush() {
        for (let i = 0; i < 6; i++) {
            await Promise.resolve();
        }
    }

    async function advance(ms) {
        const target = now + ms;
        let guard = 0;
        while (guard++ < 1000) {
            let due = null;
            for (const entry of timers.values()) {
                if (entry.nextAt <= target && (!due || entry.nextAt < due.nextAt || (entry.nextAt === due.nextAt && entry.id < due.id))) {
                    due = entry;
                }
            }
            if (!due) break;
            now = due.nextAt;
            if (due.repeat) {
                due.nextAt = now + (due.delay || 1);
            } else {
                timers.delete(due.id);
            }
            due.fn();
            await flush();
        }
        now = target;
        await flush();
    }

    return {
        setTimeout: (fn, ms) => schedule(fn, ms, false),
        clearTimeout: cancel,
        setInterval: (fn, ms) => schedule(fn, ms, true),
        clearInterval: cancel,
        advance,
        flush,
        timerCount: () => timers.size,
        now: () => now,
    };
}

function createEnv({ pusherEnabled = true, initialState = makeSnapshot(1), realtimeTransport = undefined, sseAvailable = undefined } = {}) {
    const clock = createClock();
    const fetchCalls = [];
    const stateQueue = [];
    let currentServerState = initialState;

    const channels = new Map();
    const subscribed = [];
    const unsubscribed = [];
    const pusherInstances = [];
    const eventSources = [];

    class FakeEventSource {
        constructor(url) {
            this.url = url;
            this.closed = false;
            this.onopen = null;
            this.onerror = null;
            this.onmessage = null;
            this.listeners = new Map();
            eventSources.push(this);
        }
        addEventListener(type, fn) {
            if (!this.listeners.has(type)) this.listeners.set(type, new Set());
            this.listeners.get(type).add(fn);
        }
        removeEventListener(type, fn) {
            const set = this.listeners.get(type);
            if (set) set.delete(fn);
        }
        emit(type, data) {
            const event = typeof data === 'string' ? { data } : { data: JSON.stringify(data) };
            const set = this.listeners.get(type);
            if (set) {
                for (const fn of [...set]) fn(event);
            }
            if (type === 'message' && typeof this.onmessage === 'function') {
                this.onmessage(event);
            }
        }
        triggerOpen() {
            if (typeof this.onopen === 'function') this.onopen({});
        }
        triggerError() {
            if (typeof this.onerror === 'function') this.onerror({});
        }
        close() {
            this.closed = true;
        }
    }

    class FakePusher {
        constructor(key, options) {
            this.key = key;
            this.options = options;
            const conn = createEmitter();
            conn.state = 'initialized';
            this.connection = conn;
            pusherInstances.push(this);
        }
        subscribe(name) {
            subscribed.push(name);
            const emitter = createEmitter();
            const channel = { name, ...emitter };
            channels.set(name, channel);
            return channel;
        }
        unsubscribe(name) {
            unsubscribed.push(name);
            channels.delete(name);
        }
        setConnectionState(next) {
            const prev = this.connection.state;
            this.connection.state = next;
            this.connection.emit('state_change', { previous: prev, current: next });
        }
    }

    const storage = new Map();
    const sessionStorage = {
        getItem: (k) => (storage.has(k) ? storage.get(k) : null),
        setItem: (k, v) => storage.set(k, String(v)),
        removeItem: (k) => storage.delete(k),
    };

    const windowObj = createListenerTarget({
        GAMEHUB_CONFIG: {
            token: 'test-token',
            user: { id: 1, name: 'alice' },
            pusherKey: pusherEnabled ? 'test-pusher-key' : '',
            pusherCluster: 'eu',
            realtimeTransport,
            sseAvailable,
        },
        sessionStorage,
        location: { href: 'http://localhost/' },
        Pusher: pusherEnabled ? FakePusher : undefined,
        EventSource: FakeEventSource,
    });

    const documentObj = createListenerTarget({
        visibilityState: 'visible',
        hidden: false,
    });

    function jsonResponse(body, status = 200) {
        return {
            ok: status >= 200 && status < 300,
            status,
            json: async () => structuredClone(body),
        };
    }

    const fetch = async (url, options = {}) => {
        const method = (options.method || 'GET').toUpperCase();
        fetchCalls.push({ url, method, options });

        if (url.endsWith('/state') && method === 'GET') {
            const next = stateQueue.length > 0 ? stateQueue.shift() : currentServerState;
            if (next instanceof Error) throw next;
            const state = await next;
            return state === null ? jsonResponse({ error: 'Room closed' }, 404) : jsonResponse(state);
        }
        if (url.endsWith('/join') && method === 'POST') {
            return jsonResponse({ ok: true, state: currentServerState });
        }
        if (url.endsWith('/heartbeat') && method === 'POST') {
            return jsonResponse({ ok: true });
        }
        if (url.endsWith('/leave') && method === 'POST') {
            return jsonResponse({ ok: true });
        }
        if (url.endsWith('/action')) return jsonResponse({ error: 'Stale move' }, 409);
        if (url.endsWith('/rooms')) return jsonResponse({ rooms: [currentServerState] });
        return jsonResponse({ ok: true });
    };

    const silentConsole = {
        log() {},
        warn() {},
        error() {},
        info() {},
        debug() {},
    };

    const context = {
        window: windowObj,
        document: documentObj,
        sessionStorage,
        fetch,
        console: silentConsole,
        setTimeout: clock.setTimeout,
        clearTimeout: clock.clearTimeout,
        setInterval: clock.setInterval,
        clearInterval: clock.clearInterval,
    };
    windowObj.fetch = fetch;
    windowObj.document = documentObj;
    windowObj.setTimeout = clock.setTimeout;
    windowObj.clearTimeout = clock.clearTimeout;
    windowObj.setInterval = clock.setInterval;
    windowObj.clearInterval = clock.clearInterval;

    vm.createContext(context);
    vm.runInContext(DELTA_SRC, context, { filename: 'static/common/game-delta.js' });
    vm.runInContext(LOBBY_SRC, context, { filename: 'static/common/game-lobby.js' });
    vm.runInContext(SDK_SRC, context, { filename: 'static/common/sdk.js' });

    const callsTo = (suffix, method) =>
        fetchCalls.filter((c) => c.url.endsWith(suffix) && (!method || c.method === method));

    return {
        GameHub: windowObj.GameHub,
        window: windowObj,
        document: documentObj,
        clock,
        fetchCalls,
        stateCalls: () => callsTo('/connect-four/ABCD/state', 'GET'),
        heartbeatCalls: () => callsTo('/connect-four/ABCD/heartbeat', 'POST'),
        leaveCalls: () => callsTo('/connect-four/ABCD/leave', 'POST'),
        queueState: (payload) => stateQueue.push(payload),
        setServerState: (payload) => { currentServerState = payload; },
        getChannel: (name = 'connect_four-ABCD') => channels.get(name),
        getPusher: () => pusherInstances[0] || null,
        getEventSource: () => eventSources.at(-1) || null,
        eventSources,
        subscribed,
        unsubscribed,
    };
}

test('shared duel lobby deduplicates loads, escapes names and pauses in background', async () => {
    const env = createEnv({ initialState: {
        host_username: '<Host>', room_code: 'ABCD', status: 'lobby', player_count: 1
    } });
    const container = { querySelectorAll: () => [] };
    const list = env.GameHub.lobby.createRoomListController({
        routePrefix: '/battleship', container, screen: null
    });
    list.start();
    list.start();
    await Promise.all([list.load(), list.load()]);
    assert.equal(env.fetchCalls.length, 1);
    assert.equal(env.fetchCalls[0].url, '/battleship/rooms');
    assert.equal(env.fetchCalls[0].options.headers['X-Auth-Token'], 'test-token');
    assert.match(container.innerHTML, /&lt;Host&gt;/);
    assert.match(container.innerHTML, /BEITRETEN/);
    env.document.hidden = true;
    env.document.dispatchEvent('visibilitychange');
    await env.clock.advance(9000);
    assert.equal(env.fetchCalls.length, 1);
    env.document.hidden = false;
    env.document.dispatchEvent('visibilitychange');
    await env.clock.flush();
    assert.equal(env.fetchCalls.length, 2);
    list.stop();
    assert.equal(env.clock.timerCount(), 0);
    assert.equal(env.document.listenerCount() + env.window.listenerCount(), 0);
});

test('optional presence authenticates, reports membership and detaches on cleanup', async () => {
    const env = createEnv();
    const reports = [];
    const mp = env.GameHub.multiplayer('song_guesser', {
        onPresence: names => reports.push([...names])
    });
    await mp.watchRoom('ABCD', () => {});
    const options = env.getPusher().options;
    assert.equal(options.authEndpoint, '/pusher/auth');
    assert.equal(options.auth.headers['X-Auth-Token'], 'test-token');
    assert.equal(options.channelAuthorization.headersProvider()['X-Auth-Token'], 'test-token');
    const channel = env.getChannel('presence-song_guesser-ABCD');
    const users = ['alice', 'bob'];
    channel.members = { each: fn => users.forEach(username => fn({ info: { username } })) };
    channel.emit('pusher:subscription_succeeded');
    users.pop();
    channel.emit('pusher:member_removed');
    assert.deepEqual(reports, [['alice', 'bob'], ['alice']]);
    mp.stopWatching();
    assert.equal(channel.listenerCount(), 0);
    assert.ok(env.unsubscribed.includes(channel.name));
});

test('a stale action triggers recovery without replaying the move', async () => {
    const env = createEnv();
    const mp = env.GameHub.multiplayer('connect_four');
    const versions = [];
    await mp.watchRoom('ABCD', state => versions.push(state._room_version));
    env.setServerState(makeSnapshot(2));
    const reply = await mp.action('ABCD', 'drop_disc', {col: 2});
    await env.clock.flush();
    assert.equal(reply.error, 'Stale move');
    assert.deepEqual(versions, [1, 2]);
    assert.equal(env.fetchCalls.filter(c => c.url.endsWith('/action')).length, 1);
});

test('hidden tabs pause polling and refresh on return', async () => {
    const env = createEnv();
    const mp = env.GameHub.multiplayer('connect_four');
    await mp.watchRoom('ABCD', () => {});
    env.document.hidden = true;
    await env.clock.advance(30000);
    assert.equal(env.stateCalls().length, 1);
    assert.equal(env.heartbeatCalls().length, 3);
    env.document.hidden = false;
    env.document.dispatchEvent('visibilitychange');
    assert.equal(env.stateCalls().length, 2);
});

test('late HTTP snapshots cannot overwrite newer events or render after leave', async () => {
    for (const leave of [true, false]) {
        const env = createEnv();
        const mp = env.GameHub.multiplayer('connect_four');
        let resolve;
        env.queueState(new Promise(done => { resolve = done; }));
        const versions = [];
        const loading = mp.watchRoom('ABCD', s => versions.push(s._room_version));
        await env.clock.advance(9000);
        assert.equal(env.stateCalls().length, 1);
        if (leave) await mp.leaveRoom('ABCD');
        else env.getChannel().emit('state-update', makeSnapshot(5));
        resolve(makeSnapshot(3));
        await loading;
        assert.deepEqual(versions, leave ? [] : [5]);
    }
});

test('watchRoom starts heartbeat, subscribes Pusher, fetches /state immediately, and renders', async () => {
    const env = createEnv({ initialState: makeSnapshot(1, { status: 'waiting', players: ['alice'] }) });
    const mp = env.GameHub.multiplayer('connect_four');
    const rendered = [];

    await mp.joinRoom('ABCD');
    env.setServerState(makeSnapshot(2, { status: 'playing', players: ['alice', 'bob'] }));

    mp.watchRoom('ABCD', (state) => rendered.push(structuredClone(state)));
    await env.clock.flush();

    assert.equal(env.heartbeatCalls().length, 1);
    assert.deepEqual(env.subscribed, ['connect_four-ABCD']);
    assert.equal(env.stateCalls().length, 1);
    assert.equal(rendered.length, 1);
    assert.deepEqual(rendered[0], makeSnapshot(2, { status: 'playing', players: ['alice', 'bob'] }));
});

test('polls every 3000ms when offline (Pusher unavailable)', async () => {
    const env = createEnv({ pusherEnabled: false, initialState: makeSnapshot(1) });
    const mp = env.GameHub.multiplayer('connect_four');
    const rendered = [];

    await mp.joinRoom('ABCD');
    mp.watchRoom('ABCD', (state) => rendered.push(structuredClone(state)));
    await env.clock.flush();

    assert.equal(env.stateCalls().length, 1);

    await env.clock.advance(2999);
    assert.equal(env.stateCalls().length, 1);

    await env.clock.advance(1);
    assert.equal(env.stateCalls().length, 2);

    env.setServerState(makeSnapshot(2));
    await env.clock.advance(3000);
    assert.equal(env.stateCalls().length, 3);
    assert.equal(rendered.at(-1)._room_version, 2);
});

test('refreshes on pusher:subscription_succeeded and switches polling from 3000ms to 30000ms', async () => {
    const env = createEnv({ initialState: makeSnapshot(1) });
    const mp = env.GameHub.multiplayer('connect_four');

    await mp.joinRoom('ABCD');
    mp.watchRoom('ABCD', () => {});
    await env.clock.flush();

    const channel = env.getChannel();
    assert.ok(channel, 'expected Pusher channel connect_four-ABCD');
    assert.equal(env.stateCalls().length, 1);

    // Still unsubscribed -> polls at 3000ms
    await env.clock.advance(3000);
    assert.equal(env.stateCalls().length, 2);

    // Subscription succeeds -> immediate refresh
    channel.emit('pusher:subscription_succeeded');
    await env.clock.flush();
    assert.equal(env.stateCalls().length, 3);

    // Now polls every 30000ms instead of 3000ms
    await env.clock.advance(29999);
    assert.equal(env.stateCalls().length, 3);

    await env.clock.advance(1);
    assert.equal(env.stateCalls().length, 4);
});

test('falls back to 3000ms polling on Pusher subscription error or disconnect', async () => {
    const env = createEnv({ initialState: makeSnapshot(1) });
    const mp = env.GameHub.multiplayer('connect_four');

    await mp.joinRoom('ABCD');
    mp.watchRoom('ABCD', () => {});
    await env.clock.flush();

    const channel = env.getChannel();
    channel.emit('pusher:subscription_succeeded');
    await env.clock.flush();
    const afterSubscribe = env.stateCalls().length;

    channel.emit('pusher:subscription_error', { status: 500 });
    await env.clock.flush();

    await env.clock.advance(3000);
    assert.ok(env.stateCalls().length > afterSubscribe, 'expected fallback poll within 3000ms after subscription error');

    // Recover via re-subscribe, then verify disconnect also falls back to 3000ms
    channel.emit('pusher:subscription_succeeded');
    await env.clock.flush();
    const afterRecover = env.stateCalls().length;

    env.getPusher().setConnectionState('disconnected');
    await env.clock.flush();

    await env.clock.advance(3000);
    assert.ok(env.stateCalls().length > afterRecover, 'expected fallback poll within 3000ms after disconnect');
});

test('ignores stale or duplicate full Pusher state-update snapshots', async () => {
    const env = createEnv({ initialState: makeSnapshot(5) });
    const mp = env.GameHub.multiplayer('connect_four');
    const rendered = [];

    await mp.joinRoom('ABCD');
    mp.watchRoom('ABCD', (state) => rendered.push(structuredClone(state)));
    await env.clock.flush();

    const channel = env.getChannel();
    channel.emit('pusher:subscription_succeeded');
    await env.clock.flush();
    rendered.length = 0;

    channel.emit('state-update', makeSnapshot(4, { status: 'waiting' }));
    channel.emit('state-update', makeSnapshot(5, { status: 'waiting' }));
    await env.clock.flush();
    assert.equal(rendered.length, 0);

    channel.emit('state-update', makeSnapshot(6, { status: 'finished' }));
    await env.clock.flush();
    assert.equal(rendered.length, 1);
    assert.equal(rendered[0]._room_version, 6);
    assert.equal(rendered[0].status, 'finished');
});

test('applies in-order Pusher delta updates without refetching /state', async () => {
    const env = createEnv({ initialState: makeSnapshot(2, { status: 'waiting', players: ['alice'] }) });
    const mp = env.GameHub.multiplayer('connect_four');
    const rendered = [];

    await mp.joinRoom('ABCD');
    mp.watchRoom('ABCD', (state) => rendered.push(structuredClone(state)));
    await env.clock.flush();

    const channel = env.getChannel();
    channel.emit('pusher:subscription_succeeded');
    await env.clock.flush();
    const fetchesBefore = env.stateCalls().length;

    channel.emit('state-update', makeDelta(2, {
        _room_version: 3,
        status: 'playing',
        players: ['alice', 'bob'],
    }));
    await env.clock.flush();

    assert.equal(env.stateCalls().length, fetchesBefore);
    assert.deepEqual(rendered.at(-1), makeSnapshot(3, { status: 'playing', players: ['alice', 'bob'] }));
});

test('recovers from delta version gaps by refetching /state', async () => {
    const env = createEnv({ initialState: makeSnapshot(2, { status: 'playing', players: ['alice', 'bob'] }) });
    const mp = env.GameHub.multiplayer('connect_four');
    const rendered = [];

    await mp.joinRoom('ABCD');
    mp.watchRoom('ABCD', (state) => rendered.push(structuredClone(state)));
    await env.clock.flush();

    const channel = env.getChannel();
    channel.emit('pusher:subscription_succeeded');
    await env.clock.flush();
    const fetchesBefore = env.stateCalls().length;
    rendered.length = 0;

    // Missing version 3 -> _base_version 4 does not match current version 2
    env.queueState(makeSnapshot(5, { status: 'finished', players: ['alice', 'bob'] }));
    channel.emit('state-update', makeDelta(4, {
        _room_version: 5,
        status: 'finished',
    }));
    await env.clock.flush();

    assert.equal(env.stateCalls().length, fetchesBefore + 1);
    assert.equal(rendered.length, 1);
    assert.deepEqual(rendered[0], makeSnapshot(5, { status: 'finished', players: ['alice', 'bob'] }));
});

test('leaveRoom stops heartbeat, polling, Pusher subscription, and cleans up listeners', async () => {
    const env = createEnv({ initialState: makeSnapshot(1) });
    const windowListenersBefore = env.window.listenerCount();
    const docListenersBefore = env.document.listenerCount();
    const mp = env.GameHub.multiplayer('connect_four');

    await mp.joinRoom('ABCD');
    mp.watchRoom('ABCD', () => {});
    await env.clock.flush();

    const channel = env.getChannel();
    channel.emit('pusher:subscription_succeeded');
    await env.clock.flush();

    await mp.leaveRoom('ABCD');
    await env.clock.flush();

    assert.equal(env.leaveCalls().length, 1);
    assert.deepEqual(env.unsubscribed, ['connect_four-ABCD']);
    assert.equal(env.window.listenerCount(), windowListenersBefore);
    assert.equal(env.document.listenerCount(), docListenersBefore);

    const stateAfterLeave = env.stateCalls().length;
    const heartbeatAfterLeave = env.heartbeatCalls().length;

    env.window.dispatchEvent('online');
    env.document.dispatchEvent('visibilitychange');
    await env.clock.advance(60000);

    assert.equal(env.stateCalls().length, stateAfterLeave);
    assert.equal(env.heartbeatCalls().length, heartbeatAfterLeave);
});


test('a removed player exits on refresh, but a stale 404 cannot close another session', async () => {
    const env = createEnv();
    let exits = 0;
    const mp = env.GameHub.multiplayer('secret_hitler', {
        playerView: true, onRoomClosed: () => { exits++; mp.stopWatching(); }
    });
    let resolve;
    env.queueState(new Promise(done => { resolve = done; }));
    const loading = mp.watchRoom('OLD1', () => {});
    await mp.watchRoom('ABCD', () => {});
    resolve(null);
    await loading;
    assert.equal(exits, 0);
    env.queueState(null);
    env.getChannel('secret_hitler-ABCD').emit('state-update', { _room_version: 2 });
    await env.clock.flush();
    assert.equal(exits, 1);
    assert.equal(env.clock.timerCount(), 0);
});

test('a configured browser key cannot suppress fallback when the publisher is missing', async () => {
    const env = createEnv();
    env.window.GAMEHUB_CONFIG.pusherAvailable = false;
    const mp = env.GameHub.multiplayer('geo_bingo', { playerView: true, fallbackInterval: 1000 });
    const versions = [];
    await mp.watchRoom('ABCD', state => versions.push(state._room_version));
    assert.equal(env.getPusher(), null);
    env.setServerState(makeSnapshot(2));
    await env.clock.advance(1000);
    assert.deepEqual(versions, [1, 2]);
    mp.stopWatching();
});

test('player views refresh on newer notifications without rendering shared data', async () => {
    const env = createEnv();
    const mp = env.GameHub.multiplayer('geo_bingo', { playerView: true });
    const rendered = [];
    await mp.watchRoom('ABCD', state => rendered.push(state));
    const channel = env.getChannel('geo_bingo-ABCD');
    env.setServerState(makeSnapshot(2, { proofs: { alice: 'private' } }));
    channel.emit('state-update', { _room_version: 2 });
    await env.clock.flush();
    assert.equal(rendered.length, 2);
    assert.equal(rendered[1].proofs.alice, 'private');
    channel.emit('state-update', { _room_version: 2 });
    await env.clock.flush();
    assert.equal(env.fetchCalls.filter(c => c.url.endsWith('/state')).length, 2);
    mp.stopWatching();
});

test('Geo Bingo rejoins judging before Maps loads and restores the current camera', async () => {
    const clock = createClock();
    const elements = new Map();
    const element = () => ({
        style: {}, classList: { add() {}, remove() {}, contains: () => false },
        appendChild(child) { child.parentElement = this; }
    });
    const document = createListenerTarget({
        getElementById(id) {
            if (!elements.has(id)) elements.set(id, element());
            return elements.get(id);
        },
        createElement: element,
        querySelectorAll: () => []
    });
    const review = {
        item_index: 0, target_player: 'alice', total_items: 3,
        proof: { pano_id: 'photo', heading: 42, pitch: 7, zoom: 2 }
    };
    const state = {
        room_code: 'ABCD', round_id: 'match', status: 'judging',
        players: ['alice', 'bob'], active_review: review, server_time: 100
    };
    const actions = [];
    let watching = false;
    const mp = {
        joinRoom: async () => state,
        watchRoom() { watching = true; },
        action(code, action, data) { actions.push({ code, action, data }); return {}; }
    };
    const context = {
        document, console, location: { pathname: '/geo-bingo' },
        GameHub: { multiplayer: () => mp },
        GAMEHUB_CONFIG: { user: { username: 'bob' } },
        sessionStorage: { getItem() {}, setItem() {} },
        $: () => ({ ready() {} }),
        fetch: async () => ({ status: 200, json: async () => ({ allowed: true }) }),
        setTimeout: clock.setTimeout, clearInterval: clock.clearInterval
    };
    context.window = context;
    const src = fs.readFileSync(path.join(ROOT, 'games/multiplayer/geo_bingo/static/game.js'), 'utf8');
    vm.runInNewContext(src, context);
    context.joinRoomDirect('ABCD');
    await clock.flush();
    assert.ok(watching);
    const camera = {};
    context.google = { maps: {
        event: { trigger() {} },
        StreetViewPanorama: class {
            setOptions(opts) { camera.walk = opts.clickToGo; }
            setPano(id) { camera.id = id; }
            setPov(pov) { camera.heading = pov.heading; }
            setZoom(zoom) { camera.zoom = zoom; }
        }
    }};
    context.initGoogleMapsServices();
    await clock.flush();
    await clock.advance(100);
    assert.deepEqual(camera, { walk: false, id: 'photo', heading: 42, zoom: 2 });
    context.castVote(true);
    assert.deepEqual(structuredClone(actions), [{
        code: 'ABCD', action: 'submit_judgement',
        data: { round_id: 'match', target_player: 'alice', item_idx: 0, approved: true }
    }]);
});

test('pagehide tears down active watchRoom timers, channels and listeners', async () => {
    const env = createEnv({ initialState: makeSnapshot(1) });
    const windowListenersBefore = env.window.listenerCount();
    const docListenersBefore = env.document.listenerCount();
    const mp = env.GameHub.multiplayer('song_guesser', {
        onPresence: () => {}
    });

    await mp.watchRoom('ABCD', () => {});
    const channel = env.getChannel('song_guesser-ABCD');
    const presence = env.getChannel('presence-song_guesser-ABCD');
    channel.emit('pusher:subscription_succeeded');
    await env.clock.flush();

    assert.ok(env.clock.timerCount() > 0);
    env.window.dispatchEvent('pagehide');
    await env.clock.flush();

    assert.equal(env.clock.timerCount(), 0);
    assert.equal(channel.listenerCount(), 0);
    assert.equal(presence.listenerCount(), 0);
    assert.ok(env.unsubscribed.includes('song_guesser-ABCD'));
    assert.ok(env.unsubscribed.includes('presence-song_guesser-ABCD'));
    assert.equal(env.window.listenerCount(), windowListenersBefore);
    assert.equal(env.document.listenerCount(), docListenersBefore);
});

test('storage.saveDebounced coalesces writes and flushSaves / pagehide flush immediately', async () => {
    const env = createEnv();
    const windowListenersBefore = env.window.listenerCount();
    const saveCalls = () => env.fetchCalls.filter(c => c.url.startsWith('/api/save/') && c.method === 'POST');

    // Coalesces multiple rapid writes into a single POST with the latest state
    const p1 = env.GameHub.storage.saveDebounced('geo_bingo', { custom_items: ['a'] }, 800);
    await env.clock.advance(400);
    const p2 = env.GameHub.storage.saveDebounced('geo_bingo', { custom_items: ['a', 'b'] }, 800);
    await env.clock.advance(799);
    assert.equal(saveCalls().length, 0);

    await env.clock.advance(1);
    const [r1, r2] = await Promise.all([p1, p2]);
    assert.deepEqual(r1, { ok: true });
    assert.deepEqual(r2, { ok: true });
    assert.equal(saveCalls().length, 1);
    assert.equal(saveCalls()[0].url, '/api/save/geo_bingo');
    assert.deepEqual(JSON.parse(saveCalls()[0].options.body), { state: { custom_items: ['a', 'b'] } });
    assert.equal(env.window.listenerCount(), windowListenersBefore);

    // Explicit flushSaves sends immediately without waiting for timer
    const p3 = env.GameHub.storage.saveDebounced('geo_bingo', { custom_items: ['c'] }, 800);
    assert.equal(saveCalls().length, 1);
    await env.GameHub.storage.flushSaves('geo_bingo');
    assert.deepEqual(await p3, { ok: true });
    assert.equal(saveCalls().length, 2);
    assert.deepEqual(JSON.parse(saveCalls()[1].options.body), { state: { custom_items: ['c'] } });
    assert.equal(env.clock.timerCount(), 0);
    assert.equal(env.window.listenerCount(), windowListenersBefore);

    // pagehide flushes pending saves and detaches its listener
    const p4 = env.GameHub.storage.saveDebounced('nexus_dex', { lang: 'de' }, 800);
    env.window.dispatchEvent('pagehide');
    assert.deepEqual(await p4, { ok: true });
    assert.equal(saveCalls().length, 3);
    assert.equal(saveCalls()[2].url, '/api/save/nexus_dex');
    assert.equal(env.window.listenerCount(), windowListenersBefore);
});

test('SSE mode connects with token URL and handles state, delta, presence, and room-closed events', async () => {
    const env = createEnv({
        pusherEnabled: true,
        realtimeTransport: 'sse',
        initialState: makeSnapshot(1, { status: 'waiting', players: ['alice'] }),
    });
    const rendered = [];
    const presenceReports = [];
    const heartbeatPresence = [];
    let closedCount = 0;

    const mp = env.GameHub.multiplayer('connect_four', {
        onPresence: users => presenceReports.push([...users]),
        onHeartbeat: (_reply, isLive) => heartbeatPresence.push(isLive),
        onRoomClosed: () => { closedCount++; },
    });

    await mp.watchRoom('ABCD', state => rendered.push(structuredClone(state)));
    const es = env.getEventSource();
    assert.ok(es, 'expected EventSource instance');
    assert.equal(env.getPusher(), null, 'should not initialize Pusher in SSE mode');
    assert.equal(es.url, '/api/events/connect_four/ABCD?token=test-token');

    // Presence marks presence live
    es.emit('presence', { users: ['alice', 'bob'] });
    assert.deepEqual(presenceReports, [['alice', 'bob']]);

    // Full state event
    es.emit('full-state', makeSnapshot(2, { status: 'playing', players: ['alice', 'bob'] }));
    assert.equal(rendered.at(-1)._room_version, 2);

    // Delta state event applied in place
    const stateBeforeDelta = env.stateCalls().length;
    es.emit('delta-state', makeDelta(2, { _room_version: 3, status: 'finished' }));
    await env.clock.flush();
    assert.equal(env.stateCalls().length, stateBeforeDelta);
    assert.equal(rendered.at(-1)._room_version, 3);
    assert.equal(rendered.at(-1).status, 'finished');

    // state-update event
    es.emit('state-update', makeSnapshot(4, { status: 'finished', winner: 'alice' }));
    assert.equal(rendered.at(-1)._room_version, 4);
    assert.equal(rendered.at(-1).winner, 'alice');

    // Heartbeat reports presenceLive = true
    await env.clock.advance(15000);
    assert.ok(heartbeatPresence.includes(true));

    // room-closed closes EventSource and invokes callback
    es.emit('room-closed', {});
    assert.equal(es.closed, true);
    assert.equal(closedCount, 1);
    mp.stopWatching();
});

test('SSE mode falls back to fast polling on error and recovers on onopen', async () => {
    const env = createEnv({
        pusherEnabled: false,
        sseAvailable: true,
        initialState: makeSnapshot(1),
    });
    const mp = env.GameHub.multiplayer('connect_four');
    await mp.watchRoom('ABCD', () => {});
    const es = env.getEventSource();
    assert.ok(es);

    const beforeOpen = env.stateCalls().length;
    es.triggerOpen();
    await env.clock.flush();
    assert.equal(env.stateCalls().length, beforeOpen + 1);

    // While live, polling interval is 30000ms
    await env.clock.advance(29999);
    assert.equal(env.stateCalls().length, beforeOpen + 1);
    await env.clock.advance(1);
    assert.equal(env.stateCalls().length, beforeOpen + 2);

    // Error triggers fallback to 3000ms polling
    const afterError = env.stateCalls().length;
    es.triggerError();
    await env.clock.advance(3000);
    assert.equal(env.stateCalls().length, afterError + 1);

    // Recovery on onopen triggers refresh and switches back to 30000ms
    const beforeRecover = env.stateCalls().length;
    es.triggerOpen();
    await env.clock.flush();
    assert.equal(env.stateCalls().length, beforeRecover + 1);
    await env.clock.advance(29999);
    assert.equal(env.stateCalls().length, beforeRecover + 1);
    await env.clock.advance(1);
    assert.equal(env.stateCalls().length, beforeRecover + 2);

    mp.stopWatching();
});

test('SSE mode closes EventSource on stopWatching and pagehide', async () => {
    const env = createEnv({ realtimeTransport: 'sse', initialState: makeSnapshot(1) });
    const windowListenersBefore = env.window.listenerCount();
    const docListenersBefore = env.document.listenerCount();
    const mp = env.GameHub.multiplayer('connect_four');

    await mp.watchRoom('ABCD', () => {});
    const first = env.getEventSource();
    assert.equal(first.closed, false);
    mp.stopWatching();
    assert.equal(first.closed, true);
    assert.equal(env.clock.timerCount(), 0);
    assert.equal(env.window.listenerCount(), windowListenersBefore);
    assert.equal(env.document.listenerCount(), docListenersBefore);

    await mp.watchRoom('ABCD', () => {});
    const second = env.getEventSource();
    assert.equal(second.closed, false);
    env.window.dispatchEvent('pagehide');
    await env.clock.flush();
    assert.equal(second.closed, true);
    assert.equal(env.clock.timerCount(), 0);
    assert.equal(env.window.listenerCount(), windowListenersBefore);
    assert.equal(env.document.listenerCount(), docListenersBefore);
});

test('GameHub.asset rewrites /static/ URLs and .png -> .webp only when assetBaseUrl is set', () => {
    const localEnv = createEnv();
    assert.equal(localEnv.GameHub.asset('/static/img/role_hitler.png'), '/static/img/role_hitler.png');
    assert.equal(localEnv.GameHub.asset('/static/nexus_dex/PokemonData.json'), '/static/nexus_dex/PokemonData.json');

    const cdnEnv = createEnv();
    cdnEnv.window.GAMEHUB_CONFIG.assetBaseUrl = 'https://apinguisgaming.github.io/gameshub-assets/';
    assert.equal(
        cdnEnv.GameHub.asset('/static/img/role_hitler.png'),
        'https://apinguisgaming.github.io/gameshub-assets/static/img/role_hitler.webp'
    );
    assert.equal(
        cdnEnv.GameHub.asset('/static/img/role_hitler.png', { webp: false }),
        'https://apinguisgaming.github.io/gameshub-assets/static/img/role_hitler.png'
    );
    assert.equal(
        cdnEnv.GameHub.asset('/static/nexus_dex/PokemonData.json'),
        'https://apinguisgaming.github.io/gameshub-assets/static/nexus_dex/PokemonData.json'
    );
    assert.equal(cdnEnv.GameHub.asset('https://example.com/other.png'), 'https://example.com/other.png');
});
