"""Deliver main Nest events to channels that invited their workspace's bot."""
import html
import logging
import re
import time
import uuid

import gevent
from gevent.pool import Pool
import requests

from slack import airhorn_audio, airhorn_text, pause_text
from slack_playback import FEED_TEAMS, PREFIX, Listeners
from slack_ui import plain, section, track_announcement_row, track_label

logger = logging.getLogger(__name__)
STREAM = PREFIX + 'room-events'
SCOPES = ('commands', 'chat:write', 'channels:read', 'groups:read', 'files:write')
LABELS = {'playing': 'Now playing', 'added': 'Queued by', 'removed': 'Removed from the queue',
          'moved': 'Queue reordered', 'cleared': 'Queue cleared', 'horn': 'Airhorn'}


def public_name(user, fallback):
    user = ' '.join(str(user or '').split())
    if user.lower() == 'the@echonest.com':
        return 'Bender'
    if user.lower().endswith('@slack.invalid'):
        return fallback
    return user.partition('@')[0][:100] or fallback


def enqueue(client, nest_id, kind, song=None, detail='', *, actor=None):
    """Append public announcement details alongside the room change."""
    if nest_id != 'main':
        return
    song = song or {}
    if kind == 'added':
        detail = public_name(detail or song.get('user'), 'Bender')
    if kind == 'skip':
        event = dict(kind=kind, title=' '.join(str(song.get('title') or 'Untitled').split())[:120],
                     artist=' '.join(str(song.get('artist') or 'Unknown artist').split())[:120])
    else:
        event = dict(kind=kind, track=track_label(song) if song else '',
                     art=str(song.get('big_img') or song.get('img') or '')[:3000], detail=str(detail or '')[:100])
    if kind in ('horn', 'skip', 'pause', 'resume'):
        event['actor'] = public_name(actor, 'Someone')
    client.xadd(STREAM, event, maxlen=512)


def membership(store, team, bot_user, channel, when, joined):
    if not re.fullmatch(r'[CG][A-Z0-9]+', channel or ''):
        return
    key = store.team_key(team)
    versions, channels = key + ':membership', key + ':channels'

    def change(pipe):
        installed, own_bot = pipe.hmget(key, 'installed', 'bot_user')
        if not installed or not own_bot or own_bot != bot_user or int(installed) // 10**9 > when:
            return
        if float(pipe.hget(versions, channel) or 0) >= when:
            return
        pipe.multi()
        pipe.hset(versions, channel, repr(when))
        if joined:
            pipe.hsetnx(channels, channel, f'{max(0, int(when * 1000) - 1)}-18446744073709551615')
        else:
            pipe.hdel(channels, channel)

    store.r.transaction(change, key, versions)


class SlackError(Exception):
    def __init__(self, code, delay=0):
        super().__init__(code)
        self.code, self.delay = code, delay


def _api(token, method, **params):
    url = 'https://slack.com/api/' + method
    headers = {'Authorization': 'Bearer ' + token}
    try:
        if method == 'users.conversations':
            res = requests.get(url, params=params, headers=headers, timeout=5, allow_redirects=False)
        elif method == 'files.getUploadURLExternal':
            res = requests.post(url, data=params, headers=headers, timeout=5, allow_redirects=False)
        else:
            res = requests.post(url, json=params, headers=headers, timeout=5, allow_redirects=False)
        if res.status_code == 429:
            delay = res.headers.get('Retry-After', '')
            raise SlackError('ratelimited', max(1, int(delay)) if delay.isdigit() else 30)
        res.raise_for_status()
        data = res.json()
    except (requests.RequestException, ValueError):
        raise SlackError('unavailable', 10) from None
    if not data.get('ok'):
        raise SlackError(data.get('error', 'unknown'))
    return data


def _seed(store, team, key, token, bot, stamp):
    """Recover channels already joined when an admin upgrades the installation."""
    found = set()
    cursor = ''
    while True:
        data = _api(token, 'users.conversations', types='public_channel,private_channel',
                    exclude_archived='true', limit=200, cursor=cursor)
        found.update(c['id'] for c in data['channels'] if not (c.get('is_im') or c.get('is_mpim') or c.get('is_archived')))
        cursor = data.get('response_metadata', {}).get('next_cursor')
        if not cursor:
            break
    for channel in found | set(store.r.hkeys(key + ':channels')):
        membership(store, team, bot, channel, float(stamp), channel in found)

    def finish(pipe):
        if pipe.hget(key, 'feed_seed') == stamp:
            pipe.multi()
            pipe.hdel(key, 'feed_seed')
    store.r.transaction(finish, key)


def _share_audio(store, token, channel, delivery_id, audio, caption):
    # Keep the uploaded file ID so a timeout during sharing retries the same file.
    key = PREFIX + 'horn-file:' + delivery_id
    file_id = store.r.get(key)
    if not file_id:
        upload = _api(token, 'files.getUploadURLExternal', filename=audio.name, length=audio.stat().st_size)
        url = upload.get('upload_url', '')
        file_id = upload.get('file_id', '')
        if not url.startswith('https://files.slack.com/upload/') or not re.fullmatch(r'F[A-Z0-9]+', file_id):
            raise SlackError('invalid_upload_ticket')
        try:
            with audio.open('rb') as clip:
                response = requests.post(url, data=clip, headers={'Content-Type': 'application/octet-stream'},
                                         timeout=10, allow_redirects=False)
        except requests.RequestException:
            raise SlackError('upload_failed') from None
        if response.status_code != 200:
            raise SlackError('upload_failed')
        if not store.r.set(key, file_id, nx=True, ex=7 * 86400):
            file_id = store.r.get(key)
    _api(token, 'files.completeUploadExternal', channel_id=channel,
         files=[{'id': file_id, 'title': audio.name}], initial_comment=caption)


