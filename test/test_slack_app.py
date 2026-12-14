"""Multi-workspace integration with real Flask routing, fake Redis and no external accounts."""
import hashlib
import hmac
import json
import re
import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import fakeredis
import pytest
import yaml
from cryptography.fernet import Fernet

import slack_playback as playback
import slack_channels as feed
from config import CONF

TRACK = dict(id='1', src='spotify', trackid='spotify:track:one', title='Song <@U1>', artist='Artist',
             pos=12, pos_ms=12345, duration_ms=180000, paused=False)


def response(status, **data):
    return Mock(status_code=status, headers={}, json=Mock(return_value=data))


def token(name='one'):
    return dict(access_token='access-' + name, refresh_token='refresh-' + name, expires_in=3600)


def device(uri='spotify:track:one', playing=True, position=12345, name='speaker'):
    return response(200, device=dict(id=name, is_active=True, is_restricted=False),
                    is_playing=playing, item={'uri': uri}, progress_ms=position)


@pytest.fixture
def bot(monkeypatch, tmp_path):
    monkeypatch.setenv('SKIP_SPOTIFY_PREFETCH', '1')
    monkeypatch.setattr('slack.notify_deploy', Mock())
    monkeypatch.setattr('redis.StrictRedis', Mock())
    monkeypatch.setattr(CONF, 'LOG_DIR', str(tmp_path))
    import app

    for key, value in dict(HOSTNAME='echone.st', SLACK_APP_ID='A1234', SLACK_CLIENT_ID='123.4',
                           SLACK_CLIENT_SECRET='fixture', SLACK_SIGNING_SECRET='test-signing-secret',
                           SLACK_TOKEN_KEY=Fernet.generate_key().decode(),
                           SPOTIFY_CLIENT_ID='client', SPOTIFY_CLIENT_SECRET='fixture').items():
        monkeypatch.setattr(CONF, key, value)
    db = Mock(_r=fakeredis.FakeRedis(decode_responses=True))
    db.get_now_playing.return_value = TRACK
    db.get_queued.return_value = []
    monkeypatch.setattr(app, 'd', db)
    monkeypatch.setattr(app, 'VALID_HOSTS', ('echone.st',))
    monkeypatch.setitem(app.app.config, 'TESTING', True)
    monkeypatch.setitem(app.app.config, 'SECRET_KEY', 'isolated-test-key')
    monkeypatch.setattr('requests.post', Mock(side_effect=AssertionError('Unexpected token call')))
    monkeypatch.setattr('requests.request', Mock(side_effect=AssertionError('Unexpected playback call')))
    return Bot(app.app.test_client(), playback.Listeners(db._r))


class Bot:
    def __init__(self, client, store):
        self.client = client
        self.store = store
        self.sequence = 0

    def get(self, url):
        return self.client.get(url, base_url='https://echone.st')

    def post(self, payload, events=False, age=0, bad=False, path='/slack/commands'):
        body = (json.dumps(payload) if events else urlencode(payload)).encode()
        timestamp = str(int(time.time()) - age)
        signature = hmac.new(CONF.SLACK_SIGNING_SECRET.encode(), b'v0:' + timestamp.encode() + b':' + body,
                             hashlib.sha256).hexdigest()
        return self.client.post('/slack/events' if events else path, data=body,
                                base_url='https://echone.st',
                                content_type='application/json' if events else 'application/x-www-form-urlencoded',
                                headers={'X-Slack-Request-Timestamp': timestamp,
                                         'X-Slack-Signature': 'bad' if bad else 'v0=' + signature})

    def command(self, text, team='T1', user='U1', **options):
        self.sequence += 1
        return self.post(dict(api_app_id=CONF.SLACK_APP_ID, command='/echonest', team_id=team,
                              user_id=user, text=text, trigger_id=str(self.sequence)), **options)

    def activate(self, team='T1', user='U1'):
        self.store.install(team)
        grant = dict(token(user), expires_at=time.time() + 3600)
        self.store.save(team + ':' + user, self.store.read(team, user), {'grant': grant})
        assert 'Joining' in self.command('listen', team, user).json['text']

    def tick(self, song=TRACK, member='T1:U1'):
        playback.sync_member(self.store, member, song, time.monotonic())
        return self.store.open(self.store.read(*member.split(':'))[1])


