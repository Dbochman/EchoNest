"""Spotify Connect sessions for Slack listeners. No browser or host account required."""
import json
import logging
import time

import gevent
from gevent.pool import Pool
import requests
from cryptography.fernet import Fernet, InvalidToken

from config import CONF

logger = logging.getLogger(__name__)
PREFIX = 'SLACKBOT:'
ACTIVE = PREFIX + 'active'
FEED_TEAMS = PREFIX + 'feed-teams'
SESSION_SECONDS = 4 * 3600
DRIFT_CHECK_SECONDS = 1
DRIFT_TOLERANCE_MS = 1000
COMMAND_SETTLE_SECONDS = 3
RATE_LIMIT = PREFIX + 'spotify-cooldown'
SPOTIFY_SCOPES = 'user-read-playback-state user-modify-playback-state'
PLAYER_URL = 'https://api.spotify.com/v1/me/player'
TOKEN_URL = 'https://accounts.spotify.com/api/token'


def configured():
    return all((CONF.SLACK_APP_ID, CONF.SLACK_CLIENT_ID, CONF.SLACK_CLIENT_SECRET,
                CONF.SLACK_SIGNING_SECRET, CONF.SLACK_TOKEN_KEY, CONF.HOSTNAME,
                CONF.SPOTIFY_CLIENT_ID, CONF.SPOTIFY_CLIENT_SECRET))


class Listeners:
    """One Redis hash per installation. Member values include encrypted OAuth grants."""

    def __init__(self, redis_client):
        self.r = redis_client
        self.cipher = Fernet(CONF.SLACK_TOKEN_KEY)

    @staticmethod
    def team_key(team):
        return PREFIX + 'team:' + team

    def install(self, team, bot_token=None, bot_user=None):
        # An installer can grant the existing app access again without resetting users.
        key = self.team_key(team)
        with self.r.pipeline() as pipe:
            pipe.hsetnx(key, 'installed', str(time.time_ns()))
            if bot_token:
                pipe.hset(key, 'bot_token', self.seal(bot_token))
            if bot_token and bot_user:
                pipe.hset(key, mapping={'bot_user': bot_user, 'feed_seed': str(time.time())})
                pipe.sadd(FEED_TEAMS, team)
            pipe.execute()

    def uninstall(self, team, event_time):
        key = self.team_key(team)

        def remove(pipe):
            installed = pipe.hget(key, 'installed')
            if not installed or int(installed) // 10**9 > event_time:
                pipe.unwatch()
                return
            members = [team + ':' + user for user in pipe.hkeys(key) if user.startswith(('U', 'W'))]
            pipe.multi()
            pipe.delete(key, key + ':channels', key + ':membership')
            pipe.srem(FEED_TEAMS, team)
            if members:
                pipe.srem(ACTIVE, *members)

        self.r.transaction(remove, key)

    def seal(self, data):
        return self.cipher.encrypt(json.dumps(data).encode()).decode()

    def open(self, value):
        return json.loads(self.cipher.decrypt(value.encode()))

    def read(self, team, user):
        return self.r.hmget(self.team_key(team), 'installed', user)

    def save(self, member, previous, data):
        """Ignore writes from an old job after stop, unlink, re-link or uninstall."""
        team, user = member.split(':')
        key = self.team_key(team)

        def update(pipe):
            if not previous[0] or pipe.hmget(key, 'installed', user) != previous:
                pipe.unwatch()
                return False
            pipe.multi()
            if data is None:
                pipe.hdel(key, user)
            else:
                pipe.hset(key, user, self.seal(data))
            if data and data.get('until'):
                pipe.sadd(ACTIVE, member)
            else:
                pipe.srem(ACTIVE, member)
            return True

        return self.r.transaction(update, key, value_from_callable=True)


class PlaybackError(Exception):
    """A user-facing failure with no credentials or raw API responses."""


