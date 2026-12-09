import secrets
from collections.abc import Callable, Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from babytracker import api, auth, db

from test.helper import Clock, origin, sign_in


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / 'baby.duckdb')


@pytest.fixture
def clock(monkeypatch):
    'The server clock, frozen at helper.NOW; tests move it with clock.advance()'
    frozen = Clock()
    monkeypatch.setattr(api, 'utcnow', frozen)
    monkeypatch.setattr(db, 'utcnow', frozen)
    return frozen


@pytest.fixture
def anon_client(db_path, clock) -> Iterator[TestClient]:
    'API client with no session, on a fresh DuckDB file'
    with TestClient(api.create_app(db_path), headers={'Origin': origin()}) as test_client:
        yield test_client


@pytest.fixture
def client(anon_client) -> TestClient:
    'API client signed in as a@example.com, a member of baby "A"'
    sign_in(anon_client, anon_client.app.state.store)
    return anon_client


@pytest.fixture
def make_client(db_path, clock) -> Iterator[Callable[..., TestClient]]:
    '''
    make_client(email, baby_name=None) -> TestClient signed in as that user, all sharing one db.
    With baby_name, the user gets a new baby; without, a session with no baby (join via invite).
    The Store is client.app.state.store.
    '''
    app = api.create_app(db_path)
    with TestClient(app, headers={'Origin': origin()}):  # runs the app lifespan once for every client made here

        def factory(email: str, baby_name: str | None = None) -> TestClient:
            test_client = TestClient(app, headers={'Origin': origin()})
            store       = app.state.store
            if baby_name is not None:
                sign_in(test_client, store, email, baby_name)
                return test_client
            user  = store.upsert_user(f'sub-{email}', email, email.split('@')[0])
            token = secrets.token_urlsafe(32)
            store.create_session(auth.sha256(token), user['id'], None, db.utcnow() + timedelta(days=1))
            test_client.cookies.set(auth.COOKIE, token)
            return test_client

        yield factory