def test_install_and_manifest(bot, monkeypatch):
    import requests
    with open('slack-manifest.yaml') as stream:
        manifest = yaml.safe_load(stream)
    assert set(manifest['oauth_config']['scopes']['bot']) == set(feed.SCOPES)
    assert manifest['features']['slash_commands'][0]['url'] == 'https://echone.st/slack/commands'
    assert set(manifest['settings']['event_subscriptions']['bot_events']) == {
        'app_uninstalled', 'app_home_opened', 'member_joined_channel', 'member_left_channel'}
    assert manifest['settings']['interactivity']['request_url'] == 'https://echone.st/slack/actions'
    assert manifest['features']['app_home']['home_tab_enabled']
    assert b'Add to Slack' in bot.get('/slack').data
    assert bot.get('/').location.endswith('/login/')
    start = bot.get('/slack/install')
    params = parse_qs(urlsplit(start.location).query)
    assert set(params['scope'][0].split(',')) == set(feed.SCOPES)
    assert params['redirect_uri'] == manifest['oauth_config']['redirect_urls']
    callback = '/slack/oauth/callback?code=secret&state='
    assert bot.get(callback + 'wrong').status_code == 400
    callback += params['state'][0]
    exchange = Mock(return_value=response(200, ok=True, scope=','.join(feed.SCOPES), app_id='A1234',
                                          team={'id': 'T1'}, bot_user_id='UBOT', access_token='unused-slack-token'))
    monkeypatch.setattr(requests, 'post', exchange)
    assert b'is installed' in bot.get(callback).data
    assert bot.get(callback).status_code == 400
    exchange.assert_called_once()
    assert 'unused-slack-token' not in str(bot.store.r.hgetall(bot.store.team_key('T1')))
    assert bot.store.open(bot.store.r.hget(bot.store.team_key('T1'), 'bot_token')) == 'unused-slack-token'
    assert 'Install' in bot.command('now', team='T2').json['text']
    now = bot.command('now').json
    assert now['response_type'] == 'ephemeral'
    assert now['blocks'][0]['text']['type'] == 'plain_text'
    assert 'Song <@U1>' in now['blocks'][0]['text']['text']
    monkeypatch.setattr(CONF, 'SLACK_SIGNING_SECRET', None)
    assert bot.get('/slack/install').status_code == 404


def test_channel_invites_isolate_workspaces_and_announce_once(bot, monkeypatch):
    store = bot.store
    store.install('T1', 'token-1', 'UBOT1')
    store.install('T2', 'token-2', 'UBOT2')
    def old_install(token, method, **params):
        if method == 'files.getUploadURLExternal':
            raise feed.SlackError('missing_scope')
        return {'channels': []}
    api = Mock(side_effect=old_install)
    monkeypatch.setattr(feed, '_api', api)
    feed.dispatch_team(store, 'T1')
    feed.dispatch_team(store, 'T2')
    api.reset_mock()
    baseline = time.time()

    def member(team, user, channel, joined, offset):
        kind = 'member_joined_channel' if joined else 'member_left_channel'
        body = dict(type='event_callback', team_id=team, api_app_id=CONF.SLACK_APP_ID,
                    event=dict(type=kind, user=user, channel=channel, channel_type=channel[0],
                               event_ts=f'{baseline + offset:.6f}'))
        return bot.post(body, events=True)

    member('T1', 'UOTHER', 'COTHER', True, 0)
    member('T1', 'UBOT1', 'C1', True, 0)
    member('T2', 'UBOT2', 'G2', True, 0)
    for kind in ['playing', 'added', 'removed', 'moved', 'cleared', 'horn']:
        feed.enqueue(store.r, 'other', kind, TRACK)
        feed.enqueue(store.r, 'main', kind, TRACK, {'horn': 'airhorn', 'moved': '2'}.get(kind, ''),
                     actor='river@example.com')
    for _ in range(8):
        feed.dispatch_team(store, 'T1')
        feed.dispatch_team(store, 'T2')
    calls = [c for c in api.call_args_list if c.args[1] == 'chat.postMessage']
    assert len(calls) == 12
    assert {(c.args[0], c.kwargs['channel']) for c in calls} == {('token-1', 'C1'), ('token-2', 'G2')}
    assert len({c.kwargs['client_msg_id'] for c in calls}) == 12
    assert all(c.args[1] == 'chat.postMessage' and '<@U1>' not in c.kwargs['text'] for c in calls)
    assert calls[0].kwargs['blocks'] == [dict(type='context', elements=[
        dict(type='plain_text', text='Now playing · Song <@U1> — Artist')])]
    assert calls[2].kwargs['blocks'] == [dict(type='context', elements=[
        dict(type='plain_text', text='Queued by Bender · Song <@U1> — Artist')])]
    assert [c.kwargs['blocks'][0]['text']['text'] for c in calls[4:-2:2]] == [
        'Removed from the queue', 'Queue reordered · now #2',
        'Queue cleared']
    for c in calls[-2:]:
        assert c.kwargs['text'] == '📯 river sounded an airhorn. <https://echone.st/static/audio/airhorn.mp3|Play airhorn>'
        assert TRACK['artist'] not in str(c)
    for kind in ('skip', 'pause', 'resume'):
        feed.enqueue(store.r, 'other', kind, TRACK, actor='private')
        feed.enqueue(store.r, 'main', kind, TRACK if kind == 'skip' else None, actor='river@example.com')
    for _ in range(4):
        for team in ('T1', 'T2'):
            feed.dispatch_team(store, team)
    controls = api.call_args_list[-6:]
    assert [c.kwargs['text'] for c in controls[::2]] == [
        '⏭️ river skipped Song &lt;@U1&gt; by Artist', '⏸️ river paused playback.', '▶️ river unpaused playback.']
    assert [c.kwargs['channel'] for c in controls] == ['C1', 'G2'] * 3
    spans = controls[0].kwargs['blocks'][0]['elements'][0]['elements']
    assert [(span['text'], span.get('style')) for span in spans] == [
        ('⏭️ river skipped ', None), (TRACK['title'], {'bold': True}), (' by ', None), (TRACK['artist'], {'bold': True})]
    member('T1', 'UBOT1', 'C1', False, 2)
    member('T1', 'UBOT1', 'C1', True, 1)
    store.uninstall('T2', int(time.time()) + 2)
    feed.enqueue(store.r, 'main', 'added', TRACK)
    feed.dispatch_team(store, 'T1')
    feed.dispatch_team(store, 'T2')
    assert api.call_count == 20


