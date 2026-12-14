"""Installable /echonest Slack app. The existing outgoing webhook stays independent."""
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from urllib.parse import urlencode

import gevent
import requests
from cryptography.fernet import InvalidToken
from flask import Blueprint, abort, jsonify, redirect, render_template, request, session

from config import CONF
import slack_ui as ui
import slack_channels
from slack_ui import reply as _reply
from slack_playback import (ACTIVE, PREFIX, SESSION_SECONDS, SPOTIFY_SCOPES, Listeners,
                            PlaybackError, configured, spotify_grant)

LINK_SECONDS = 300
logger = logging.getLogger(__name__)
HELP = ('/echonest now · See the main Nest\n/echonest queue · See upcoming tracks\n'
        '/echonest skip · Skip the current track for everyone\n'
        '/echonest pause or /echonest resume · Pause or resume the main Nest\n'
        '/echonest add [Spotify track link] · Add to the queue\n/echonest connect · Link Spotify\n'
        '/echonest listen · Follow on your active Spotify device for up to four hours\n'
        '/echonest stop · Stop following and leave Spotify playing\n'
        '/echonest disconnect · Stop following and forget your Spotify connection\n'
        'For channel announcements, open the channel and invite @EchoNest.')


def _url(path):
    return 'https://' + CONF.HOSTNAME + '/slack/' + path


def _spotify_redirect():
    return 'https://' + CONF.HOSTNAME + '/authentication/spotify_callback'


def _page(title, message, command=None, error=False):
    return render_template('slack.html', title=title, message=message, command=command), 400 if error else 200


