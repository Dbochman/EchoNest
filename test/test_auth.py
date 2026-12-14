"""
Tests for authentication behavior.
"""
import json
import os
import sys
import time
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

    def test_auth_callback_with_valid_spotify_token(self, google_login, cached_token):
        token = json.loads(cached_token.read_text())
        token['expires_at'] = int(time.time()) + 3600
        cached_token.write_text(json.dumps(token))
        response = google_login()
        assert response.status_code == 302
        assert response.location == '/'

    def test_auth_callback_without_spotify(self, google_login):
        response = google_login()
        assert response.status_code == 200
        assert b'Connect Spotify' in response.data

    @pytest.mark.parametrize('error', [
        SpotifyOauthError('rejected', error='invalid_grant'),
        requests.Timeout('temporarily unavailable'),
    ])
    def test_failed_spotify_refresh_keeps_google_session(
            self, google_login, cached_token, monkeypatch, error):
        from flask import session

        refresh = Mock(side_effect=error)
        monkeypatch.setattr(SpotifyOAuth, 'refresh_access_token', refresh)
        response = google_login()
        refresh.assert_called_once_with('old-refresh')
        assert response.status_code == 200
        assert b'Connect Spotify' in response.data
        assert b'Skip for now' in response.data
        assert session['email'] == 'user@allowed.com'
        assert session['fullname'] == 'Listener'
        assert json.loads(cached_token.read_text())['refresh_token'] == 'old-refresh'

    def test_expired_token_refreshes_without_prompt(self, google_login, cached_token, monkeypatch):
        refresh = Mock(return_value={'access_token': 'refreshed'})
        monkeypatch.setattr(SpotifyOAuth, 'refresh_access_token', refresh)
        response = google_login()
        refresh.assert_called_once_with('old-refresh')
        assert response.status_code == 302
        assert response.location == '/'

    def test_stale_token_allows_audio_reconnect(self, client, cached_token, monkeypatch):
        import app

        refresh = Mock(side_effect=SpotifyOauthError('rejected', error='invalid_grant'))
        monkeypatch.setattr(SpotifyOAuth, 'refresh_access_token', refresh)
        socket = Mock(email=cached_token.name, auth=app._spotify_oauth(cached_token.name))
        app.MusicNamespace.on_fetch_auth_token(socket)
        socket.emit.assert_called_once_with('auth_token_refresh', socket.auth.get_authorize_url())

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
        exchange.assert_called_once()
        assert exchange.call_args.kwargs['data']['grant_type'] == 'authorization_code'
        assert exchange.call_args.kwargs['data']['code'] == 'fresh'
        assert json.loads(cached_token.read_text())['refresh_token'] == 'new-refresh'

    @pytest.mark.parametrize('query', ['code=fresh', 'error=access_denied'])
    def test_spotify_exchange_failure_offers_retry(self, client, cached_token, monkeypatch, query):
        with client.session_transaction() as session:
            session['email'] = cached_token.name
        exchange = Mock(side_effect=requests.Timeout('provider details'))
        monkeypatch.setattr(requests.Session, 'post', exchange)
        response = client.get('/authentication/spotify_callback?' + query)
        assert exchange.called == query.startswith('code=')
        assert response.status_code == 200
        assert b'Spotify connection failed' in response.data
        assert b'provider details' not in response.data
        assert b'Skip for now' in response.data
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