def test_now_playing_announcement_keeps_art_and_text_in_one_row(bot, monkeypatch):
    import slack

    art = 'https://example.org/cover.jpg'
    event = dict(kind='playing', track='One\nMore — Artist', art=art, detail='')
    image = dict(type='image', image_url=art, alt_text='Album cover')
    label = 'Now playing · One More — Artist'
    message = feed._message(event)
    assert message['blocks'] == [dict(type='context', elements=[image, dict(type='plain_text', text=label)])]
    assert message['text'] == label
    assert feed._message(dict(event, art='invalid'))['blocks'][0]['elements'] == [dict(type='plain_text', text=label)]

    send = Mock()
    monkeypatch.setattr(slack, '_get_url', lambda: True)
    monkeypatch.setattr(slack, 'post', send)
    slack.notify_now_playing(dict(TRACK, title='One\nMore', user='DJ', big_img=art))
    text = 'Now playing · <https://open.spotify.com/track/one|One More> — Artist · added by DJ'
    row = dict(type='context', elements=[image, dict(type='mrkdwn', text=text, verbatim=True)])
    send.assert_called_once_with(label + ' · added by DJ', blocks=[row], unfurl_links=False, unfurl_media=False)


@pytest.mark.parametrize('account, display, credit', [
    ('listener@example.com', None, 'listener'),
    ('the@echonest.com', None, 'Bender'),
    ('slack-abc@slack.invalid', 'DJ\nRiver', 'DJ River'),
    ('slack-abc@slack.invalid', None, 'Bender'),
])
def test_queue_add_credits_and_cover(bot, monkeypatch, account, display, credit):
    from db import DB

    db = DB(init_history_to_redis=False, redis_client=bot.store.r)
    art = 'https://example.org/small.jpg'
    monkeypatch.setattr(db, 'get_spotify_song', lambda uri, scrobble: dict(TRACK, img=art))
    monkeypatch.setattr(db, '_score_track', lambda *args: 100)
    db.add_spotify_song(account, TRACK['trackid'], scrobble=False, queued_by=display)
    [(event_id, event)] = bot.store.r.xrange(feed.STREAM)
    assert account not in str(event)
    expected = f'Queued by {credit} · Song <@U1> — Artist'
    assert feed._message(event)['blocks'] == [dict(type='context', elements=[
        dict(type='image', image_url=art, alt_text='Album cover'), dict(type='plain_text', text=expected)])]
    assert feed._message(dict(event, detail=''))['text'].startswith('Queued by Bender · ')


def test_horn_upload_retries_same_file_in_invited_channel(bot, monkeypatch):
    post = Mock()
    ticket = dict(ok=True, upload_url='https://files.slack.com/upload/v1/test', file_id='F123')
    audio = feed.airhorn_audio('david%20lee%20roth')
    def handle(url, **params):
        if url.endswith('getUploadURLExternal'):
            assert params['data'] == dict(filename=audio.name, length=audio.stat().st_size)
            assert params['headers']['Authorization'] == 'Bearer token'
            return response(200, **ticket)
        if url == ticket['upload_url']:
            assert 'Authorization' not in params['headers'] and not params['allow_redirects']
            assert params['data'].read() == audio.read_bytes()
            return response(200)
        assert url.endswith('files.completeUploadExternal')
        assert params['json'] == dict(channel_id='G1', files=[{'id': 'F123', 'title': audio.name}],
                                      initial_comment='📯 DJ River sounded an airhorn. <https://echone.st/static/audio/'
                                                      'david%20lee%20roth.wav|Play david lee roth>')
        if post.call_count == 3:
            raise feed.requests.Timeout()
        return response(200, ok=True)
    post.side_effect = handle
    monkeypatch.setattr(feed.requests, 'post', post)
    event = dict(kind='horn', detail='david%20lee%20roth', track='Old buffered track', art='', actor='DJ River')
    with pytest.raises(feed.SlackError, match='unavailable'):
        feed._post_event(bot.store, 'token', 'G1', 'event1', event)
    feed._post_event(bot.store, 'token', 'G1', 'event1', event)
    assert post.call_count == 4


