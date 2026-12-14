// Run with node --test test/spotify-browser.test.js. No network or real player.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const source = fs.readFileSync(require.resolve('../static/js/spotify-browser.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const track = 'spotify:track:first';

async function setup(t, play, report) {
    const events = [];
    const frames = [];
    let checks = 0;
    const calls = [];
    const seeks = [];
    const errors = [];
    const clock = {now: 0};
    let pauses = 0;
    let disconnected = false;
    let state;
    let options;
    const window = {};
    const mockSDK = {
        Spotify: {Player: class {
            constructor(opts) { options = opts; this.events = {}; events.push(this.events); }
            addListener(event, cb) { this.events[event] = cb; }
            async connect() { return true; }
            disconnect() { disconnected = true; }
            async getCurrentState() { return state; }
            async seek(ms) { seeks.push(ms); }
            async pause() { pauses++; }
            async activateElement() {}
            async setVolume() {}
        }}
    };
    const document = {
        createElement(tag) {
            assert.equal(tag, 'iframe');
            return {remove() { this.removed = true; }};
        },
        body: {appendChild(frame) {
            frames.push(frame);
            const host = frame.contentWindow = {document: {
                createElement() { return {}; },
                head: {appendChild(script) {
                    assert.equal(script.src, 'https://sdk.scdn.co/spotify-player.js');
                    host.Spotify = mockSDK.Spotify;
                    host.onSpotifyWebPlaybackSDKReady();
                }}
            }};
        }}
    };
    vm.runInNewContext(source, {
        window, document, setTimeout, clearTimeout, AbortController,
        performance: {now: () => clock.now},
        fetch: async (url, opts) => {
            if (url === 'https://api.spotify.com/v1/me/player/devices') {
                checks++;
                return {ok: true, status: 200, json: async () => ({devices: [{id: 'private-device', name: 'office'}]})};
            }
            calls.push({url, ...JSON.parse(opts.body)});
            return play ? play() : {ok: true};
        }
    });
    async function join() {
        const player = new window.SpotifyBrowser({
            volume: 32, report, status() {}, blocked() {}, requestToken() {},
            fail(message, reconnect) { errors.push({message, reconnect}); player.close(); }
        });
        t.after(() => player.close());
        player.setToken('fixture', 3600);
        await tick();
        return player;
    }
    const player = await join();
    return {player, join, frames, calls, get events() { return events.at(-1); }, seeks, errors, clock, options,
        checks: () => checks,
        ready: (id = 'only this tab') => events.at(-1).ready({device_id: id}),
        pauses: () => pauses, disconnected: () => disconnected,
        position: ms => { state = {position: ms, paused: false, track_window: {current_track: {uri: track}}}; }};
}

test('two listeners with different local clocks converge on the same millisecond', async t => {
    const a = await setup(t);
    const b = await setup(t);
    for (const [p, skew, delay] of [[a, 0, 10], [b, 10000, 80]]) {
        p.clock.now = skew + delay * 2;
        p.player.clockSample(skew, 100000 + delay);
        p.clock.now = skew + 1000 + delay;
        p.player.sync(track, 1, 42, 100, {server_ms: 101000, pos_ms: 42123});
        assert.equal(p.calls.length, 0);
        p.clock.now = skew + 1500;
        p.ready();
        await tick();
        assert.equal(p.calls[0].url, 'https://api.spotify.com/v1/me/player/play?device_id=only%20this%20tab');
        assert.equal(p.calls[0].position_ms, 42623);
    }
});

test('six listeners follow one Nest while one disconnects and rejoins independently', async t => {
    const listeners = await Promise.all(Array.from({length: 6}, () => setup(t)));
    const sample = {server_ms: 100000, pos_ms: 10000};
    listeners.forEach((p, i) => {
        const origin = 5000 * i;
        const latency = 10 + 15 * i;
        p.clock.now = origin + 2 * latency;
        p.player.clockSample(origin, sample.server_ms + latency);
        p.player.sync(track, 1, 10, 120, sample);
        p.clock.now = origin + 500;
        p.ready('tab-' + i);
    });
    await tick();
    const [first, ...others] = listeners;
    first.player.close();
    const rejoined = await first.join();
    const later = {server_ms: 103000, pos_ms: 13000};
    rejoined.sync(track, 1, 13, 120, later);
    first.clock.now = 3100;
    rejoined.clockSample(3000, 103050);
    first.ready('rejoined');
    others.forEach((p, i) => {
        p.clock.now = 5000 * (i + 1) + 3100;
        p.player.sync(track, 1, 13, 120, later);
    });
    await tick();
    listeners.forEach((p, i) => {
        assert.equal(new URL(p.calls[0].url).searchParams.get('device_id'), 'tab-' + i);
        assert.equal(p.calls[0].position_ms, 10500);
        assert.deepEqual(p.errors, []);
        assert.equal(p.pauses(), 0);
        assert.equal(p.disconnected(), i === 0);
        assert.equal(p.calls.length, i === 0 ? 2 : 1);
        assert.equal((i === 0 ? rejoined : p.player).positionMs(), 13100);
    });
    assert.match(first.calls[1].url, /device_id=rejoined$/);
    assert.equal(first.calls[1].position_ms, 13100);
});

