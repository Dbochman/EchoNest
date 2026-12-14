"""Block Kit views and private delivery for the EchoNest Slack app."""
import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

logger = logging.getLogger(__name__)
QUEUE_PAGE_SIZE = 10
BUTTONS = {'now': 'Now Playing', 'queue': 'Queue', 'add': 'Add to queue',
           'skip': 'Skip track', 'pause': 'Pause room', 'resume': 'Resume room',
           'connect': 'Connect Spotify', 'listen': 'Listen', 'stop': 'Stop', 'disconnect': 'Disconnect'}


def plain(text):
    return {'type': 'plain_text', 'text': text}


def section(text):
    return {'type': 'section', 'text': plain(text)}


def track_announcement_row(text_element, artwork):
    elements = []
    if isinstance(artwork, str) and len(artwork) <= 3000 and re.fullmatch(r'https://[^\s<>/]+/[^\s<>]*', artwork):
        elements.append(dict(type='image', image_url=artwork, alt_text='Album cover'))
    elements.append(text_element)
    return dict(type='context', elements=elements)


def controls(playing=None):
    rows = []
    room = ['now', 'queue', 'add']
    if playing is not None:
        room.append('resume' if playing.get('paused') else 'pause')
        if playing.get('id') and playing.get('trackid'):
            room.append('skip')
    for group in [room, ('connect', 'listen', 'stop', 'disconnect')]:
        buttons = []
        for action in group:
            button = dict(type='button', text=plain(BUTTONS[action]), action_id='echonest_' + action)
            if action == 'skip':
                button['value'] = str(playing['id'])
                button['confirm'] = dict(title=plain('Skip this track?'),
                                         text=plain('Skip ' + track_label(playing) + ' for everyone in the main Nest?'),
                                         confirm=plain('Skip track'), deny=plain('Cancel'))
            if action == 'disconnect':
                button['confirm'] = dict(title=plain('Disconnect Spotify?'),
                                         text=plain('EchoNest will forget your Spotify connection in this workspace.'),
                                         confirm=plain('Disconnect'), deny=plain('Cancel'))
            buttons.append(button)
        rows.append(dict(type='actions', elements=buttons))
    return rows


def reply(text, blocks=None, *, playing=None):
    if blocks is None:
        # Only trusted application copy uses mrkdwn, including private pairing links.
        blocks = [dict(type='section', text=dict(type='mrkdwn', text=text))]
    return dict(response_type='ephemeral', text=text, blocks=blocks + controls(playing),
                unfurl_links=False, unfurl_media=False)


def track_label(song):
    title = str(song.get('title') or 'Untitled')[:120]
    artist = str(song.get('artist') or 'Unknown artist')[:120]
    return f'{title} — {artist}'


def _playing_section(song, status, label):
    text = 'The main Nest is waiting for a song.'
    if song.get('trackid'):
        text = track_label(song)
        if label:
            text = f'{label} · {text}'
    block = section(text + '\n' + status)
    if song.get('trackid'):
        for image in (song.get('big_img'), song.get('img')):
            if isinstance(image, str) and len(image) <= 3000 and re.fullmatch(r'https://[^\s<>/]+/[^\s<>]*', image):
                block['accessory'] = dict(type='image', image_url=image,
                                          alt_text='Cover art for ' + track_label(song))
                break
    return block


def now_playing(song, status):
    label = 'Paused' if song.get('paused') else 'Now playing'
    return reply('EchoNest playback status', [_playing_section(song, status, label)], playing=song)


def _duration_ms(song):
    # Redis may return milliseconds as a string. Legacy tracks only have seconds.
    for key, scale in (('duration_ms', 1), ('duration', 1000)):
        try:
            duration = int(song[key]) * scale
        except (KeyError, TypeError, ValueError):
            continue
        if duration > 0:
            return duration
    return None