def test_horn_links_only_use_catalog_files(bot, monkeypatch):
    import slack
    for name in ['../../config', 'https://outside.example/clip.mp3', '<!channel>', '%2e%2e%2fslack']:
        assert feed._message(dict(kind='horn', detail=name, track='private', art=''))['text'] == '📯 Someone sounded an airhorn.'
    assert feed.airhorn_audio(None).name == 'airhorn.mp3'
    monkeypatch.setattr(slack, '_get_url', lambda: True)
    send = Mock()
    monkeypatch.setattr(slack, 'post', send)
    slack.notify_airhorn('DJ', 'Freddie')
    send.assert_called_once_with('📯 DJ sounded an airhorn. <https://echone.st/static/audio/Freddie.mp3|Play Freddie>')


def test_channel_upgrade_discovers_only_memberships_and_honors_rate_limits(bot, monkeypatch):
    store = bot.store
    store.install('T1', 'token', 'UBOT')
    api = Mock(side_effect=[
        {'channels': [{'id': 'C1'}, {'id': 'GDM', 'is_mpim': True}], 'response_metadata': {'next_cursor': 'next'}},
        {'channels': [{'id': 'G2'}, {'id': 'COLD', 'is_archived': True}]},
    ])
    monkeypatch.setattr(feed, '_api', api)
    feed.dispatch_team(store, 'T1')
    key = store.team_key('T1')
    assert set(store.r.hkeys(key + ':channels')) == {'C1', 'G2'}
    assert api.call_args.kwargs['cursor'] == 'next'
    feed.enqueue(store.r, 'main', 'horn', TRACK)
    prior = store.r.hgetall(key + ':channels')
    api.side_effect = feed.SlackError('ratelimited', 40)
    feed.dispatch_team(store, 'T1')
    assert 39 <= store.r.ttl(key + ':feed-cooldown') <= 40
    assert store.r.hgetall(key + ':channels') == prior
    feed.dispatch_team(store, 'T1')
    assert api.call_count == 3


def test_main_nest_emits_channel_events_from_room_operations(bot, monkeypatch):
    from db import DB

    db = DB(init_history_to_redis=False, redis_client=bot.store.r)
    monkeypatch.setattr(db, '_score_track', lambda user, first, song: int(song['id']) * 100)
    monkeypatch.setattr('slack.notify_now_playing', Mock())
    monkeypatch.setattr('slack.notify_airhorn', Mock())
    ids = [db._add_song('the@echonest.com', dict(TRACK, duration=180, title=title), False)
           for title in ('First', 'Second', 'Third')]
    db.vote('listener@example.com', ids[1], True)
    assert db.pop_next()['id'] == ids[1]
    db.airhorn('listener@example.com', name='airhorn')
    db.kill_song(ids[0], 'listener@example.com')
    db.kill_song(ids[0], 'listener@example.com')
    db.nuke_queue('listener@example.com')
    db.nuke_queue('listener@example.com')
    events = [event for _, event in bot.store.r.xrange(feed.STREAM)]
    assert [event['kind'] for event in events] == ['added', 'added', 'added', 'moved', 'playing', 'horn',
                                                  'removed', 'cleared']
    assert events[3]['detail'] == '1' and events[5]['detail'] == 'airhorn'
    assert events[5]['track'] == events[5]['art'] == '' and events[5]['actor'] == 'listener'
    assert all('example.com' not in str(event) for event in events)


def test_signed_requests_and_replay(bot):
    bot.store.install('T1')
    assert bot.command('now', bad=True).status_code == 401
    assert bot.command('now', age=301).status_code == 401
    assert bot.command('now', age=-301).status_code == 401
    assert bot.command('now', team='T1:U2').status_code == 403
    assert bot.post({'api_app_id': 'WRONG'}).status_code == 403
    assert bot.post({'type': 'url_verification', 'challenge': 'check'}, events=True).json == {'challenge': 'check'}
    form = dict(api_app_id='A1234', command='/echonest', team_id='T1', user_id='U1', text='help')
    assert bot.post(form).json['response_type'] == 'ephemeral'
    assert bot.post(form).data == b''