test('latest track wins while connecting, on skip, pause, resume and repeat', async t => {
    const p = await setup(t);
    p.player.sync(track, 1, 1, 120);
    p.player.sync('spotify:track:second', 2, 3, 120);
    p.ready();
    await tick();
    assert.deepEqual(p.calls[0].uris, ['spotify:track:second']);
    p.player.sync(null);
    await tick();
    assert.equal(p.pauses(), 1);
    p.player.sync(track, 3, 9, 120);
    await tick();
    p.player.sync(track, 3, 10, 120);
    p.player.setToken('renewed', 3600);
    p.options.getOAuthToken(token => assert.equal(token, 'renewed'));
    assert.equal(p.calls.length, 2);
    p.player.sync(track, 4, 0, 120);
    await tick();
    assert.equal(p.calls.length, 3);
    assert.equal(p.calls[2].position_ms, 0);
});

test('corrects sustained drift without restarting, tolerates jitter', async t => {
    const p = await setup(t);
    p.ready();
    p.player.sync(track, 1, 0, 120);
    await tick();
    p.position(4750);
    p.clock.now = 5000;
    p.player.sync(track, 1, 5, 120, {pos_ms: 5010, server_ms: 50000});
    await tick();
    assert.deepEqual(p.seeks, []);
    p.position(8500);
    p.clock.now = 10000;
    p.player.sync(track, 1, 10, 120, {pos_ms: 10055, server_ms: 55000});
    await tick();
    assert.deepEqual(p.seeks, [10055]);
    assert.equal(p.calls.length, 1);
});

test('a pause during an in-flight play takes effect when the request finishes', async t => {
    let complete;
    const p = await setup(t, () => new Promise(resolve => { complete = resolve; }));
    p.player.sync(track, 1, 0, 120);
    p.ready();
    p.player.sync(null);
    complete({ok: true});
    await tick();
    assert.equal(p.pauses(), 1);
});

test('autoplay recovery uses the latest position and a closed tab ignores late events', async t => {
    const p = await setup(t);
    p.player.sync(track, 1, 1, 120);
    p.ready();
    await tick();
    p.events.autoplay_failed();
    p.player.sync(track, 1, 12, 120);
    await p.player.activate();
    await tick();
    assert.equal(p.calls[1].position_ms, 12000);
    p.player.close();
    p.events.ready({device_id: 'late'});
    p.events.authentication_error();
    assert.equal(p.calls.length, 2);
    assert.deepEqual(p.errors, []);
});

test('listen, disconnect and listen again recovers when Spotify briefly returns 404', async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    let attempts = 0;
    const p = await setup(t, () => ++attempts === 2 ? {ok: false, status: 404} : {ok: true});
    p.player.sync(track, 1, 5, 120);
    p.ready('first');
    await tick();
    const previous = p.events;
    p.player.close();
    const next = await p.join();
    next.sync(track, 1, 12, 120);
    p.ready('second');
    await tick();
    previous.ready({device_id: 'first'});
    previous.not_ready();
    assert.deepEqual(p.errors, []);
    p.clock.now = 500;
    t.mock.timers.tick(500);
    await tick();
    assert.deepEqual(p.calls.map(c => new URL(c.url).searchParams.get('device_id')), ['first', 'second', 'second']);
    assert.equal(p.calls[2].position_ms, 12500);
    assert.equal(p.checks(), 0);
    assert.equal(p.frames[0].removed, true);
    assert.notEqual(p.frames[0].contentWindow, p.frames[1].contentWindow);
    assert.equal(p.frames[1].allow, 'autoplay; encrypted-media');
    assert.deepEqual(p.errors, []);
});