def _queue_section(songs, playing, start=0):
    if not songs:
        return section('The queue is empty. Add a track to play next.')

    next_ms = None
    current_duration = _duration_ms(playing)
    if (not playing.get('paused') and current_duration is not None
            and playing.get('server_ms') is not None and playing.get('pos_ms') is not None):
        next_ms = playing['server_ms'] + max(0, current_duration - playing['pos_ms'])

    rows = []
    for index, song in enumerate(songs[:start + QUEUE_PAGE_SIZE]):
        if index >= start:
            elements = [dict(type='text', text=f'{index + 1}. {track_label(song)}')]
            if next_ms is not None:
                timestamp = next_ms // 1000
                fallback = datetime.fromtimestamp(timestamp, timezone.utc).strftime('%H:%M UTC')
                elements.extend([dict(type='text', text='  ·  '),
                                 dict(type='date', timestamp=timestamp, format='{time}', fallback=fallback)])
            rows.append(dict(type='rich_text_section', elements=elements))
        if next_ms is not None:
            duration = _duration_ms(song)
            next_ms = next_ms + duration if duration is not None else None
    if playing.get('paused'):
        rows.append(dict(type='rich_text_section', elements=[
            dict(type='text', text='Start times will update when playback resumes.', style={'italic': True})]))
    return dict(type='rich_text', elements=rows)


def home(song, status, upcoming, notice=None):
    blocks = [dict(type='header', text=plain('Now Playing')),
              _playing_section(song, status, 'Paused' if song.get('paused') else '')]
    if notice:
        # Notices are application copy and can include a private Spotify pairing link.
        blocks.append(dict(type='section', text=dict(type='mrkdwn', text=notice)))
    blocks.extend([dict(type='divider'), dict(type='section', text=dict(type='mrkdwn', text='*Up next*')),
                   _queue_section(upcoming, song)])
    return reply('EchoNest Home', blocks, playing=song)


def queue(songs, playing, page=1):
    blocks = [{'type': 'header', 'text': plain('Up next')}]
    pages = max(1, (len(songs) + QUEUE_PAGE_SIZE - 1) // QUEUE_PAGE_SIZE)
    page = min(page, pages)
    blocks.append(_queue_section(songs, playing, (page - 1) * QUEUE_PAGE_SIZE))
    if pages > 1:
        buttons = [dict(type='button', action_id='echonest_queue_' + label.lower(),
                        text=plain(label), value=str(target))
                   for label, target in [('Previous', page - 1), ('Next', page + 1)] if 1 <= target <= pages]
        blocks.extend([dict(type='context', elements=[plain(f'Page {page} of {pages}')]),
                       dict(type='actions', elements=buttons)])
    return reply('EchoNest queue', blocks, playing=playing)


def track_uri(value):
    value = value.strip()
    if value.startswith('<') and value.endswith('>'):
        value = value[1:-1].split('|', 1)[0]
    match = re.fullmatch(r'spotify:track:([A-Za-z0-9]{22})', value)
    if not match:
        try:
            url = urlsplit(value)
        except ValueError:
            return None
        if url.scheme != 'https' or url.netloc != 'open.spotify.com':
            return None
        match = re.fullmatch(r'/(?:intl-[A-Za-z-]+/)?track/([A-Za-z0-9]{22})/?', url.path)
    return 'spotify:track:' + match[1] if match else None


def add_modal(installation):
    return dict(type='modal', callback_id='echonest_add', private_metadata=installation,
                title=plain('Add to queue'), submit=plain('Add track'), close=plain('Cancel'),
                blocks=[dict(type='input', block_id='track', label=plain('Spotify track link or URI'),
                             element=dict(type='plain_text_input', action_id='link', max_length=1500)),
                        section('Your confirmation will appear in EchoNest Home.')])


def valid_response_url(url):
    return isinstance(url, str) and bool(re.fullmatch(r'https://hooks\.slack\.com/(?:actions|commands)/[\w/-]+', url))


def deliver(url, body, token=None):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    try:
        result = requests.post(url, json=body, headers=headers, timeout=4, allow_redirects=False)
        if result.status_code == 200 and (not token or result.json().get('ok')):
            return True
        logger.warning('Slack delivery rejected (HTTP %s)', result.status_code)
    except (requests.RequestException, ValueError):
        logger.warning('Slack delivery unavailable')
    return False
