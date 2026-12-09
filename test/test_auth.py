'Sign-in with Google (mocked), sessions, open sign-up and the CSRF guard.'

import base64
import re
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest

from babytracker import api, auth

PUBLIC = 'https://baby.example.com'
ROUTES = sorted(
    (method, route.path)
    for router in (api.router, auth.accounts_router)
    for route in router.routes
    for method in route.methods
    if route.path != '/api/health'
)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    secret_file = tmp_path / 'google_client_secret'
    secret_file.write_text('secret\n')
    monkeypatch.setenv('GOOGLE_CLIENT_ID', 'cid')
    monkeypatch.setenv('GOOGLE_CLIENT_SECRET_FILE', str(secret_file))
    monkeypatch.setenv('BABY_PUBLIC_URL', PUBLIC)


@pytest.fixture
def google(monkeypatch):
    'Patch the two network functions; set google.claims to choose who signs in'
    class Fake:
        claims = {'sub': 'sub-new', 'email': 'new@example.com', 'name': 'New'}
        verifier = None
        nonce = None

    def exchange(code, code_verifier, cfg):
        Fake.verifier = code_verifier
        return 'id-token'

    def verify(id_token, nonce, cfg):
        Fake.nonce = nonce
        return Fake.claims

    monkeypatch.setattr(auth, 'exchange_code', exchange)
    monkeypatch.setattr(auth, 'verify_id_token', verify)
    return Fake


def start(anon_client, path='/auth/login'):
    response = anon_client.get(path, follow_redirects=False)
    assert response.status_code == 302
    # TestClient speaks HTTP, so a Secure cookie is not replayed automatically; copy it by hand.
    for name in (auth.LOGIN_COOKIE, auth.INVITE_COOKIE):
        value = response.cookies.get(name)
        if value:
            anon_client.cookies.set(name, value)
    return response, parse_qs(urlsplit(response.headers['location']).query)


def finish(anon_client, state, code='abc'):
    return anon_client.get('/auth/callback', params={'code': code, 'state': state}, follow_redirects=False)


class TestUnauthenticated:
    @pytest.mark.parametrize(('method', 'path'), ROUTES)
    def test_401(self, anon_client, method, path):
        url = re.sub(r'\{token\}', 'x', path)
        url = re.sub(r'\{\w+\}', '1', url)
        response = anon_client.request(method, url, json={})
        assert response.status_code == 401, (method, url, response.text)
        assert response.json() == {'detail': 'unauthenticated'}

    def test_health_is_open(self, anon_client):
        assert anon_client.get('/api/health').status_code == 200

    def test_routes_were_found(self):
        assert len(ROUTES) > 50


class TestClientSecretFile:
    def test_value_read_from_file_and_newline_stripped(self):
        assert auth.settings().client_secret == 'secret'

    def test_surrounding_whitespace_stripped(self, monkeypatch, tmp_path):
        path = tmp_path / 'padded'
        path.write_text('  s3cret \r\n\n')
        monkeypatch.setenv('GOOGLE_CLIENT_SECRET_FILE', str(path))
        assert auth.settings().client_secret == 's3cret'

    def test_unset_does_not_crash_and_login_fails_clearly(self, monkeypatch, anon_client, caplog):
        monkeypatch.delenv('GOOGLE_CLIENT_SECRET_FILE')
        assert auth.settings().client_secret == ''
        response = anon_client.get('/auth/login', follow_redirects=False)
        assert response.status_code == 503
        assert 'GOOGLE_CLIENT_SECRET_FILE is not set' in caplog.text

    def test_missing_file_does_not_crash_and_login_fails_clearly(self, monkeypatch, anon_client, caplog, tmp_path):
        missing = tmp_path / 'nope'
        monkeypatch.setenv('GOOGLE_CLIENT_SECRET_FILE', str(missing))
        assert auth.settings().client_secret == ''
        response = anon_client.get('/auth/login', follow_redirects=False)
        assert response.status_code == 503
        assert str(missing) in caplog.text
        assert 'unreadable' in caplog.text

    def test_callback_without_secret_fails_login(self, monkeypatch, anon_client, google):
        _, query = start(anon_client)
        monkeypatch.delenv('GOOGLE_CLIENT_SECRET_FILE')
        response = finish(anon_client, query['state'][0])
        assert response.status_code == 302
        assert response.headers['location'] == '/?error=login_failed'

    def test_secret_value_never_logged(self, monkeypatch, anon_client, caplog, tmp_path):
        path = tmp_path / 'dir'
        path.mkdir()
        monkeypatch.setenv('GOOGLE_CLIENT_SECRET_FILE', str(path))
        anon_client.get('/auth/login', follow_redirects=False)
        assert 'secret\n' not in caplog.text