def _message(event):
    kind = event['kind']
    actor = event.get('actor') or 'Someone'
    if kind == 'horn':
        return dict(text=airhorn_text(actor, airhorn_audio(event['detail'])), unfurl_links=False, unfurl_media=False)
    if kind in ('pause', 'resume'):
        return dict(text=pause_text(actor, kind == 'pause'), mrkdwn=False, parse='none',
                    unfurl_links=False, unfurl_media=False)
    if kind == 'skip':
        title, artist = event['title'], event['artist']
        elements = [dict(type='text', text=f'⏭️ {actor} skipped '),
                    dict(type='text', text=title, style={'bold': True}), dict(type='text', text=' by '),
                    dict(type='text', text=artist, style={'bold': True})]
        text = ''.join(element['text'] for element in elements)
        row = dict(type='rich_text_section', elements=elements)
        return dict(text=html.escape(text, quote=False), blocks=[dict(type='rich_text', elements=[row])],
                    mrkdwn=False, parse='none', unfurl_links=False, unfurl_media=False)
    label, track, detail = LABELS[kind], event['track'], event['detail']
    if kind == 'moved':
        label += f' · now #{detail}'
    elif kind == 'added':
        label += f' {detail or "Bender"}'
    text = f'{label} · {track}' if track else label
    if kind in ('playing', 'added'):
        text = ' '.join(text.split())
        blocks = [track_announcement_row(plain(text), event['art'])]
    else:
        blocks = [dict(type='header', text=plain(label))]
        if track:
            blocks.append(section(track))
    return dict(text=html.escape(text, quote=False), blocks=blocks, mrkdwn=False,
                parse='none', unfurl_links=False, unfurl_media=False)


def _post_event(store, token, channel, delivery_id, event):
    message = _message(event)
    audio = airhorn_audio(event['detail']) if event['kind'] == 'horn' else None
    if audio:
        try:
            _share_audio(store, token, channel, delivery_id, audio, message['text'])
            return
        except SlackError as exc:
            if exc.code not in ('missing_scope', 'file_type_not_allowed', 'file_uploads_disabled',
                                'file_uploads_except_images_disabled', 'file_upload_size_restricted',
                                'no_permission', 'posting_to_channel_denied', 'user_is_external_guest',
                                'slack_connect_file_upload_sharing_blocked',
                                'slack_connect_blocked_file_type', 'blocked_file_type', 'access_denied',
                                'invalid_upload_ticket', 'upload_failed', 'file_not_found'):
                raise
    try:
        _api(token, 'chat.postMessage', channel=channel, client_msg_id=delivery_id, **message)
    except SlackError as exc:
        if 'blocks' not in message or exc.code not in ('invalid_blocks', 'posting_to_channel_denied'):
            raise
        message.pop('blocks')
        _api(token, 'chat.postMessage', channel=channel, client_msg_id=delivery_id, **message)


def _deliver(store, team, key, channel, cursor, token):
    rows = store.r.xrange(STREAM, min='(' + cursor, count=1)
    if not rows:
        return
    event_id, event = rows[0]
    delivery_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f'echonest/{team}/{channel}/{event_id}'))
    if not store.r.set(PREFIX + 'sending:' + delivery_id, '1', nx=True, ex=30 if event['kind'] == 'horn' else 12):
        return
    channels = key + ':channels'
    if store.r.hget(channels, channel) != cursor:
        return
    removed = False
    try:
        _post_event(store, token, channel, delivery_id, event)
    except SlackError as exc:
        if exc.code in ('not_in_channel', 'channel_not_found', 'is_archived'):
            removed = True
        elif exc.code != 'duplicate_message':
            raise

    def advance(pipe):
        if pipe.hget(channels, channel) == cursor:
            pipe.multi()
            if removed:
                pipe.hdel(channels, channel)
            else:
                pipe.hset(channels, channel, event_id)
    store.r.transaction(advance, channels)


def dispatch_team(store, team):
    r, key = store.r, store.team_key(team)
    cooldown = key + ':feed-cooldown'
    if r.exists(cooldown):
        return
    bot, sealed, seed = r.hmget(key, 'bot_user', 'bot_token', 'feed_seed')
    if not bot or not sealed:
        return
    token = store.open(sealed)
    if seed:
        try:
            _seed(store, team, key, token, bot, seed)
        except SlackError as exc:
            r.setex(cooldown, exc.delay or 60, '1')
            return
    for channel, cursor in r.hgetall(key + ':channels').items():
        try:
            _deliver(store, team, key, channel, cursor, token)
        except SlackError as exc:
            if exc.delay or exc.code in ('invalid_auth', 'token_revoked', 'missing_scope'):
                r.setex(cooldown, exc.delay or 60, '1')
                return
            # A restricted channel must not block the other channels in this workspace.
            logger.warning('Slack channel post declined (%s)', exc.code)


def run(r):
    store = Listeners(r)
    pool = Pool(8)
    running = set()

    def dispatch(team):
        try:
            dispatch_team(store, team)
        except Exception as exc:
            logger.warning('Slack announcement delivery interrupted (%s)', type(exc).__name__)
        finally:
            running.discard(team)

    while True:
        try:
            for team in r.smembers(FEED_TEAMS) - running:
                running.add(team)
                pool.spawn(dispatch, team)
        except Exception as exc:
            logger.warning('Slack announcement worker unavailable (%s)', type(exc).__name__)
        gevent.sleep(1)