def _verify():
    timestamp = request.headers.get('X-Slack-Request-Timestamp', '')
    signature = request.headers.get('X-Slack-Signature', '')
    if not re.fullmatch(r'[0-9]{10}', timestamp) or abs(time.time() - int(timestamp)) > 300:
        abort(401)
    body = request.get_data()
    digest = hmac.new(CONF.SLACK_SIGNING_SECRET.encode(),
                      b'v0:' + timestamp.encode() + b':' + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(('v0=' + digest).encode(), signature.encode()):
        abort(401)
    return digest


def _state(r, kind, context):
    nonce = 'slack-' + secrets.token_urlsafe(32)
    session['slack_' + kind] = nonce
    r.setex(PREFIX + kind + ':' + nonce, LINK_SECONDS, json.dumps(context))
    return nonce


def _consume(r, kind):
    expected = session.get('slack_' + kind)
    if not expected or not hmac.compare_digest(expected.encode(), request.args.get('state', '').encode()):
        abort(400)
    session.pop('slack_' + kind)
    payload = r.getdel(PREFIX + kind + ':' + expected)
    if not payload:
        abort(400)
    return json.loads(payload)


def _connect_link(store, team, user, installation):
    ticket = secrets.token_urlsafe(32)
    with store.r.pipeline() as pipe:
        pipe.setex(PREFIX + 'ticket:' + ticket, LINK_SECONDS, json.dumps([team, user, installation]))
        pipe.setex(_pair_key(team, user, installation), LINK_SECONDS, ticket)
        pipe.execute()
    return _reply(f'<{_url("spotify")}?ticket={ticket}|Connect your Spotify account> '
                  'within five minutes. Keep the link private. Then paste the one-time command '
                  'back here. You need Spotify Premium and access to EchoNest.')


def _pair_key(team, user, installation):
    return f'{PREFIX}pair:{installation}:{team}:{user}'


def _start_session(grant):
    return dict(grant=grant, until=time.time() + SESSION_SECONDS,
                status='Connecting to Spotify. Check /echonest now in a few seconds.')


def _claim_pair(store, team, user, installed, code):
    if not re.fullmatch('[a-fA-F0-9]{12}', code):
        return False
    key = _pair_key(team, user, installed)
    team_key = store.team_key(team)

    def claim(pipe):
        value = pipe.get(key)
        if not value or pipe.hget(team_key, 'installed') != installed:
            return False
        try:
            pair = store.open(value)
        except InvalidToken:
            return False
        if not hmac.compare_digest(pair['code'], code.lower()):
            return False
        pipe.multi()
        pipe.delete(key)
        pipe.hset(team_key, user, store.seal(_start_session(pair['grant'])))
        pipe.sadd(ACTIVE, team + ':' + user)
        return True

    return store.r.transaction(claim, key, team_key, value_from_callable=True)


def _installed_token(store, team):
    sealed = store.r.hget(store.team_key(team), 'bot_token')
    return store.open(sealed) if sealed else None


def _show(store, team, user, result, response_url=None, *, replace=False):
    if ui.valid_response_url(response_url):
        return ui.deliver(response_url, dict(result, replace_original=replace))
    token = _installed_token(store, team)
    if token:
        return ui.deliver('https://slack.com/api/views.publish', dict(
            user_id=user, view=dict(type='home', blocks=result['blocks'])), token)


def _add_track(db, team, user, uri, queued_by):
    # Stable per-workspace identities participate in the normal fair-queue scoring.
    member = hashlib.sha256(f'{team}:{user}'.encode()).hexdigest()[:24]
    try:
        db.add_spotify_song(f'slack-{member}@slack.invalid', uri, queued_by=queued_by)
    except Exception as exc:
        logger.warning('Slack queue addition failed (%s)', type(exc).__name__)
        return _reply('Could not add that track. Check the queue and try again.')
    return _reply('Added your track to the main Nest queue.')


def _run_action(db, team, user, action, installed, response_url=None, trigger=None, member_name=None, *, skip_id=None):
    store = Listeners(db._r)
    if not installed or store.r.hget(store.team_key(team), 'installed') != installed:
        return
    on_home = not ui.valid_response_url(response_url)
    notice_key = f'{PREFIX}queue-notice:{installed}:{team}:{user}'
    if on_home and action in ('home', 'now'):
        result = _command(db, team, user, 'now', home=True, notice=store.r.getdel(notice_key))
        return _show(store, team, user, result)
    if action == 'add':
        token = _installed_token(store, team)
        if token and trigger and ui.deliver('https://slack.com/api/views.open', dict(
                trigger_id=trigger, view=ui.add_modal(installed)), token):
            return
        result = _reply('Paste a Spotify track link after /echonest add to queue it directly.')
    elif action.startswith('add '):
        result = _add_track(db, team, user, action[4:], member_name)
        if on_home:
            store.r.setex(notice_key, 300, result['text'])
    else:
        result = _command(db, team, user, action, skip_id=skip_id, member_name=member_name)
    if on_home and action.partition(' ')[0] != 'queue':
        result = _command(db, team, user, 'now', home=True, notice=result['text'])
    _show(store, team, user, result, response_url, replace=action in ('pause', 'resume', 'skip'))


def _identity(team, user):
    return (isinstance(team, str) and re.fullmatch('T[A-Z0-9]+', team)
            and isinstance(user, str) and re.fullmatch('[UW][A-Z0-9]+', user))


def _first_delivery(r, delivery):
    return r.set(PREFIX + 'request:' + delivery, '1', nx=True, ex=610)


def _room_control(db, action, skip_id, member_name):
    actor = slack_channels.public_name(member_name, 'A Slack member')
    if action == 'pause':
        message = 'Paused the main Nest.' if db.pause(actor) else 'The main Nest is already paused.'
    elif action in ('resume', 'unpause'):
        message = 'Resumed the main Nest.' if db.unpause(actor) else 'The main Nest is already running.'
    else:
        accepted = db.kill_playing(actor, expected_id=skip_id)
        song = db.get_now_playing()
        if accepted:
            message = 'Skipping the current track in the main Nest.'
            # A button callback runs in the background. Give the player a tick to advance the card.
            if skip_id:
                for _ in range(8):
                    if song.get('id') and str(song['id']) != skip_id:
                        break
                    gevent.sleep(0.25)
                    song = db.get_now_playing()
        elif not song.get('trackid'):
            message = 'There is no current track to skip.'
        elif skip_id and str(song.get('id')) != skip_id:
            message = 'The track changed before you confirmed. Choose Skip track again for the current track.'
        else:
            message = 'That track is already ending.'
        return _reply(message, playing=song)
    return _reply(message, playing=db.get_now_playing())


def _command(db, team, user, text, *, home=False, notice=None, skip_id=None, member_name=None):
    store = Listeners(db._r)
    member = team + ':' + user
    original = store.read(team, user)
    installed, saved = original
    if not installed:
        return _reply('Install EchoNest in this workspace first.')
    parts = text.strip().split()
    action = parts[0].lower() if parts else 'now'
    if action == 'queue':
        if len(parts) == 1 or (len(parts) == 2 and re.fullmatch(r'[1-9][0-9]{0,5}', parts[1])):
            return ui.queue(db.get_queued(include_preview=False), db.get_now_playing(),
                            int(parts[1]) if len(parts) == 2 else 1)
        return _reply('Use /echonest queue or /echonest queue followed by a page number.')
    if len(parts) > 1 and (action != 'listen' or len(parts) != 2):
        return _reply(HELP)
    if action in ('skip', 'pause', 'resume', 'unpause'):
        return _room_control(db, action, skip_id, member_name)
    pair_key = _pair_key(team, user, installed)
    if action == 'disconnect':
        store.r.delete(pair_key)
        if store.save(member, original, None):
            return _reply('Disconnected. EchoNest forgot your Slack Spotify link. Your device keeps playing.')
        return _reply('Your connection changed. Try /echonest disconnect again.')
    if action == 'connect':
        return _connect_link(store, team, user, installed)
    try:
        data = store.open(saved) if saved else {}
    except InvalidToken:
        data = {}
    if action in ('now', 'status'):
        status = data.get('status', 'Use Connect Spotify to link your account.')
        song = db.get_now_playing()
        if home:
            upcoming = db.get_queued(include_preview=False, limit=ui.QUEUE_PAGE_SIZE)
            return ui.home(song, status, upcoming, notice)
        return ui.now_playing(song, status)
    if action == 'listen':
        if len(parts) == 2:
            if not _claim_pair(store, team, user, installed, parts[1]):
                return _reply('That code is invalid or expired. Run /echonest connect in this workspace.')
            return _reply('Spotify connected. Joining the main Nest. Check /echonest now for playback status.')
        if not data:
            return _connect_link(store, team, user, installed)
        data = _start_session(data['grant'])
        reply = ('Joining the main Nest on your active Spotify device. Check /echonest now for status. '
                 'Run /echonest stop to leave. Sync ends automatically after four hours.')
    elif action == 'stop':
        if not data:
            return _reply('You are not following this Nest.')
        data = dict(grant=data['grant'], status='Sync is off. Run /echonest listen to rejoin.')
        reply = 'Stopped following the Nest. Your device keeps playing.'
    else:
        return _reply(HELP)
    if not store.save(member, original, data):
        return _reply('Your Spotify connection changed. Run /echonest now to check it.')
    return _reply(reply)


def create_slack_blueprint(get_db):
    bp = Blueprint('slackbot', __name__, url_prefix='/slack')

    @bp.before_request
    def require_settings():
        if not configured():
            abort(404)

    @bp.after_request
    def private(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Frame-Options'] = 'DENY'
        return response

    @bp.get('')
    def home():
        return render_template('slack.html', title='Listen together from Slack',
                               message='Everyone follows the same main Nest. Each listener connects their own '
                                       'Spotify Premium account and chooses when to start listening.',
                               install=True)

    @bp.get('/install')
    def install():
        state = _state(get_db()._r, 'install', True)
        return redirect('https://slack.com/oauth/v2/authorize?' + urlencode(dict(
            client_id=CONF.SLACK_CLIENT_ID, scope=','.join(slack_channels.SCOPES), state=state,
            redirect_uri=_url('oauth/callback'))))

    @bp.get('/oauth/callback')
    def installed():
        r = get_db()._r
        _consume(r, 'install')
        code = request.args.get('code')
        if code:
            try:
                response = requests.post('https://slack.com/api/oauth.v2.access', timeout=5,
                                         auth=(CONF.SLACK_CLIENT_ID, CONF.SLACK_CLIENT_SECRET),
                                         data={'code': code, 'redirect_uri': _url('oauth/callback')},
                                         allow_redirects=False)
                result = response.json() if response.status_code == 200 else {}
                team = (result.get('team') or {}).get('id', '')
                if (result.get('ok') and result.get('app_id') == CONF.SLACK_APP_ID
                        and set(slack_channels.SCOPES) <= set(result.get('scope', '').split(','))
                        and re.fullmatch(r'[UW][A-Z0-9]+', result.get('bot_user_id', ''))
                        and result.get('access_token') and not result.get('is_enterprise_install')
                        and re.fullmatch('T[A-Z0-9]+', team)):
                    Listeners(r).install(team, result['access_token'], result['bot_user_id'])
                    return _page('EchoNest is installed', 'Open the channel where you want announcements and invite EchoNest. '
                                 'Repeat in any other channel you choose. Use /echonest for private playback controls.',
                                 '/invite @EchoNest')
            except (requests.RequestException, ValueError):
                pass
        return _page('Installation incomplete', 'Start again from the EchoNest installation link.', error=True)

    @bp.post('/commands')
    def commands():
        digest = _verify()
        form = request.form
        team, user = form.get('team_id', ''), form.get('user_id', '')
        if (form.get('api_app_id') != CONF.SLACK_APP_ID or form.get('command') != '/echonest'
                or not _identity(team, user)):
            abort(403)
        db = get_db()
        if not _first_delivery(db._r, 'slash:' + (form.get('trigger_id') or digest)):
            return '', 200
        text = form.get('text', '').strip()
        words = text.split(None, 1)
        if words and words[0].lower() == 'add':
            installed = db._r.hget(Listeners.team_key(team), 'installed')
            if not installed:
                return _reply('Install EchoNest in this workspace first.')
            action = 'add'
            if len(words) == 2:
                uri = ui.track_uri(words[1])
                if not uri:
                    return _reply('Enter a Spotify track link or spotify:track: URI.')
                action += ' ' + uri
            gevent.spawn(_run_action, db, team, user, action, installed, form.get('response_url'),
                         form.get('trigger_id'), form.get('user_name'))
            return '', 200
        return _command(db, team, user, text, member_name=form.get('user_name'))

    @bp.post('/actions')
    def actions():
        digest = _verify()
        try:
            payload = json.loads(request.form.get('payload', ''))
        except ValueError:
            abort(400)
        if not isinstance(payload, dict) or payload.get('api_app_id') != CONF.SLACK_APP_ID:
            abort(403)
        team = (payload.get('team') or {}).get('id')
        user = (payload.get('user') or {}).get('id')
        if not _identity(team, user):
            abort(403)
        db = get_db()
        installed = db._r.hget(Listeners.team_key(team), 'installed')
        if not installed:
            abort(403)
        trigger = payload.get('trigger_id')
        if payload.get('type') == 'view_submission':
            view = payload.get('view', {})
            if view.get('callback_id') != 'echonest_add' or view.get('private_metadata') != installed:
                abort(403)
            link = view.get('state', {}).get('values', {}).get('track', {}).get('link', {}).get('value')
            uri = ui.track_uri(link or '')
            if not uri:
                return jsonify(response_action='errors', errors={'track': 'Enter a Spotify track link or track URI.'})
            if _first_delivery(db._r, 'submit:' + (view.get('id') or digest)):
                member = payload['user']
                gevent.spawn(_run_action, db, team, user, 'add ' + uri, installed, None, None,
                             member.get('username') or member.get('name'))
            return '', 200
        buttons = payload.get('actions') or []
        if payload.get('type') != 'block_actions' or len(buttons) != 1:
            abort(400)
        button = buttons[0]
        action_id = button.get('action_id', '')
        action = action_id.removeprefix('echonest_')
        if action_id in ('echonest_queue_previous', 'echonest_queue_next') and re.fullmatch(
                r'[1-9][0-9]{0,5}', button.get('value', '')):
            action = 'queue ' + button['value']
        elif action not in ui.BUTTONS or action_id != 'echonest_' + action:
            abort(400)
        skip_id = button.get('value') if action == 'skip' else None
        if action == 'skip' and (not isinstance(skip_id, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', skip_id)):
            abort(400)
        if _first_delivery(db._r, 'button:' + (trigger or digest)):
            member = payload['user']
            gevent.spawn(_run_action, db, team, user, action, installed, payload.get('response_url'), trigger,
                         member.get('username') or member.get('name'), skip_id=skip_id)
        return '', 200

    @bp.post('/events')
    def events():
        _verify()
        payload = request.get_json()
        if payload.get('type') == 'url_verification':
            return jsonify(challenge=payload.get('challenge'))
        if payload.get('api_app_id') != CONF.SLACK_APP_ID:
            abort(403)
        if payload.get('type') == 'event_callback':
            event = payload.get('event', {})
            team, user = payload.get('team_id', ''), event.get('user')
            db = get_db()
            if event.get('type') == 'app_uninstalled':
                if re.fullmatch('T[A-Z0-9]+', team) and isinstance(payload.get('event_time'), int):
                    Listeners(db._r).uninstall(team, payload['event_time'])
            elif (event.get('type') in ('member_joined_channel', 'member_left_channel') and _identity(team, user)
                  and event.get('channel_type') in ('C', 'G')):
                stamp = str(event.get('event_ts') or payload.get('event_time', ''))
                if re.fullmatch(r'\d{1,12}(?:\.\d{1,6})?', stamp):
                    slack_channels.membership(Listeners(db._r), team, user, event.get('channel'),
                                              float(stamp), event['type'] == 'member_joined_channel')
            elif event.get('type') == 'app_home_opened' and event.get('tab') == 'home' and _identity(team, user):
                if _first_delivery(db._r, 'event:' + payload['event_id']):
                    installed = db._r.hget(Listeners.team_key(team), 'installed')
                    gevent.spawn(_run_action, db, team, user, 'home', installed)
        return '', 200

    @bp.get('/spotify')
    def spotify():
        r = get_db()._r
        ticket = request.args.get('ticket', '')
        if not re.fullmatch('[A-Za-z0-9_-]{43}', ticket) or not r.exists(PREFIX + 'ticket:' + ticket):
            return _page('Link expired', 'Request another private link in Slack.', '/echonest connect', True)
        state = _state(r, 'spotify', ticket)
        return redirect('https://accounts.spotify.com/authorize?' + urlencode(dict(
            client_id=CONF.SPOTIFY_CLIENT_ID, response_type='code', state=state,
            redirect_uri=_spotify_redirect(), scope=SPOTIFY_SCOPES, show_dialog='true')))

    @bp.get('/spotify/callback')
    def spotify_callback():
        store = Listeners(get_db()._r)
        ticket = _consume(store.r, 'spotify')
        context = store.r.getdel(PREFIX + 'ticket:' + ticket)
        if context and request.args.get('code'):
            team, user, installed = json.loads(context)
            if store.read(team, user)[0] == installed:
                try:
                    grant = spotify_grant(dict(grant_type='authorization_code', code=request.args['code'],
                                               redirect_uri=_spotify_redirect()))
                    code = secrets.token_hex(6)
                    key = _pair_key(team, user, installed)

                    def finish(pipe):
                        if pipe.get(key) != ticket or pipe.hget(store.team_key(team), 'installed') != installed:
                            return False
                        pipe.multi()
                        pipe.setex(key, LINK_SECONDS, store.seal({'grant': grant, 'code': code}))
                        return True

                    if store.r.transaction(finish, key, store.team_key(team), value_from_callable=True):
                        return _page('Finish in Slack', 'Start music on your preferred Spotify device. Paste this private command '
                                     'in the same Slack workspace within five minutes to sync for up to four hours.',
                                     '/echonest listen ' + code)
                except PlaybackError:
                    pass
        return _page('Spotify connection incomplete', 'Request a fresh link in Slack.', '/echonest connect', True)

    return bp