class TestLogin:
    def test_redirects_to_google_with_pkce_state_and_nonce(self, anon_client):
        response, query = start(anon_client)
        assert response.headers['location'].startswith('https://accounts.google.com/')
        assert query['client_id'] == ['cid']
        assert query['redirect_uri'] == [f'{PUBLIC}/auth/callback']
        assert query['response_type'] == ['code']
        assert query['code_challenge_method'] == ['S256']
        assert query['state'][0] and query['nonce'][0] and query['code_challenge'][0]

    def test_challenge_is_hash_of_verifier_given_to_google(self, anon_client, google):
        _, query = start(anon_client)
        finish(anon_client, query['state'][0])
        digest    = hashlib.sha256(google.verifier.encode()).digest()
        assert query['code_challenge'] == [base64.urlsafe_b64encode(digest).rstrip(b'=').decode()]
        assert google.nonce == query['nonce'][0]

    def test_each_login_has_a_fresh_state(self, anon_client):
        assert start(anon_client)[1]['state'] != start(anon_client)[1]['state']


class TestCallback:
    def test_creates_session_cookie_and_redirects(self, anon_client, google):
        _, query = start(anon_client)
        response = finish(anon_client, query['state'][0])
        assert (response.status_code, response.headers['location']) == (302, '/')
        cookie = response.headers['set-cookie']
        assert cookie.startswith(f'{auth.COOKIE}=')
        flags = cookie.lower()
        assert 'httponly' in flags and 'secure' in flags and 'samesite=lax' in flags
        token = response.cookies.get(auth.COOKIE) or cookie.split(';')[0].split('=', 1)[1]
        anon_client.cookies.set(auth.COOKIE, token)
        me = anon_client.get('/api/me')
        assert me.status_code == 200
        assert me.json()['user']['email'] == 'new@example.com'
        assert me.json()['baby'] is None

    def test_bad_state_rejected(self, anon_client, google):
        response = finish(anon_client, 'forged')
        assert response.headers['location'] == '/?error=login_failed'
        assert auth.COOKIE not in response.headers.get('set-cookie', '')

    def test_state_is_single_use(self, anon_client, google):
        _, query = start(anon_client)
        finish(anon_client, query['state'][0])
        again = finish(anon_client, query['state'][0])
        assert again.headers['location'] == '/?error=login_failed'

    def test_missing_code_rejected(self, anon_client):
        assert anon_client.get('/auth/callback', follow_redirects=False).headers['location'] == '/?error=login_failed'

    def test_google_failure_rejected(self, anon_client, monkeypatch):
        def boom(*args):
            raise ValueError('bad token')
        monkeypatch.setattr(auth, 'exchange_code', boom)
        _, query = start(anon_client)
        response = finish(anon_client, query['state'][0])
        assert response.headers['location'] == '/?error=login_failed'
        assert 'set-cookie' not in response.headers

    def test_invite_survives_login(self, anon_client, google):
        _, query = start(anon_client, '/auth/login?invite=tok123')
        response = finish(anon_client, query['state'][0])
        assert response.headers['location'] == '/join/tok123'
        assert auth.COOKIE in response.headers['set-cookie']

    def test_any_verified_email_may_sign_up(self, anon_client, google):
        google.claims = {'sub': 's', 'email': 'Anyone@Example.com', 'name': 'Any'}
        _, query = start(anon_client)
        response = finish(anon_client, query['state'][0])
        assert (response.headers['location'], auth.COOKIE in response.headers['set-cookie']) == ('/', True)