test('opt-in diagnostics report only categories and compare IDs locally across joins', async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    const reports = [];
    const p = await setup(t, () => ({
        ok: false, status: 404,
        json: async () => ({error: {message: 'Device not found: private-device, sensitive'}})
    }), (...args) => reports.push(args));
    p.player.sync(track, 1, 0, 120);
    p.ready('private-device');
    await tick();
    t.mock.timers.tick(400);
    await tick();
    assert.equal(p.checks(), 1);
    p.player.close();
    const next = await p.join();
    p.ready('private-device');
    next.close();
    await p.join();
    p.ready('different-device');
    assert.deepEqual(reports.filter(([name]) => name.startsWith('ready_')).map(r => r[0]),
        ['ready_first', 'ready_same', 'ready_changed']);
    assert.deepEqual(reports.filter(([name]) => name === 'play_result'),
        [['play_result', 1, 0, 404], ['play_result', 2, 0, 404]]);
    assert.ok(reports.some(([name]) => name === 'device_inactive'));
    assert.ok(reports.some(([name]) => name === 'device_not_found'));
    assert.doesNotMatch(JSON.stringify(reports), /fixture|office|private-device|different-device|sensitive|spotify:track/);
});

test('repeated 404s replace the player once, ignore stale events and follow a skip', async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    let registered = false;
    const p = await setup(t, () => registered ? {ok: true} : {ok: false, status: 404});
    const stale = p.events;
    p.player.sync(track, 1, 6, 120);
    p.ready('old');
    await tick();
    for (let i = 0; i < 3; i++) {
        t.mock.timers.tick(1500);
        await tick();
    }
    assert.notEqual(p.events, stale);
    assert.equal(p.calls.length, 3);
    stale.ready({device_id: 'dead'});
    stale.authentication_error();
    p.player.sync('spotify:track:next', 2, 3, 120);
    registered = true;
    p.ready('new');
    await tick();
    assert.deepEqual(p.errors, []);
    assert.equal(p.calls.length, 4);
    assert.match(p.calls[3].url, /device_id=new$/);
    assert.deepEqual(p.calls[3].uris, ['spotify:track:next']);
});

test('disconnect cancels a pending registration retry', async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    const p = await setup(t, () => ({ok: false, status: 404}));
    p.player.sync(track, 1, 6, 120);
    p.ready();
    await tick();
    p.player.close();
    t.mock.timers.tick(30000);
    await tick();
    assert.equal(p.calls.length, 1);
    assert.deepEqual(p.errors, []);
});

test('a pause while reconnecting waits for a resume and uses the new position', async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    let available = false;
    const p = await setup(t, () => available ? {ok: true} : {ok: false, status: 404});
    p.player.sync(track, 1, 6, 120);
    p.ready();
    await tick();
    p.player.sync(null);
    available = true;
    t.mock.timers.tick(1500);
    await tick();
    assert.equal(p.calls.length, 1);
    p.player.sync(track, 1, 14, 120);
    await tick();
    assert.equal(p.calls.length, 2);
    assert.equal(p.calls[1].position_ms, 14000);
    assert.deepEqual(p.errors, []);
});

test('an offline event during a 404 retry replaces the lost device without another play on it', async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    let available = false;
    const p = await setup(t, () => available ? {ok: true} : {ok: false, status: 404});
    p.player.sync(track, 1, 6, 120);
    p.ready('offline');
    await tick();
    p.events.not_ready({device_id: 'offline'});
    available = true;
    t.mock.timers.tick(1500);
    await tick();
    p.ready('online');
    await tick();
    assert.deepEqual(p.errors, []);
    assert.equal(p.calls.length, 2);
    assert.match(p.calls[1].url, /device_id=online$/);
});

test('permanent device failures have a finite retry budget', async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    const p = await setup(t, () => ({ok: false, status: 404}));
    p.player.sync(track, 1, 6, 120);
    p.ready();
    let current = p.events;
    let replacements = 0;
    for (let i = 0; i < 12; i++) {
        await tick();
        t.mock.timers.tick(2000);
        await tick();
        if (p.events !== current) {
            replacements++;
            current = p.events;
            p.ready();
        }
    }
    assert.equal(replacements, 1);
    assert.equal(p.errors.length, 1);
    assert.equal(p.calls.length, 6);
    assert.ok(p.calls.every(c => c.url.endsWith('device_id=only%20this%20tab')));
});

for (const status of [401, 403, 429]) {
    test('HTTP ' + status + ' closes the browser session without trying an untargeted device', async t => {
        const p = await setup(t, () => ({ok: false, status}));
        p.player.sync(track, 1, 0, 120);
        p.ready();
        await tick();
        assert.equal(p.errors.length, 1);
        assert.equal(p.errors[0].reconnect, status === 401);
        assert.equal(p.disconnected(), true);
        assert.equal(p.calls.length, 1);
    });
}
