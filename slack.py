"""Fire-and-forget Slack webhook notifications for EchoNest.

Posts deploy alerts, now-playing updates, and airhorn events to a Slack channel.
If SLACK_WEBHOOK_URL is not configured, all functions are silent no-ops.
"""

import html
import json
import logging
import re
import threading
from pathlib import Path
from urllib.parse import quote, unquote

import requests

from config import CONF
from slack_ui import track_announcement_row

logger = logging.getLogger(__name__)


def _get_url():
    return getattr(CONF, 'SLACK_WEBHOOK_URL', None) or None


def post(text, blocks=None, **options):
    """Fire-and-forget post to Slack. Never raises."""
    url = _get_url()
    if not url:
        return

    payload = {'text': text, **options}
    if blocks:
        payload['blocks'] = blocks

    def _send():
        try:
            requests.post(url, json=payload, timeout=5)
        except Exception:
            logger.debug("slack.post failed", exc_info=True)

    threading.Thread(target=_send, daemon=True).start()


def notify_deploy():
    """Post deploy notification with resync reminder.

    Rate-limited to once per 5 minutes via Redis to prevent Slack spam
    during crash loops.
    """
    try:
        import redis
        r = redis.StrictRedis(
            host=getattr(CONF, 'REDIS_HOST', None) or 'localhost',
            port=getattr(CONF, 'REDIS_PORT', None) or 6379,
            password=getattr(CONF, 'REDIS_PASSWORD', None) or None,
            decode_responses=True,
        )
        # SET NX with 5-min TTL — only succeeds if key doesn't exist
        if not r.set('SLACK|deploy_cooldown', '1', nx=True, ex=300):
            logger.debug("notify_deploy suppressed (cooldown active)")
            return
    except Exception:
        # Redis unavailable — send anyway (better one extra than none)
        pass
    post("\U0001f504 EchoNest is restarting \u2014 you may need to resync audio.")


def _parse_data(song):
    """Parse the raw API response from the song's data field."""
    data = song.get('data', '')
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return {}
    return data if isinstance(data, dict) else {}


def _track_url(song):
    """Build a track URL based on the song source."""
    src = song.get('src', '')
    trackid = song.get('trackid', '')
    if src == 'spotify' and trackid:
        return f"https://open.spotify.com/track/{trackid.split(':')[-1]}"
    if src == 'soundcloud':
        permalink = song.get('permalink_url', '')
        if permalink:
            return permalink
        if trackid:
            return f"https://soundcloud.com/tracks/{trackid}"
    if src == 'youtube' and trackid:
        return f"https://www.youtube.com/watch?v={trackid}"
    return ''


def _artist_url(song):
    """Extract the artist's profile URL based on the song source."""
    src = song.get('src', '')
    data = _parse_data(song)
    if src == 'spotify':
        artists = data.get('artists', [])
        if artists:
            return artists[0].get('external_urls', {}).get('spotify', '')
    elif src == 'soundcloud':
        user = data.get('user', {})
        if isinstance(user, dict):
            return user.get('permalink_url', '')
    elif src == 'youtube':
        snippet = data.get('snippet', {})
        if isinstance(snippet, dict):
            channel_id = snippet.get('channelId', '')
            if channel_id:
                return f"https://www.youtube.com/channel/{channel_id}"
    return ''


def notify_now_playing(song):
    """Post now-playing update with album art, title, artist, who added it."""
    if not song or not _get_url():
        return

    title = html.escape(' '.join(str(song.get('title') or 'Untitled').split())[:120], quote=False)
    artist = html.escape(' '.join(str(song.get('artist') or 'Unknown artist').split())[:120], quote=False)
    user = html.escape(' '.join(str(song.get('user') or '').split())[:120], quote=False)
    credit = f' · added by {user}' if user else ''

    def link(label, url):
        if isinstance(url, str) and re.fullmatch(r'https?://[^\s<>|]+', url) and '|' not in label:
            return f'<{html.escape(url, quote=False)}|{label}>'
        return label

    text = f'Now playing · {title} — {artist}{credit}'
    line = f'Now playing · {link(title, _track_url(song))} — {link(artist, _artist_url(song))}{credit}'
    row = track_announcement_row(dict(type='mrkdwn', text=line, verbatim=True), song.get('big_img') or song.get('img'))
    post(text, blocks=[row], unfurl_links=False, unfurl_media=False)


_AUDIO_DIR = Path(__file__).resolve().parent / 'static' / 'audio'
_AIRHORNS = {p.stem: p for p in _AUDIO_DIR.glob('*')
             if p.suffix in ('.mp3', '.wav', '.ogg') and p.is_file() and not p.is_symlink()}


def airhorn_audio(name):
    if name is not None and not isinstance(name, str):
        return None
    return _AIRHORNS.get(unquote(name) if name and name != 'None' else 'airhorn')


def airhorn_link(audio):
    url = f'https://{CONF.HOSTNAME}/static/audio/{quote(audio.name, safe="")}'
    return f'<{url}|Play {html.escape(audio.stem, quote=False)}>'


def airhorn_text(user, audio):
    text = f"📯 {html.escape(user, quote=False)} sounded an airhorn."
    return f'{text} {airhorn_link(audio)}' if audio else text


def notify_airhorn(user, airhorn_name):
    """Post airhorn event."""
    if _get_url():
        post(airhorn_text(user, airhorn_audio(airhorn_name)))


def pause_text(user, paused):
    user = html.escape(user, quote=False)
    return f'⏸️ {user} paused playback.' if paused else f'▶️ {user} unpaused playback.'


def notify_pause(user):
    """Post when playback is paused."""
    post(pause_text(user, True))


def notify_skip(user, song_title, song_artist):
    """Post when a song is skipped."""
    title = html.escape(str(song_title or 'Untitled'), quote=False)
    artist = html.escape(str(song_artist or 'Unknown artist'), quote=False)
    post(f"⏭️ {html.escape(user, quote=False)} skipped *{title}* by *{artist}*")


def notify_unpause(user):
    """Post when playback is unpaused."""
    post(pause_text(user, False))


def notify_nest_created(nest):
    """Post when a new nest is created."""
    if not nest or not _get_url():
        return

    name = nest.get('name', nest.get('code', '???'))
    creator = nest.get('creator', '')
    code = nest.get('code', '')

    text = f"\U0001fab9 New nest created: *{name}* (code: `{code}`) by {creator}"
    post(text)