class TestLogout:
    def test_ends_the_session(self, client):
        assert client.get('/api/me').status_code == 200
        assert client.post('/auth/logout').status_code == 204
        assert client.get('/api/me').status_code == 401

    def test_logout_without_session_is_fine(self, anon_client):
        assert anon_client.post('/auth/logout').status_code == 204


class TestCsrf:
    WRITES = [
        ('POST', '/api/nappies'), ('POST', '/api/invites'), ('POST', '/auth/logout'),
        ('DELETE', '/api/invites/1'), ('POST', '/api/members/leave'), ('DELETE', '/api/members/1'),
    ]

    @pytest.mark.parametrize(('method', 'path'), WRITES)
    def test_foreign_origin_refused(self, client, method, path):
        response = client.request(method, path, json={'wet': True}, headers={'Origin': 'https://evil.example.com'})
        assert response.status_code == 403

    @pytest.mark.parametrize(('method', 'path'), WRITES)
    def test_missing_headers_refused(self, client, method, path):
        del client.headers['Origin']
        assert client.request(method, path, json={'wet': True}).status_code == 403

    def test_logout_without_origin_refused(self, client):
        del client.headers['Origin']
        assert client.post('/auth/logout').status_code == 403
        assert client.get('/api/me').status_code == 200

    def test_same_origin_allowed(self, client):
        response = client.post('/api/nappies', json={'wet': True}, headers={'Origin': PUBLIC})
        assert response.status_code == 201

    def test_same_origin_fetch_metadata_allowed_without_origin(self, client):
        del client.headers['Origin']
        response = client.post('/api/nappies', json={'wet': True}, headers={'Sec-Fetch-Site': 'same-origin'})
        assert response.status_code == 201

    @pytest.mark.parametrize('site', ['cross-site', 'same-site', 'none'])
    def test_other_fetch_metadata_without_origin_refused(self, client, site):
        del client.headers['Origin']
        response = client.post('/api/nappies', json={'wet': True}, headers={'Sec-Fetch-Site': site})
        assert response.status_code == 403

    def test_reads_are_not_checked(self, client):
        del client.headers['Origin']
        assert client.get('/api/me').status_code == 200

    def test_health_needs_no_origin(self, anon_client):
        del anon_client.headers['Origin']
        assert anon_client.get('/api/health').status_code == 200


class TestAdminClaim:
    def test_admin_sign_in_claims_a_memberless_legacy_baby(self, anon_client, google):
        store = anon_client.app.state.store
        baby  = store.create_baby('Old')
        store.query('INSERT INTO app_meta (key, value) VALUES (?, ?)', ['legacy_baby_id', str(baby['id'])])
        store.add_admin('New@Example.com')
        _, query = start(anon_client)
        finish(anon_client, query['state'][0])
        assert [m['email'] for m in store.members(baby['id'])] == ['new@example.com']

    def test_non_admin_sign_in_claims_nothing(self, anon_client, google):
        store = anon_client.app.state.store
        baby  = store.create_baby('Old')
        store.query('INSERT INTO app_meta (key, value) VALUES (?, ?)', ['legacy_baby_id', str(baby['id'])])
        _, query = start(anon_client)
        finish(anon_client, query['state'][0])
        assert store.members(baby['id']) == []


def test_join_page_serves_the_app(anon_client):
    response = anon_client.get('/join/sometoken')
    index    = anon_client.get('/')
    assert response.status_code == 200
    assert response.text == index.text
    assert '<html' in response.text.lower()