def test_spotify_pairing_is_private_single_use_and_scoped(bot, monkeypatch):
    bot.store.install('T1')
    bot.store.install('T2')
    reply = bot.command('listen').json
    assert reply['response_type'] == 'ephemeral'
    link = re.search(r'<(https://[^|]+)', reply['text'])[1]
    result = bot.get(link)
    assert result.headers['Cache-Control'] == 'no-store'
    assert result.location.startswith('https://accounts.spotify.com/authorize?')
    params = parse_qs(urlsplit(result.location).query)
    assert params['scope'] == [playback.SPOTIFY_SCOPES]
    assert params['redirect_uri'] == ['https://echone.st/authentication/spotify_callback']
    callback = '/slack/spotify/callback?code=fixture&state='
    assert bot.get(callback + 'wrong').status_code == 400
    monkeypatch.setattr('requests.post', Mock(return_value=response(200, **token())))
    forward = bot.get('/authentication/spotify_callback?code=fixture&state=' + params['state'][0])
    assert forward.location.startswith('/slack/spotify/callback?')
    callback = forward.location
    page = bot.get(callback)
    code = re.search(r'/echonest listen ([a-f0-9]{12})', page.text)[1]
    assert 'access-one' not in page.text and 'refresh-one' not in page.text
    assert bot.get(callback).status_code == 400
    assert bot.get(link).status_code == 400
    assert not bot.store.r.smembers(playback.ACTIVE)
    command = 'listen ' + code
    assert 'invalid' in bot.command(command, team='T2').json['text']
    assert 'invalid' in bot.command(command, user='U2').json['text']
    assert 'Joining' in bot.command(command).json['text']
    assert 'invalid' in bot.command(command).json['text']
    assert bot.store.r.smembers(playback.ACTIVE) == {'T1:U1'}
    record = bot.store.read('T1', 'U1')[1]
    assert 'access-one' not in record and 'refresh-one' not in record
    assert bot.store.open(record)['grant']['access_token'] == 'access-one'
    assert 'Stopped' in bot.command('stop').json['text']
    assert not bot.store.r.smembers(playback.ACTIVE)
    assert 'Joining' in bot.command('listen').json['text']
    assert 'Disconnected' in bot.command('disconnect').json['text']
    assert not bot.store.read('T1', 'U1')[1]
    assert not bot.store.r.smembers(playback.ACTIVE)


def test_uninstall_only_removes_its_workspace(bot):
    bot.activate()
    bot.activate('T2')
    body = dict(type='event_callback', event={'type': 'app_uninstalled'}, api_app_id='A1234',
                team_id='T1', event_time=int(time.time()))
    assert bot.post(body, events=True, bad=True).status_code == 401
    assert bot.store.read('T1', 'U1')[1]
    assert bot.post(body, events=True).status_code == 200
    assert bot.store.read('T1', 'U1') == [None, None]
    assert bot.store.r.smembers(playback.ACTIVE) == {'T2:U1'}
    bot.activate()
    body['event_time'] -= 10
    bot.post(body, events=True)
    assert bot.store.read('T1', 'U1')[1]


def test_disconnect_cancels_an_unfinished_link(bot, monkeypatch):
    bot.store.install('T1')
    link = re.search(r'<(https://[^|]+)', bot.command('connect').json['text'])[1]
    state = parse_qs(urlsplit(bot.get(link).location).query)['state'][0]
    monkeypatch.setattr('requests.post', Mock(return_value=response(200, **token())))
    bot.command('disconnect')
    assert bot.get('/slack/spotify/callback?code=fixture&state=' + state).status_code == 400
    assert not bot.store.r.smembers(playback.ACTIVE)
    assert bot.store.read('T1', 'U1')[1] is None


def test_device_follows_transitions_and_skips_duplicate_ticks(bot, monkeypatch):
    bot.activate()
    api = Mock(side_effect=[device(), response(204), device(), response(204),
                            device(playing=False), response(204), device(uri='spotify:track:autoplay'), response(204)])
    monkeypatch.setattr('requests.request', api)
    assert 'Following' in bot.tick()['status']
    call = api.call_args.kwargs
    assert call['params'] == {'device_id': 'speaker'}
    assert call['json']['uris'] == [TRACK['trackid']]
    assert 12345 <= call['json']['position_ms'] < 12445
    bot.tick()
    assert api.call_count == 2
    bot.tick(dict(TRACK, paused=True))
    assert api.call_args.args[1].endswith('/pause')
    bot.tick(dict(TRACK, paused=True))
    assert api.call_count == 4
    bot.tick()
    assert api.call_args.args[1].endswith('/play')
    bot.tick(dict(TRACK, id='2', trackid='spotify:track:next', pos_ms=0))
    assert api.call_args.kwargs['json']['uris'] == ['spotify:track:next']
    assert all(call.kwargs['params']['device_id'] == 'speaker'
               for call in api.call_args_list if call.args[0] == 'PUT')


@pytest.mark.parametrize('status', [204, 401, 403, 503])
def test_unavailable_player_stops_without_blind_commands(bot, monkeypatch, status):
    bot.activate()
    api = Mock(return_value=response(status))
    monkeypatch.setattr('requests.request', api)
    assert not bot.tick().get('until')
    assert not bot.store.r.smembers(playback.ACTIVE)
    api.assert_called_once()


def test_stop_while_spotify_is_responding_wins(bot, monkeypatch):
    bot.activate()

    def delayed(*args, **kwargs):
        bot.command('stop')
        return device()

    api = Mock(side_effect=delayed)
    monkeypatch.setattr('requests.request', api)
    bot.tick()
    api.assert_called_once()
    assert not bot.store.r.smembers(playback.ACTIVE)
    assert 'Sync is off' in bot.command('now').json['blocks'][0]['text']['text']


