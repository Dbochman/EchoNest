// One Spotify Connect endpoint per listening tab. The room supplies the timeline.
(function () {
    'use strict';

    let previousDebugDevice;
    // Spotify Connect may briefly reject a device ID just reported by the SDK.
    // Retry twice per registration, with one fresh registration in between.
    const registrationDelays = [350, 900, 1000, 500, 1300];
    const reregisterAfter = 3;

    window.SpotifyBrowser = class {
        constructor({status, fail, requestToken, blocked, volume, report}) {
            this.status = status;
            this.fail = fail;
            this.requestToken = requestToken;
            this.blocked = blocked;
            this.volume = volume;
            this.waiting = [];
            this.revision = 0;
            this.nextCheck = 0;
            this.registrationAttempts = 0;
            this.report = report;
            this.started = performance.now();
            this.trace('listen');
        }

        trace(event, status = 0, attempt = this.registrationAttempts) {
            if (!this.report || this.closed) return;
            try {
                this.report(event, attempt, Math.round(performance.now() - this.started), status);
            } catch {
                // A diagnostics socket failure must not affect audio.
            }
        }

        // The SDK creates a shared playback environment when the script loads.
        // Give each registration its own same-origin window, including after a
        // disconnect. Dropping this frame resets the SDK without reloading the Nest.
        loadSDK() {
            const frame = this.frame = document.createElement('iframe');
            frame.title = 'Spotify browser playback';
            frame.hidden = true;
            frame.allow = 'autoplay; encrypted-media';
            document.body.appendChild(frame);
            const host = frame.contentWindow;
            return new Promise((resolve, reject) => {
                const script = host.document.createElement('script');
                host.onSpotifyWebPlaybackSDKReady = () => resolve(host.Spotify);
                script.onerror = () => reject(new Error('Spotify SDK unavailable'));
                script.src = 'https://sdk.scdn.co/spotify-player.js';
                host.document.head.appendChild(script);
            });
        }

        setToken(token, seconds) {
            this.token = token;
            this.expires = Date.now() + seconds * 1000;
            this.waiting.splice(0).forEach(cb => cb(token));
            if (!this.starting) {
                this.starting = true;
                this.connect();
            } else {
                this.apply();
            }
        }

        async connect() {
            this.trace('connect');
            this.checkedDevice = false;
            this.status('Connecting this browser to Spotify…');
            this.timeout = setTimeout(() => {
                this.trace('connect_timeout');
                this.fail('Spotify took too long to connect. Try again or sync another device.');
            }, 25000);
            let player;
            try {
                const sdk = await this.loadSDK();
                if (this.closed) return;
                player = this.player = new sdk.Player({
                    name: 'EchoNest · Browser',
                    volume: this.volume / 100,
                    getOAuthToken: cb => {
                        if (this.closed || this.player !== player) return;
                        if (Date.now() < this.expires) return cb(this.token);
                        this.waiting.push(cb);
                        this.requestToken();
                    }
                });
                const on = (event, handler) => player.addListener(event, data => {
                    if (this.closed || this.player !== player) return;
                    if (event !== 'ready' && event !== 'player_state_changed') this.trace(event);
                    handler(data);
                });
                on('ready', ({device_id}) => {
                    clearTimeout(this.timeout);
                    if (!device_id) {
                        this.trace('ready_invalid');
                        return this.fail('Spotify did not provide a browser device.');
                    }
                    if (device_id !== this.device) {
                        if (this.report) {
                            this.trace(!previousDebugDevice ? 'ready_first' :
                                previousDebugDevice === device_id ? 'ready_same' : 'ready_changed');
                            previousDebugDevice = device_id;
                        }
                        this.device = device_id;
                        this.revision++;
                        this.apply();
                    }
                });
                if (this.report) {
                    let lastState;
                    on('player_state_changed', state => {
                        if (!state || !this.uri || lastState === 'state_playing') return;
                        const current = state.track_window?.current_track?.uri;
                        const kind = current !== this.uri ? 'state_other' :
                            state.paused ? 'state_paused' : 'state_playing';
                        if (kind !== lastState) this.trace(kind);
                        lastState = kind;
                    });
                }
                on('not_ready', ({device_id} = {}) => {
                    if (device_id && this.device && device_id !== this.device) return;
                    // If Spotify confirms the ID is offline, skip the remaining
                    // attempts on it. The pending retry will create a new player.
                    if (this.retryTimer && this.registrationAttempts < reregisterAfter) {
                        this.registrationAttempts = reregisterAfter;
                        return this.releasePlayer();
                    }
                    this.fail('This browser went offline. Choose Listen here to reconnect.');
                });
                on('initialization_error', () => this.fail('Spotify could not start protected playback in this browser.'));
                on('authentication_error', () => this.fail('Reconnect Spotify to listen here.', true));
                on('account_error', () => this.fail('Listening here requires Spotify Premium and app access.'));
                on('playback_error', () => this.fail('Spotify could not play this item in the browser.'));
                on('autoplay_failed', () => {
                    this.needsGesture = true;
                    this.blocked(true);
                    this.status('Enable audio to join this Nest.');
                });
                if (!await player.connect() && !this.closed && this.player === player) {
                    this.trace('connect_failed');
                    this.fail('Spotify could not connect this browser.');
                }
            } catch {
                if (!this.closed && this.player === player) {
                    this.trace('load_failed');
                    this.fail('Spotify could not load. Check your browser or sync another device.');
                }
            }
        }

        retryRegistration() {
            const delay = registrationDelays[this.registrationAttempts++];
            if (delay === undefined) {
                this.trace('exhausted');
                this.fail('Spotify could not find this tab. Reload the page and choose Listen here.');
                return;
            }
            this.status('Reconnecting this browser to Spotify…');
            this.trace('retry');
            if (this.registrationAttempts === reregisterAfter) this.releasePlayer();
            this.retryTimer = setTimeout(() => {
                this.retryTimer = null;
                if (this.closed) return;
                if (!this.player) return this.connect();
                // Recompute the position from the latest Nest update on every attempt.
                this.revision++;
                this.apply();
            }, delay);
        }

        async activate() {
            const player = this.player;
            if (!player) return;
            try {
                await player.activateElement();
                if (this.player !== player) return;
                this.needsGesture = false;
                this.blocked(false);
                this.revision++;
                this.apply();
            } catch {
                if (this.player === player) this.fail('The browser blocked playback. Allow audio and try again.');
            }
        }

        // Pause, source switches and an empty queue all clear the desired Spotify track.
        sync(uri, occurrence, seconds, duration, sample = {}) {
            const key = uri ? uri + '/' + occurrence : null;
            this.position = sample.pos_ms ?? Math.max(0, Number(seconds) || 0) * 1000;
            this.duration = sample.duration_ms || Number(duration) * 1000;
            this.serverTime = sample.server_ms;
            this.updated = performance.now();
            if (this.key !== key) {
                this.key = key;
                this.uri = uri;
                this.revision++;
                this.apply();
            } else if (uri && this.device && !this.busy && !this.needsGesture && !this.retryTimer &&
                       this.applied === this.revision && this.updated >= this.nextCheck) {
                this.checkDrift(this.revision);
            }
        }

        clockSample(sent, serverMs) {
            // Map Redis time to the midpoint of this round trip on the tab's
            // monotonic clock. Ignore samples delayed by reconnects or sleep.
            const received = performance.now();
            if (received - sent > 1500) return;
            this.offset = serverMs - (received + sent) / 2;
        }

        positionMs() {
            const anchor = this.serverTime && Number.isFinite(this.offset)
                ? this.serverTime - this.offset : this.updated;
            const position = Math.round(this.position + Math.max(0, performance.now() - anchor));
            return this.duration > 0 ? Math.min(position, this.duration - 1) : position;
        }

        // Serialize transport commands. If a skip arrives mid-request, follow it
        // with the latest room state and discard any intermediate selections.
        async apply() {
            if (this.closed || !this.device || this.needsGesture || this.busy || this.retryTimer ||
                this.applied === this.revision) return;
            const revision = this.revision;
            if (this.uri && Date.now() >= this.expires) return this.requestToken();
            this.busy = true;
            try {
                if (!this.uri) {
                    if (this.playing) await this.player.pause();
                    if (this.closed) return;
                    this.playing = false;
                    this.status('Browser ready. Waiting for the Nest.');
                } else {
                    this.status('Joining the current song…');
                    const endpoint = 'https://api.spotify.com/v1/me/player/play?device_id=' +
                        encodeURIComponent(this.device);
                    this.abort = new AbortController();
                    const timeout = setTimeout(() => this.abort.abort(), 12000);
                    const attempt = this.registrationAttempts + 1;
                    const joining = !this.playing || attempt > 1;
                    if (joining) this.trace('play', 0, attempt);
                    const response = await fetch(endpoint, {
                        method: 'PUT',
                        headers: {Authorization: 'Bearer ' + this.token, 'Content-Type': 'application/json'},
                        body: JSON.stringify({uris: [this.uri], position_ms: this.positionMs()}),
                        signal: this.abort.signal
                    }).finally(() => clearTimeout(timeout));
                    if (this.closed) return;
                    if (!response.ok || joining) {
                        this.trace('play_result', response.status, attempt);
                    }
                    if (response.ok) {
                        this.registrationAttempts = 0;
                        this.playing = true;
                        this.nextCheck = performance.now() + 4000;
                        if (!this.needsGesture) this.status('Listening in this browser');
                    } else if (revision === this.revision) {
                        if (response.status === 404) {
                            if (this.report) this.diagnose404(response, attempt);
                            return this.retryRegistration();
                        }
                        const messages = {
                            401: 'Reconnect Spotify to listen in this browser.',
                            403: 'Spotify declined playback. Check Premium and app access.',
                            429: 'Spotify is busy. Try again later.'
                        };
                        this.fail(messages[response.status] || 'Spotify could not start this track.', response.status === 401);
                    }
                }
            } catch {
                if (!this.closed && revision === this.revision) {
                    this.trace(this.abort?.signal.aborted ? 'play_timeout' : 'play_network_error');
                    this.fail('Could not update browser playback. Try again.');
                }
            } finally {
                this.busy = false;
                this.applied = revision;
                if (revision !== this.revision) this.apply();
            }
        }

        async diagnose404(response, attempt) {
            // Once per SDK registration, compare the advertised ID locally. Neither
            // the device list nor Spotify's error strings leave this browser.
            if (this.checkedDevice) return;
            this.checkedDevice = true;
            const device = this.device;
            const probe = this.probe = new AbortController();
            const timeout = setTimeout(() => probe.abort(), 3000);
            try {
                const body = await response.json().catch(() => null);
                if (probe.signal.aborted || this.closed) return;
                const message = body?.error?.message || '';
                this.trace(/no active device/i.test(message) ? 'no_active_device' :
                    /device not found/i.test(message) ? 'device_not_found' : 'other_404', 404, attempt);
                const result = await fetch('https://api.spotify.com/v1/me/player/devices', {
                    headers: {Authorization: 'Bearer ' + this.token}, signal: probe.signal
                });
                if (!result.ok) return this.trace('device_check_failed', result.status, attempt);
                const match = (await result.json()).devices.find(item => item.id === device);
                this.trace(!match ? 'device_missing' : match.is_restricted ? 'device_restricted' :
                    match.is_active ? 'device_active' : 'device_inactive', result.status, attempt);
            } catch {
                if (this.probe === probe) this.trace('device_check_failed', 0, attempt);
            } finally {
                clearTimeout(timeout);
            }
        }

        async checkDrift(revision) {
            // Ignore jitter. Legacy workers have only whole-second positions.
            this.nextCheck = performance.now() + 5000;
            try {
                const state = await this.player.getCurrentState();
                if (this.closed || revision !== this.revision || !state || state.paused ||
                    state.track_window.current_track.uri !== this.uri) return;
                const target = this.positionMs();
                const tolerance = this.serverTime ? 400 : 1500;
                if (Math.abs(state.position - target) > tolerance) await this.player.seek(target);
            } catch {
                // The next room tick can retry after the cooldown.
            }
        }

        setVolume(percent) {
            this.volume = percent;
            if (this.player) this.player.setVolume(percent / 100).catch(() => {
                if (!this.closed) this.status('Use your device controls to adjust the volume.');
            });
        }

        releasePlayer() {
            if (!this.closed) this.trace('replace');
            clearTimeout(this.timeout);
            if (this.probe) this.probe.abort();
            this.probe = null;
            this.waiting = [];
            const player = this.player;
            const frame = this.frame;
            this.frame = null;
            this.player = undefined;
            this.device = null;
            this.playing = false;
            if (this.needsGesture) {
                this.needsGesture = false;
                this.blocked(false);
            }
            // Let the SDK dispatch its disconnect message before unloading, even
            // if the player has already gone offline or never finished loading.
            if (player) Promise.resolve().then(() => player.disconnect()).catch(() => {});
            if (frame) setTimeout(() => frame.remove(), 0);
        }

        close() {
            this.trace('close');
            this.closed = true;
            clearTimeout(this.retryTimer);
            this.token = null;
            if (this.abort) this.abort.abort();
            this.releasePlayer();
        }
    };
})();