class RateLimited(PlaybackError):
    def __init__(self, response):
        delay = response.headers.get('Retry-After', '')
        self.seconds = max(1, int(delay)) if str(delay).isdigit() else 30
        try:
            self.quota_exceeded = response.json()['error']['reason'] == 'QUOTA_EXCEEDED'
        except (KeyError, TypeError, ValueError):
            self.quota_exceeded = False
        super().__init__('Spotify is limiting playback requests.')


def spotify_grant(fields, previous=None):
    try:
        response = requests.post(TOKEN_URL, data=fields, timeout=5,
                                 auth=(CONF.SPOTIFY_CLIENT_ID, CONF.SPOTIFY_CLIENT_SECRET),
                                 allow_redirects=False)
        if response.status_code == 200:
            body = response.json()
            refresh = body.get('refresh_token') or (previous or {}).get('refresh_token')
            scopes = body.get('scope', SPOTIFY_SCOPES).split()
            if refresh and body.get('access_token') and set(SPOTIFY_SCOPES.split()) <= set(scopes):
                return dict(access_token=body['access_token'], refresh_token=refresh,
                            expires_at=time.time() + int(body['expires_in']))
    except (requests.RequestException, KeyError, ValueError, TypeError):
        pass
    raise PlaybackError('Spotify authorization failed. Run /echonest connect to try again.')


def _request(grant, method, path='', **kwargs):
    try:
        response = requests.request(
            method, PLAYER_URL + path, timeout=5, allow_redirects=False,
            headers={'Authorization': 'Bearer ' + grant['access_token']}, **kwargs)
        if response.status_code in (200, 204):
            return response.json() if method == 'GET' and response.status_code == 200 else {}
        if response.status_code == 429:
            raise RateLimited(response)
    except (requests.RequestException, ValueError):
        raise PlaybackError('Spotify did not respond. Try /echonest listen again later.') from None
    messages = {
        401: 'Spotify authorization expired. Run /echonest connect.',
        403: 'Spotify declined playback. Check Premium, app access and device restrictions.',
        404: 'Spotify lost the device. Start music there and run /echonest listen.',
    }
    raise PlaybackError(messages.get(response.status_code, 'Spotify playback failed. Try /echonest listen later.'))


def _track(song):
    if song.get('src') != 'spotify' or song.get('type') == 'episode':
        return None
    uri = song.get('trackid') or ''
    if not uri.startswith('spotify:track:'):
        return None
    return (str(song.get('id')), uri)


def _follow(data, song, sampled, current):
    """Send commands only on a transition or a drift check, always to the chosen device."""
    track = _track(song)
    playing = bool(track and not song.get('paused'))
    previous = data.get('uri')
    if not playing and not previous:
        data['status'] = 'Waiting for a Spotify track in the Nest.'
        return
    grant = data['grant']
    if grant['expires_at'] <= time.time() + 30:
        grant = data['grant'] = spotify_grant(
            {'grant_type': 'refresh_token', 'refresh_token': grant['refresh_token']}, grant)

    state = _request(grant, 'GET')
    device = state.get('device') or {}
    device_id = device.get('id')
    if not device_id or not device.get('is_active') or device.get('is_restricted'):
        raise PlaybackError('Start a song on a Spotify Connect device, then run /echonest listen.')
    if data.get('device') and device_id != data['device']:
        raise PlaybackError('Your active device changed. Run /echonest listen to follow on the new device.')
    data['device'] = device_id
    observed = (state.get('item') or {}).get('uri')
    # At a room track boundary Spotify can already be on its own next track.
    # Check for manual overrides while the room still expects the same occurrence.
    same_occurrence = track and track == (data.get('occurrence'), previous)
    # Connect may briefly report the previous track or pause state after /play.
    if playing and same_occurrence and time.time() < data.get('play_settles_at', 0):
        if observed != previous or not state.get('is_playing'):
            return
    if previous and observed and observed != previous and same_occurrence:
        raise PlaybackError('You selected another song. Run /echonest listen to rejoin.')

    def send(action, **kwargs):
        # An overlapping stop or uninstall must win over a slow device lookup.
        if current():
            _request(grant, 'PUT', '/' + action, params={'device_id': device_id}, **kwargs)

    if not playing:
        if state.get('is_playing') and observed == previous:
            send('pause')
        data.pop('uri', None)
        data['status'] = 'Waiting for the Nest to resume Spotify playback.'
        return

    position = song.get('pos_ms')
    if position is None:
        position = int(float(song.get('pos') or 0) * 1000)
    position = max(0, position + round((time.monotonic() - sampled) * 1000))
    if song.get('duration_ms'):
        position = min(position, song['duration_ms'] - 1)

    occurrence, uri = track
    if previous != uri or occurrence != data.get('occurrence'):
        send('play', json={'uris': [uri], 'position_ms': position})
        data['play_settles_at'] = time.time() + COMMAND_SETTLE_SECONDS
        data.pop('seek_after', None)
    elif not state.get('is_playing'):
        raise PlaybackError('Playback paused on your device. Run /echonest listen to rejoin.')
    elif observed == uri and state.get('progress_ms') is not None:
        drift = abs(state['progress_ms'] - position)
        if drift > DRIFT_TOLERANCE_MS and time.time() >= data.get('seek_after', 0) and current():
            _request(grant, 'PUT', '/seek', params={'device_id': device_id, 'position_ms': position})
            data['seek_after'] = time.time() + COMMAND_SETTLE_SECONDS
    data.update(uri=uri, occurrence=occurrence, status='Following the main Nest on Spotify.')