def test_expiry_refresh_drift_and_manual_takeover(bot, monkeypatch):
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    monkeypatch.setattr(playback, 'time', clock)
    bot.activate()
    previous = bot.store.read('T1', 'U1')
    data = bot.store.open(previous[1])
    data['grant']['expires_at'] = 0
    bot.store.save('T1:U1', previous, data)
    exchange = Mock(return_value=response(200, access_token='new-token', expires_in=3600))
    monkeypatch.setattr('requests.post', exchange)
    api = Mock(side_effect=[device(), response(204), device(position=800), response(204),
                            device(name='somewhere-else')])
    monkeypatch.setattr('requests.request', api)
    assert bot.tick()['grant']['refresh_token'] == 'refresh-U1'
    exchange.assert_called_once()
    assert api.call_args.kwargs['headers']['Authorization'] == 'Bearer new-token'
    for _ in range(2):
        clock.time.return_value += 1
        bot.tick()
        if api.call_count == 4:
            assert api.call_args.args[1].endswith('/seek')
    assert api.call_count == 5
    assert not bot.store.r.smembers(playback.ACTIVE)


def test_join_corrects_drift_on_next_second_without_repeating_seek(bot, monkeypatch):
    bot.activate()
    clock = Mock(wraps=time)
    clock.time.return_value = int(time.time()) + 0.25
    monkeypatch.setattr(playback, 'time', clock)
    api = Mock(side_effect=[device(uri='previous'), response(204), device(position=0), response(204),
                            device(position=0), device(position=12345), device(position=None)])
    monkeypatch.setattr('requests.request', api)
    bot.tick()
    assert api.call_args.args[1].endswith('/play')
    assert 12345 <= api.call_args.kwargs['json']['position_ms'] < 12445
    for elapsed in (0.5, 0.5, 1, 1, 1):
        clock.time.return_value += elapsed
        bot.tick()
    assert [c.args[1].split('/')[-1] for c in api.call_args_list] == [
        'player', 'play', 'player', 'seek', 'player', 'player', 'player']
    assert 12345 <= api.call_args_list[3].kwargs['params']['position_ms'] < 12445


def test_stale_device_state_after_play_does_not_end_session(bot, monkeypatch):
    bot.activate()
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    monkeypatch.setattr(playback, 'time', clock)
    api = Mock(side_effect=[device(uri='previous'), response(204), device(uri='previous', playing=False),
                            device()])
    monkeypatch.setattr('requests.request', api)
    for _ in range(3):
        assert bot.tick().get('until')
        clock.time.return_value += 1
    assert api.call_count == 4


@pytest.mark.parametrize('reason', [None, 'QUOTA_EXCEEDED'])
def test_spotify_cooldown_applies_to_other_listeners_and_track_changes(bot, monkeypatch, reason):
    bot.activate()
    bot.activate('T2')
    limited = response(429, error={'reason': reason})
    limited.headers = {'Retry-After': '47'}
    api = Mock(side_effect=[limited, device(), response(204)])
    monkeypatch.setattr('requests.request', api)
    assert bool(bot.tick().get('until')) == (reason is None)
    assert 46 <= bot.store.r.ttl(playback.RATE_LIMIT) <= 47
    bot.tick(dict(TRACK, id='2'), member='T2:U1')
    api.assert_called_once()
    bot.store.r.delete(playback.RATE_LIMIT)
    assert 'Following' in bot.tick(member='T1:U1' if reason is None else 'T2:U1')['status']


@pytest.fixture
def slack_controls(bot, monkeypatch):
    import app
    import slack_app
    bot.store.install('T1', 'fixture-bot')
    monkeypatch.setattr(slack_app.gevent, 'spawn', lambda fn, *args, **kwargs: fn(*args, **kwargs))
    send = Mock(return_value=True)
    monkeypatch.setattr(slack_app.ui, 'deliver', send)
    return app.d, send


def press(bot, action, trigger='press-1', **payload):
    body = dict(api_app_id=CONF.SLACK_APP_ID, type='block_actions', team={'id': 'T1'},
                user={'id': 'U1'}, trigger_id=trigger, actions=[dict(action_id='echonest_' + action)])
    body.update(payload)
    return bot.post({'payload': json.dumps(body)}, path='/slack/actions')


