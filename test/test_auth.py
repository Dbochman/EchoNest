"""
Tests for authentication behavior.
"""
import json
import os
import sys
import time
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest
import requests
from spotipy.exceptions import SpotifyOauthError
from spotipy.oauth2 import SpotifyOAuth

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestAuthGate:
    """Test authentication behavior."""

    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        """Exercise the real auth routes without external services or user caches."""
        from config import CONF

        monkeypatch.setenv('SKIP_SPOTIFY_PREFETCH', '1')
        monkeypatch.setattr(CONF, 'LOG_DIR', str(tmp_path))
        monkeypatch.setattr(CONF, 'OAUTH_CACHE_PATH', str(tmp_path))
        monkeypatch.setattr(CONF, 'SPOTIFY_CLIENT_ID', 'test-client')
        monkeypatch.setattr(CONF, 'SPOTIFY_CLIENT_SECRET', 'test-secret')
        monkeypatch.setattr('slack.notify_deploy', Mock())
        monkeypatch.setattr('redis.StrictRedis', Mock())
        import app as app_module

        monkeypatch.setitem(app_module.app.config, 'TESTING', True)
        monkeypatch.setitem(app_module.app.config, 'SECRET_KEY', 'test-key')
        monkeypatch.setattr(CONF, 'HOSTNAME', '')
        monkeypatch.setattr(CONF, 'DEV_AUTH_EMAIL', None)
        db = Mock()
        db.get_now_playing.return_value = {}
        db.get_queued.return_value = []
        monkeypatch.setattr(app_module, 'd', db)
        monkeypatch.setattr(app_module.analytics, 'track', Mock())
        with app_module.app.test_client() as client:
            yield client

    def test_health_endpoint_public(self, client):
        """Health endpoint should be accessible without auth."""
        response = client.get('/health')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'ok'

    def test_root_requires_auth(self, client):
        """Root endpoint should redirect to login when not authenticated."""
        response = client.get('/', follow_redirects=False)
        assert response.status_code == 302
        assert '/login/' in response.location

    def test_playing_endpoint_public(self, client):
        """Playing endpoint should be accessible without auth."""
        response = client.get('/playing/')
        # May return empty or error if no song playing, but should not redirect
        assert response.status_code == 200

    def test_queue_endpoint_public(self, client):
        """Queue endpoint should be accessible without auth."""
        response = client.get('/queue/')
        assert response.status_code == 200

    def test_static_files_public(self, client):
        """Static files should be accessible without auth."""
        # Just check that it doesn't redirect to login
        response = client.get('/static/favicon.png', follow_redirects=False)
        # 200 if exists, 404 if not, but not 302 redirect
        assert response.status_code != 302 or '/login/' not in response.location

    @pytest.fixture
    def google_login(self, client, monkeypatch):
        from app import CONF

        monkeypatch.setattr(CONF, 'ALLOWED_EMAIL_DOMAINS', ['allowed.com'])
        google_token = Mock()
        google_token.json.return_value = {'access_token': 'fake-token'}
        google_user = Mock()
        google_user.json.return_value = {'email': 'user@allowed.com', 'name': 'Listener'}
        monkeypatch.setattr(requests, 'post', Mock(return_value=google_token))
        monkeypatch.setattr(requests, 'get', Mock(return_value=google_user))
        return lambda: client.get('/authentication/callback?code=dummy')

    @pytest.fixture
    def cached_token(self, tmp_path):
        from app import SPOTIFY_CONNECT_SCOPE

        path = tmp_path / 'user@allowed.com'
        path.write_text(json.dumps({
            'scope': SPOTIFY_CONNECT_SCOPE, 'expires_at': 1,
            'access_token': 'old', 'refresh_token': 'old-refresh',
        }))
        return path

    def test_auth_callback_rejects_unapproved_domain(self, google_login, monkeypatch):
        from app import CONF
        from flask import session

        monkeypatch.setattr(CONF, 'ALLOWED_EMAIL_DOMAINS', ['other.com'])
        response = google_login()
        assert response.status_code == 403
        assert b'not on the guest list' in response.data
        assert b'Sign in with Google' in response.data
        assert 'email' not in session

    @pytest.mark.parametrize('cache_state', ['missing', 'valid', 'expired'])
    def test_login_joins_queue_without_spotify(self, google_login, client, tmp_path, monkeypatch, cache_state):
        from flask import session

        if cache_state != 'missing':
            expires = int(time.time()) + 3600 if cache_state == 'valid' else 1
            (tmp_path / 'user@allowed.com').write_text(json.dumps({
                'access_token': 'old', 'refresh_token': 'old-refresh', 'expires_at': expires,
            }))
        oauth = Mock(side_effect=AssertionError('Spotify requested before playback'))
        monkeypatch.setattr('app._spotify_oauth', oauth)
        response = google_login()
        assert response.status_code == 302
        assert response.location == '/'
        assert session['email'] == 'user@allowed.com'
        assert session['fullname'] == 'Listener'
        queue = client.get(response.location)
        assert queue.status_code == 200
        assert b'Add a song' in queue.data
        assert b'class="audio-options" hidden' in queue.data
        oauth.assert_not_called()

    @pytest.mark.parametrize('path', ['/nest/X7K2P', '/x7k2p', '/friday-nest'])
    def test_login_returns_to_shared_nest(self, client, google_login, monkeypatch, path):
        manager = Mock()
        manager.get_nest.return_value = {'code': 'X7K2P', 'name': 'Friday Nest'}
        monkeypatch.setattr('app.nest_manager', manager)
        assert client.get(path).location == '/login/'
        response = google_login()
        assert response.location == '/nest/X7K2P'
        manager.get_nest.assert_called_once_with('friday-nest' if path == '/friday-nest' else 'X7K2P')
        assert b'Friday Nest' in client.get(response.location).data
        assert google_login().location == '/'

    def test_invite_does_not_bypass_domain_restriction(self, client, google_login, monkeypatch):
        from app import CONF

        monkeypatch.setattr(CONF, 'ALLOWED_EMAIL_DOMAINS', ['private.example'])
        client.get('/nest/X7K2P')
        assert google_login().status_code == 403
        assert client.get('/nest/X7K2P').location == '/login/'

    def test_signup_returns_to_invited_nest(self, client, monkeypatch):
        import app

        manager = Mock()
        manager.get_nest.return_value = {'code': 'X7K2P'}
        monkeypatch.setattr(app, 'nest_manager', manager)
        app.redis.StrictRedis.return_value.get.return_value = None
        app.d.guest_exists.return_value = False
        client.get('/nest/X7K2P')
        response = client.post('/signup/', data={
            'email': 'guest@example.com', 'password': 'example', 'confirm': 'example',
        })
        assert response.location == '/nest/X7K2P'

    def test_unavailable_nest_returns_to_home(self, client, google_login, monkeypatch):
        import redis

        manager = Mock()
        manager.get_nest.side_effect = [None, redis.ConnectionError()]
        monkeypatch.setattr('app.nest_manager', manager)
        client.get('/nest/X7K2P')
        assert google_login().location == '/'
        client.get('/logout/')
        client.get('/nest/X7K2P')
        assert google_login().location == '/'
        assert manager.get_nest.call_count == 2

    def test_queue_actions_do_not_load_spotify_account(self, client, monkeypatch):
        import app

        oauth = Mock(side_effect=AssertionError('Spotify requested before playback'))
        monkeypatch.setattr(app, '_spotify_oauth', oauth)
        monkeypatch.setattr(app, 'nest_manager', None)
        monkeypatch.setattr(app.MusicNamespace, 'spawn', Mock())
        monkeypatch.setattr(app, 'DB', Mock(return_value=app.d))
        app.d._r.incr.return_value = 1
        email = 'user@allowed.com'
        with app.app.test_request_context('/socket/'):
            socket = app.MusicNamespace(email, 0)
            socket.on_add_song('spotify:track:example', 'spotify')
            socket.on_vote('42', True)
            socket.on_add_comment('42', email, 'Love this')
            socket.on_jam('42')
        app.d.add_spotify_song.assert_called_once_with(email, 'spotify:track:example', penalty=0)
        app.d.vote.assert_called_once_with(email, '42', True)
        app.d.add_comment.assert_called_once_with('42', email, 'Love this')
        app.d.jam.assert_called_once_with('42', email)
        oauth.assert_not_called()

    def test_sync_without_spotify_offers_optional_connect(self, client):
        import app

        socket = Mock(email='new@allowed.com')
        app.MusicNamespace.on_fetch_auth_token(socket)
        socket.emit.assert_called_once_with('auth_token_refresh', '/spotify_connect/authorize')

    def test_browser_only_requests_extra_scopes_for_browser_playback(self, client, cached_token):
        import app

        with client.session_transaction() as session:
            session['email'] = cached_token.name
        for mode, expected in [('1', app.SPOTIFY_CONNECT_SCOPE), ('browser', app.SPOTIFY_BROWSER_SCOPE)]:
            start = client.get('/spotify_connect/authorize?sync=' + mode)
            scopes = parse_qs(urlsplit(start.location).query)['scope'][0].split()
            assert set(scopes) == set(expected.split())
        assert {'streaming', 'user-read-email', 'user-read-private'} <= set(scopes)

        # A grant for another device remains usable after a browser opt-in prompt.
        token = json.loads(cached_token.read_text())
        token['expires_at'] = int(time.time()) + 3600
        cached_token.write_text(json.dumps(token))
        socket = Mock(email=cached_token.name)
        app.MusicNamespace.on_fetch_auth_token(socket, True)
        socket.emit.assert_called_once_with('auth_token_refresh', '/spotify_connect/authorize', True)
        app.MusicNamespace.on_fetch_auth_token(socket)
        event, payload = socket.emit.call_args.args
        assert event == 'auth_token_update' and not payload['browser']
        token['scope'] = app.SPOTIFY_BROWSER_SCOPE
        cached_token.write_text(json.dumps(token))
        app.MusicNamespace.on_fetch_auth_token(socket, True)
        event, payload = socket.emit.call_args.args
        assert event == 'auth_token_update' and payload['browser']

    def test_browser_tokens_sent_only_to_the_requesting_listener(self, client, tmp_path, monkeypatch):
        import app

        monkeypatch.setattr(app, 'nest_manager', None)
        monkeypatch.setattr(app, 'DB', Mock(return_value=app.d))
        monkeypatch.setattr(app.MusicNamespace, 'spawn', Mock())
        listeners = []
        for i in range(6):
            email = f'listener{i}@example.test'
            token = f'fixture-{i}'
            (tmp_path / email).write_text(json.dumps({
                'scope': app.SPOTIFY_BROWSER_SCOPE, 'access_token': token,
                'expires_at': int(time.time()) + 3600,
            }))
            ws = Mock()
            with app.app.test_request_context('/socket', environ_overrides={'wsgi.websocket': ws}):
                listeners.append((app.MusicNamespace(email, 0), ws, token))

        jobs = [app.gevent.spawn(listener.on_fetch_auth_token, True) for listener, _, _ in listeners]
        app.gevent.joinall(jobs, raise_error=True)
        for _, ws, expected in listeners:
            ws.send.assert_called_once()
            event, data = json.loads(ws.send.call_args.args[0][1:])
            assert event == 'auth_token_update' and data['browser']
            assert data['token'] == expected

    def test_browser_auth_retry_and_return(self, client, monkeypatch):
        manager = Mock()
        manager.get_nest.return_value = {'code': 'X7K2P', 'nest_id': 'X7K2P'}
        monkeypatch.setattr('app.nest_manager', manager)
        monkeypatch.setattr(SpotifyOAuth, 'get_access_token', Mock())
        with client.session_transaction() as session:
            session['email'] = 'user@allowed.com'
        start = '/spotify_connect/authorize?nest=X7K2P&sync=browser'
        client.get(start)
        failed = client.get('/authentication/spotify_callback?error=access_denied')
        assert b'sync=browser' in failed.data
        client.get(start)
        queue = client.get('/authentication/spotify_callback?code=fresh', follow_redirects=True)
        assert queue.request.path == '/nest/X7K2P'
        assert b'window.RESUME_AUDIO = "browser"' in queue.data
        assert b'Listen here' in queue.data and b'Sync another device' in queue.data
        assert b'spotify-browser.js' in queue.data
        assert b'window.RESUME_AUDIO = false' in client.get(queue.request.path).data

    def test_playback_diagnostics_are_bounded_and_exclude_client_text(self, client, caplog):
        import app

        socket = Mock(playback_reports=0, playback_trace='test1234')
        receive = app.MusicNamespace.on_browser_playback
        with caplog.at_level('INFO', logger=app.logger.name):
            receive(socket, 'play_result', 2, 715, 404)
            receive(socket, 'sensitive\nforged', 2, 715, 404)
            receive(socket, ['play'], 2, 715, 404)
            receive(socket, 'play', 2, 'sensitive', 404)
            receive(socket, 'play', True, 715, 404)
            receive(socket, 'play', 2, 715, 700)
            receive(socket, 'play', 2, 715, 404, 'sensitive')
            assert socket.playback_reports == 1
            socket.playback_reports = 80
            receive(socket, 'close', 0, 888, 0)
        assert 'event=play_result attempt=2 elapsed_ms=715 status=404' in caplog.text
        assert 'sensitive' not in caplog.text
        assert 'event=close' not in caplog.text

    def test_clock_probe_and_position_compatibility(self, client):
        import app

        socket = Mock()
        socket.db.server_ms.return_value = 1800000000123
        app.MusicNamespace.on_sample_clock(socket, 42.5)
        socket.emit.assert_called_once_with('clock_sample', 42.5, 1800000000123)
        message = 'pp|spotify|spotify:track:example|14'
        expected = dict(src='spotify', trackid='spotify:track:example', pos=14)
        assert app._position_event(message) == expected
        assert app._position_event(message + '|14901|1800000000123') == dict(
            expected, pos_ms=14901, server_ms=1800000000123)

    @pytest.mark.parametrize('error', [
        SpotifyOauthError('rejected', error='invalid_grant'),
        requests.Timeout('temporarily unavailable'),
    ])
    def test_stale_token_offers_optional_connect(self, client, cached_token, monkeypatch, error):
        import app

        refresh = Mock(side_effect=error)
        monkeypatch.setattr(SpotifyOAuth, 'refresh_access_token', refresh)
        socket = Mock(email=cached_token.name)
        app.MusicNamespace.on_fetch_auth_token(socket)
        refresh.assert_called_once_with('old-refresh')
        socket.emit.assert_called_once_with('auth_token_refresh', '/spotify_connect/authorize')
        assert json.loads(cached_token.read_text())['refresh_token'] == 'old-refresh'

    def test_sync_uses_refreshed_token(self, client, cached_token, monkeypatch):
        import app

        refresh = Mock(return_value={'access_token': 'new', 'expires_at': int(time.time()) + 3600})
        monkeypatch.setattr(SpotifyOAuth, 'refresh_access_token', refresh)
        socket = Mock(email=cached_token.name)
        app.MusicNamespace.on_fetch_auth_token(socket)
        refresh.assert_called_once_with('old-refresh')
        event, payload = socket.emit.call_args.args
        assert event == 'auth_token_update'
        assert payload['token'] == 'new'
        assert payload['time_left'] > 0

    def test_stale_token_returns_device_api_unavailable(self, client, cached_token, monkeypatch):
        from app import CONF

        refresh = Mock(side_effect=SpotifyOauthError('rejected', error='invalid_grant'))
        monkeypatch.setattr(SpotifyOAuth, 'refresh_access_token', refresh)
        monkeypatch.setattr(CONF, 'ECHONEST_SPOTIFY_EMAIL', cached_token.name)
        monkeypatch.setattr(CONF, 'ECHONEST_API_TOKEN', 'test-api-key')
        response = client.get('/api/spotify/devices', headers={'Authorization': 'Bearer test-api-key'})
        assert response.status_code == 503
        assert 'sync audio' in response.get_json()['error']

    def test_spotify_reconnect_exchanges_code_despite_stale_cache(
            self, client, cached_token, monkeypatch):
        with client.session_transaction() as session:
            session['email'] = 'user@allowed.com'
        exchange = Mock()
        exchange.return_value.json.return_value = {
            'access_token': 'new', 'refresh_token': 'new-refresh', 'expires_in': 3600,
        }
        monkeypatch.setattr(requests.Session, 'post', exchange)
        response = client.get('/authentication/spotify_callback?code=fresh')
        assert response.status_code == 302
        assert response.location == '/spotify_connect/'
        assert client.get(response.location).location == '/'
        assert b'window.RESUME_AUDIO = false' in client.get('/').data
        exchange.assert_called_once()
        assert exchange.call_args.kwargs['data']['grant_type'] == 'authorization_code'
        assert exchange.call_args.kwargs['data']['code'] == 'fresh'
        assert json.loads(cached_token.read_text())['refresh_token'] == 'new-refresh'

    def test_authorizing_sync_returns_to_nest_and_resumes_once(self, client, monkeypatch):
        manager = Mock()
        manager.get_nest.return_value = {'code': 'X7K2P', 'nest_id': 'X7K2P'}
        monkeypatch.setattr('app.nest_manager', manager)
        monkeypatch.setattr(SpotifyOAuth, 'get_access_token', Mock())
        with client.session_transaction() as session:
            session['email'] = 'user@allowed.com'
        start = client.get('/spotify_connect/authorize?nest=X7K2P&sync=1')
        assert start.location.startswith('https://accounts.spotify.com/authorize')
        queue = client.get('/authentication/spotify_callback?code=fresh', follow_redirects=True)
        assert queue.request.path == '/nest/X7K2P'
        assert b'window.RESUME_AUDIO = true' in queue.data
        assert b'window.RESUME_AUDIO = false' in client.get(queue.request.path).data

    @pytest.mark.parametrize('query', ['code=fresh', 'error=access_denied'])
    def test_spotify_exchange_failure_offers_retry(self, client, cached_token, monkeypatch, query):
        manager = Mock()
        manager.get_nest.return_value = {'code': 'X7K2P'}
        monkeypatch.setattr('app.nest_manager', manager)
        with client.session_transaction() as session:
            session['email'] = cached_token.name
        client.get('/spotify_connect/authorize?nest=X7K2P&sync=1')
        exchange = Mock(side_effect=requests.Timeout('provider details'))
        monkeypatch.setattr(requests.Session, 'post', exchange)
        response = client.get('/authentication/spotify_callback?' + query)
        assert exchange.called == query.startswith('code=')
        assert response.status_code == 200
        assert b'Spotify connection failed' in response.data
        assert b'provider details' not in response.data
        assert b'Back to queue' in response.data
        assert b'href="/nest/X7K2P"' in response.data
        assert b'window.RESUME_AUDIO = false' in client.get('/nest/X7K2P').data
        assert b'Try again' in response.data
        assert json.loads(cached_token.read_text())['refresh_token'] == 'old-refresh'


class TestAuthGateWithoutSpotify:
    """Tests that don't require Spotify connection."""

    def test_safe_paths_defined(self):
        """Verify safe paths are properly defined."""
        # Skip if we can't import the app (missing dependencies)
        try:
            from app import SAFE_PATHS, SAFE_PARAM_PATHS
        except Exception as e:
            pytest.skip(f'Cannot import app: {e}')

        assert '/login/' in SAFE_PATHS
        assert '/logout/' in SAFE_PATHS
        assert '/health' in SAFE_PATHS
        assert '/playing/' in SAFE_PATHS
        assert '/queue/' in SAFE_PATHS

        assert '/history' in SAFE_PARAM_PATHS
        assert '/search/v2' in SAFE_PARAM_PATHS