def sync_member(store, member, song, sampled):
    team, user = member.split(':')
    original = store.read(team, user)
    if not all(original):
        store.r.srem(ACTIVE, member)
        return
    try:
        data = store.open(original[1])
    except InvalidToken:
        logger.warning('Could not decrypt a Slack listener grant. Check the token key.')
        store.r.srem(ACTIVE, member)
        return
    if not data.get('until'):
        return
    track = _track(song)
    target = list(track) if track and not song.get('paused') else None
    now = time.time()
    try:
        if data['until'] <= now:
            raise PlaybackError('Session ended after four hours. Run /echonest listen to rejoin.')
        if 'target' in data and data['target'] == target:
            if target is None or data.get('checked_second') == int(now):
                return
        if store.r.exists(RATE_LIMIT):
            return
        _follow(data, song, sampled, lambda: store.read(team, user) == original)
        data.update(target=target, checked_second=int(now))
        data.pop('rate_limit_count', None)
    except RateLimited as exc:
        # Spotify shares limits across listeners. Concurrent 429s can extend the wait.
        with store.r.pipeline() as pipe:
            pipe.set(RATE_LIMIT, '1', nx=True, ex=exc.seconds)
            pipe.expire(RATE_LIMIT, exc.seconds, gt=True)
            pipe.execute()
        attempts = data.get('rate_limit_count', 0) + 1
        if exc.quota_exceeded or attempts >= 3:
            data = dict(grant=data['grant'], status='Spotify limited playback. Try /echonest listen later.')
        else:
            data.update(rate_limit_count=attempts, status='Waiting for Spotify’s rate limit to clear.')
    except PlaybackError as exc:
        data = {'grant': data['grant'], 'status': str(exc)}
    store.save(member, original, data)


def run_slack_playback(db):
    """Run alongside the main player. Slow accounts cannot stall the Nest clock."""
    store = Listeners(db._r)
    pool = Pool(8)
    pending = set()

    def sync(member, song, sampled):
        try:
            sync_member(store, member, song, sampled)
        except Exception as exc:
            logger.warning('Slack listener sync failed (%s)', type(exc).__name__)
        finally:
            pending.discard(member)

    while True:
        try:
            ready = store.r.smembers(ACTIVE) - pending
            if ready:
                song = db.get_now_playing()
                sampled = time.monotonic()
                for member in ready:
                    pending.add(member)
                    pool.spawn(sync, member, song, sampled)
        except Exception as exc:
            logger.warning('Slack playback worker unavailable (%s)', type(exc).__name__)
        gevent.sleep(DRIFT_CHECK_SECONDS)