def test_now_art_and_home_buttons(bot, slack_controls):
    db, send = slack_controls
    db.get_now_playing.return_value = dict(TRACK, big_img='http://unused', img='https://i.scdn.co/image/cover')
    db.get_queued.return_value = [dict(title=f'Song {i}', artist='Artist') for i in range(1, 13)]
    card = bot.command('now').json
    assert card['blocks'][0]['accessory']['image_url'] == 'https://i.scdn.co/image/cover'
    assert card['blocks'][0]['text']['type'] == 'plain_text'
    event = dict(type='event_callback', event_id='Ev1', team_id='T1', api_app_id=CONF.SLACK_APP_ID,
                 event=dict(type='app_home_opened', tab='home', user='U1'))
    bot.post(event, events=True)
    url, payload, token_value = send.call_args.args
    assert (url, token_value) == ('https://slack.com/api/views.publish', 'fixture-bot')
    assert payload['user_id'] == 'U1' and payload['view']['type'] == 'home'
    overview = payload['view']['blocks']
    assert overview[0] == dict(type='header', text=dict(type='plain_text', text='Now Playing'))
    assert overview[1]['accessory'] == card['blocks'][0]['accessory']
    assert overview[1]['text']['type'] == 'plain_text' and TRACK['title'] in overview[1]['text']['text']
    assert [row['elements'][0]['text'] for row in overview[4]['elements']] == [
        f'{i}. Song {i} — Artist' for i in range(1, 11)]
    db.get_queued.assert_called_once_with(include_preview=False, limit=10)
    bot.post(event, events=True)
    send.assert_called_once()
    assert press(bot, 'now').status_code == 200
    assert send.call_args.args[1]['view']['blocks'] == overview
    db.get_now_playing.return_value = {}
    db.get_queued.return_value = []
    press(bot, 'now', trigger='refresh-empty')
    empty = send.call_args.args[1]['view']['blocks']
    assert 'waiting for a song' in empty[1]['text']['text'] and 'accessory' not in empty[1]
    assert 'queue is empty' in empty[4]['text']['text']
    assert 'accessory' not in bot.command('now').json['blocks'][0]


def test_shared_playback_controls(bot, slack_controls, monkeypatch):
    import app
    from db import DB

    _, sends = slack_controls
    db = DB(init_history_to_redis=False, redis_client=bot.store.r)
    monkeypatch.setattr(app, 'd', db)
    alerts = {kind: Mock() for kind in ('pause', 'unpause', 'skip')}
    for kind, mock in alerts.items():
        monkeypatch.setattr('slack.notify_' + kind, mock)
    monkeypatch.setattr('slack.notify_now_playing', Mock())
    monkeypatch.setattr(db, 'get_queued', lambda **kwargs: [])
    assert 'Install EchoNest' in bot.command('pause', team='T2').json['text']
    assert 'no current track' in bot.command('skip').json['text']
    def start(play_id):
        db.set_song_in_queue(play_id, dict(TRACK, id=play_id, duration=180, user='dj'))
        db._r.zadd(db._key('MISC|priority-queue'), {play_id: 1})
        assert db.pop_next()['id'] == play_id

    def buttons(blocks):
        return {b['action_id']: b for row in blocks if row['type'] == 'actions' for b in row['elements']}

    start('1')
    original = buttons(bot.command('now').json['blocks'])
    skip = original['echonest_skip']
    assert skip['value'] == '1' and TRACK['title'] in skip['confirm']['text']['text']
    assert 'echonest_pause' in original and 'echonest_resume' not in original
    assert press(bot, 'pause', user=dict(id='U1', username='DJ River')).status_code == 200
    home = buttons(sends.call_args.args[1]['view']['blocks'])
    assert 'echonest_resume' in home and 'echonest_pause' not in home
    assert db.get_now_playing()['paused'] and 'already paused' in bot.command('pause').json['text']
    assert press(bot, 'pause').status_code == 200
    alerts['pause'].assert_called_once()
    # A stale Skip button must not advance the next song, even if its Spotify URI is identical.
    start('2')
    assert press(bot, 'skip', 'old', actions=[skip]).status_code == 200
    assert not db._r.exists(db._key('MISC|force-jump'))
    assert 'track changed' in str(sends.call_args.args[1]['view'])
    assert press(bot, 'skip', 'bad-value').status_code == 400
    assert press(bot, 'resume', 'resume-1', response_url='https://hooks.slack.com/actions/T1/test').status_code == 200
    assert sends.call_args.args[1]['replace_original']
    assert not db.get_now_playing()['paused']
    assert 'already running' in bot.command('unpause').json['text']
    alerts['unpause'].assert_called_once()
    slash_skip = dict(api_app_id=CONF.SLACK_APP_ID, command='/echonest', team_id='T1', user_id='U1',
                      user_name='River', text='skip', trigger_id='skip-current')
    assert 'Skipping' in bot.post(slash_skip).json['text']
    assert db._r.get(db._key('MISC|force-jump')) == 'track:2'
    assert 'already ending' in bot.command('skip').json['text']
    alerts['skip'].assert_called_once()
    db._clear_now_playing_state()
    assert not db._r.exists(db._key('MISC|force-jump'))
    start('3')
    skip = buttons(bot.command('now').json['blocks'])['echonest_skip']
    def advance(_seconds):
        assert db._r.get(db._key('MISC|force-jump')) == 'track:3'
        db._clear_now_playing_state()
        start('4')
    monkeypatch.setattr('slack_app.gevent.sleep', advance)
    assert press(bot, 'skip', 'skip-3', actions=[skip]).status_code == 200
    assert buttons(sends.call_args.args[1]['view']['blocks'])['echonest_skip']['value'] == '4'
    assert press(bot, 'skip', 'skip-3', actions=[skip]).status_code == 200
    assert alerts['skip'].call_count == 2 and not db._r.exists(db._key('MISC|force-jump'))
    events = [e for _, e in db._r.xrange(feed.STREAM) if e['kind'] in ('skip', 'pause', 'resume')]
    assert [(e['kind'], e['actor']) for e in events] == [
        ('pause', 'DJ River'), ('resume', 'A Slack member'), ('skip', 'River'), ('skip', 'A Slack member')]


