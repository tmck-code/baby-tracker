'Regression tests for the findings in CLAUDE-SECURITY-RESULTS.md.'

from datetime import timedelta

import pytest

from babytracker import api, auth, db

PUBLIC = 'https://baby.example.com'


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    secret_file = tmp_path / 'google_client_secret'
    secret_file.write_text('secret\n')
    monkeypatch.setenv('GOOGLE_CLIENT_ID', 'cid')
    monkeypatch.setenv('GOOGLE_CLIENT_SECRET_FILE', str(secret_file))
    monkeypatch.setenv('BABY_PUBLIC_URL', PUBLIC)


@pytest.fixture
def google(monkeypatch):
    'Replace the two Google network calls so the whole sign-in flow can run offline'
    claims = {'sub': 'sub-new', 'email': 'new@example.com', 'name': 'New'}
    monkeypatch.setattr(auth, 'exchange_code', lambda code, verifier, cfg: 'id-token')
    monkeypatch.setattr(auth, 'verify_id_token', lambda token, nonce, cfg: claims)
    return claims


def start(anon_client, path='/auth/login'):
    response = anon_client.get(path, follow_redirects=False)
    assert response.status_code == 302
    # TestClient speaks HTTP, so a Secure cookie is not replayed automatically; copy it by hand.
    for name in (auth.LOGIN_COOKIE, auth.INVITE_COOKIE):
        value = response.cookies.get(name)
        if value:
            anon_client.cookies.set(name, value)
    return response, response.headers['location'].split('state=')[1].split('&')[0]


def accept(client, token):
    return client.post(f'/api/invites/{token}/accept')


class TestLoginStates:
    def test_invite_token_is_never_written_to_the_database(self, anon_client, google):
        start(anon_client, '/auth/login?invite=tok123')
        rows = anon_client.app.state.store.query('SELECT invite_token FROM login_states')
        assert [row['invite_token'] for row in rows] == [None]

    def test_expired_states_are_purged(self, anon_client, google, clock):
        store = anon_client.app.state.store
        store.save_login_state(auth.sha256('old'), 'v', 'n', clock() + timedelta(minutes=1))
        clock.advance(minutes=5)
        start(anon_client)
        assert store.query('SELECT 1 AS x FROM login_states WHERE state_hash = ?', [auth.sha256('old')]) == []

    def test_pending_states_are_capped(self, anon_client, google, monkeypatch):
        monkeypatch.setattr(db, 'MAX_LOGIN_STATES', 2)
        store = anon_client.app.state.store
        for _ in range(5):
            start(anon_client)
        assert store.query('SELECT count(*) AS n FROM login_states')[0]['n'] == 2


class TestStateBinding:
    def test_callback_needs_the_state_cookie(self, anon_client, google):
        _, state = start(anon_client)
        anon_client.cookies.clear()
        response = anon_client.get('/auth/callback', params={'code': 'c', 'state': state}, follow_redirects=False)
        assert response.headers['location'] == '/?error=login_failed'
        assert auth.COOKIE not in response.headers.get('set-cookie', '')

    def test_callback_rejects_a_foreign_state_cookie(self, anon_client, google):
        _, state = start(anon_client)
        anon_client.cookies.set(auth.LOGIN_COOKIE, 'not-the-state')
        response = anon_client.get('/auth/callback', params={'code': 'c', 'state': state}, follow_redirects=False)
        assert response.headers['location'] == '/?error=login_failed'


class TestInviteLifecycle:
    def test_removed_member_cannot_rejoin_with_an_invite_they_minted(self, client, make_client):
        token = client.post('/api/invites').json()['url'].rsplit('/', 1)[1]
        guest = make_client('g@example.com')
        assert accept(guest, token).status_code == 200
        member = next(m['user_id'] for m in client.get('/api/members').json() if m['email'] == 'g@example.com')
        fresh = guest.post('/api/invites').json()['url'].rsplit('/', 1)[1]
        assert client.delete(f'/api/members/{member}').status_code == 204
        late = make_client('l@example.com')
        assert accept(late, fresh).status_code == 410


class TestQuotas:
    def test_reminder_quota(self, client, monkeypatch):
        monkeypatch.setattr(db, 'MAX_REMINDERS_PER_BABY', 1)
        body = {'title': 'Bath', 'unit': 'days', 'every': 2, 'at': '08:00', 'tz': 'UTC'}
        assert client.post('/api/reminders', json=body).status_code == 201
        assert client.post('/api/reminders', json=body).status_code == 429

    def test_baby_quota(self, client, monkeypatch):
        monkeypatch.setattr(db, 'MAX_BABIES_PER_USER', 1)
        assert client.post('/api/babies', json={'name': 'B'}).status_code == 429

    def test_invite_quota(self, client, monkeypatch):
        monkeypatch.setattr(db, 'MAX_INVITES_PER_BABY', 1)
        assert client.post('/api/invites').status_code == 201
        assert client.post('/api/invites').status_code == 429

    def test_breast_settings_quota(self, client, monkeypatch):
        monkeypatch.setattr(db, 'MAX_SETTINGS_PER_BABY', 2)
        responses = [
            client.put('/api/settings/breast-estimate', json={'default_ml': ml, 'scope': 'future'}).status_code
            for ml in (10, 20, 10)
        ]
        assert responses == [200, 200, 429]


class TestRequestLimits:
    def test_oversized_body_is_rejected_before_parsing(self, anon_client):
        body = b'x' * (api.MAX_BODY_BYTES + 1)
        response = anon_client.post('/api/nappies', content=body, headers={'content-type': 'application/json'})
        assert response.status_code == 413

    def test_interactive_docs_are_off_by_default(self, anon_client):
        assert anon_client.get('/docs').status_code == 404
        assert anon_client.get('/openapi.json').status_code == 404