def test_queue_buttons_and_pages(bot, slack_controls):
    db, send = slack_controls
    db.get_queued.return_value = [dict(title=f'Song {i}', artist='Artist') for i in range(1, 13)]
    page = bot.command('queue').json
    db.get_queued.assert_called_once_with(include_preview=False)
    assert page['blocks'][1]['elements'][-1]['elements'][0]['text'] == '10. Song 10 — Artist'
    next_button = page['blocks'][3]['elements'][0]
    assert press(bot, 'queue_next', actions=[next_button]).status_code == 200
    assert send.call_args.args[1]['view']['blocks'] == bot.command('queue 2').json['blocks']
    assert '11. Song 11' in bot.command('queue 2').json['blocks'][1]['elements'][0]['elements'][0]['text']
    db.get_queued.return_value = []
    assert 'empty' in bot.command('queue').json['blocks'][1]['text']['text']


def test_queue_times_follow_playback_clock_across_pages_and_home(bot, slack_controls):
    db, send = slack_controls
    db.get_now_playing.return_value = dict(TRACK, server_ms=1704067170000, duration_ms=80000, pos_ms=50000)
    db.get_queued.return_value = [dict(title='Song <@U1>', duration_ms='60500') for _ in range(10)]
    db.get_queued.return_value += [dict(title='Legacy', duration='120'), dict(title='Last')]
    press(bot, 'now')
    home_rows = send.call_args.args[1]['view']['blocks'][4]['elements']
    assert home_rows[0]['elements'][0] == dict(type='text', text='1. Song <@U1> — Unknown artist')
    assert home_rows[0]['elements'][1:] == [
        dict(type='text', text='  ·  '),
        dict(type='date', timestamp=1704067200, format='{time}', fallback='00:00 UTC')]
    page = bot.command('queue 2').json['blocks'][1]['elements']
    assert [row['elements'][-1]['timestamp'] for row in page] == [1704067805, 1704067925]
    db.get_queued.return_value[2]['duration_ms'] = ''
    assert all(len(row['elements']) == 1 for row in bot.command('queue 2').json['blocks'][1]['elements'])
    db.get_now_playing.return_value['paused'] = True
    paused = bot.command('queue').json['blocks'][1]['elements']
    assert all(e['type'] != 'date' for row in paused for e in row['elements'])
    assert 'resumes' in paused[-1]['elements'][0]['text']


def test_add_modal_validates_and_enqueues_once(bot, slack_controls):
    db, send = slack_controls
    assert press(bot, 'add').status_code == 200
    url, args, token_value = send.call_args.args
    assert url.endswith('/views.open') and token_value == 'fixture-bot'
    modal = args['view']
    modal.update(id='V1', state={'values': {'track': {'link': {'value': 'https://other.example/track/no'}}}})
    payload = dict(type='view_submission', view=modal, user={'id': 'U1', 'username': 'River'})
    assert press(bot, 'add', **payload).json['response_action'] == 'errors'
    db.add_spotify_song.assert_not_called()
    track_id = 'A' * 22
    modal['state']['values']['track']['link']['value'] = f'https://open.spotify.com/intl-de/track/{track_id}?si=x'
    assert press(bot, 'add', **payload).status_code == 200
    assert press(bot, 'add', **payload).status_code == 200
    db.add_spotify_song.assert_called_once()
    who, uri = db.add_spotify_song.call_args.args
    assert db.add_spotify_song.call_args.kwargs == {'queued_by': 'River'}
    assert uri == 'spotify:track:' + track_id and who.endswith('@slack.invalid')
    overview = send.call_args.args[1]['view']['blocks']
    assert overview[0]['text']['text'] == 'Now Playing'
    assert 'Added your track' in overview[2]['text']['text']
    assert press(bot, 'add', team={'id': 'T2'}).status_code == 403


def test_slash_add_direct_reply_and_retry(bot, slack_controls):
    db, send = slack_controls
    uri = 'spotify:track:' + 'Z' * 22
    form = dict(command='/echonest', api_app_id=CONF.SLACK_APP_ID, trigger_id='unique', user_id='U1',
                team_id='T1', user_name='River', text='add ' + uri, response_url='https://hooks.slack.com/commands/T1/abc')
    assert bot.post(form, bad=True).status_code == 401
    assert bot.post(form).status_code == 200
    assert bot.post(form).status_code == 200
    db.add_spotify_song.assert_called_once()
    assert db.add_spotify_song.call_args.kwargs == {'queued_by': 'River'}
    assert send.call_args.args[0] == form['response_url']
    assert send.call_args.args[1]['response_type'] == 'ephemeral'
    assert 'Spotify track link' in bot.command('add https://example.com').json['text']
