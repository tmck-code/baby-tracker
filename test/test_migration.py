import tempfile
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from babytracker import auth, db
from babytracker.api import create_app
from babytracker.db import LEGACY_KEY, Store

from test.helper import NOW, origin, default_breast_row, empty_events, express_row, feed_row, post, sleep_row, utc

# The schema as it was before pausing, sides, expresses and wet sizes existed. Frozen here on purpose:
# it must keep describing databases already in use, whatever db.SCHEMA becomes.
OLD_SCHEMA = '''
CREATE SEQUENCE IF NOT EXISTS sleeps_id;
CREATE SEQUENCE IF NOT EXISTS feeds_id;
CREATE SEQUENCE IF NOT EXISTS nappies_id;
CREATE SEQUENCE IF NOT EXISTS weights_id;

CREATE TABLE IF NOT EXISTS sleeps (
    id         BIGINT PRIMARY KEY DEFAULT nextval('sleeps_id'),
    started_at TIMESTAMP NOT NULL,
    ended_at   TIMESTAMP,
    notes      VARCHAR NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS feeds (
    id              BIGINT PRIMARY KEY DEFAULT nextval('feeds_id'),
    kind            VARCHAR NOT NULL CHECK (kind IN ('bottle', 'breast')),
    started_at      TIMESTAMP NOT NULL,
    ended_at        TIMESTAMP,
    amount_ml       INTEGER,
    weight_before_g INTEGER,
    weight_after_g  INTEGER,
    notes           VARCHAR NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nappies (
    id         BIGINT PRIMARY KEY DEFAULT nextval('nappies_id'),
    logged_at         TIMESTAMP NOT NULL,
    wet        BOOLEAN NOT NULL DEFAULT false,
    dirty      BOOLEAN NOT NULL DEFAULT false,
    dirty_size VARCHAR CHECK (dirty_size IN ('small', 'big')),
    notes      VARCHAR NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS weights (
    id    BIGINT PRIMARY KEY DEFAULT nextval('weights_id'),
    logged_at    TIMESTAMP NOT NULL,
    grams INTEGER NOT NULL,
    notes VARCHAR NOT NULL DEFAULT ''
);
'''

OLD_ROWS = '''
INSERT INTO sleeps (started_at, ended_at, notes) VALUES
    ('2026-03-10 01:00:00', '2026-03-10 03:00:00', 'cot'),
    ('2026-03-10 11:00:00', NULL, '');
INSERT INTO feeds (kind, started_at, ended_at, amount_ml, weight_before_g, weight_after_g) VALUES
    ('bottle', '2026-03-10 03:10:00', '2026-03-10 03:30:00', 80, NULL, NULL),
    ('breast', '2026-03-10 06:00:00', '2026-03-10 06:30:00', NULL, 3500, 3545),
    ('breast', '2026-03-10 09:00:00', '2026-03-10 09:20:00', NULL, NULL, NULL),
    ('breast', '2026-03-10 11:45:00', NULL, NULL, NULL, NULL);
INSERT INTO nappies (logged_at, wet, dirty, dirty_size) VALUES ('2026-03-10 03:35:00', true, true, 'big');
INSERT INTO weights (logged_at, grams, notes) VALUES ('2026-03-10 07:00:00', 3510, 'clinic');
'''

WINDOW = {'start': utc('00:00'), 'end': utc('00:00', day=11)}


def build_old_database(path: str) -> None:
    with duckdb.connect(path) as conn:
        conn.execute(OLD_SCHEMA)
        conn.execute(OLD_ROWS)


def old_rows_as_served_now() -> dict[str, object]:
    return empty_events(
        sleeps  = [sleep_row(1, utc('01:00'), utc('03:00'), 'cot'), sleep_row(2, utc('11:00'), None)],
        feeds   = [
            feed_row(1, 'bottle', utc('03:10'), utc('03:30'), amount_ml=80, intake_ml=80, intake_source='measured'),
            feed_row(
                2, 'breast', utc('06:00'), utc('06:30'),
                weight_before_g=3500, weight_after_g=3545, intake_ml=45, intake_estimated=True, intake_source='weights',
            ),
            default_breast_row(3, utc('09:00'), utc('09:20')),
            feed_row(4, 'breast', utc('11:45'), None),
        ],
        nappies = [{'id': 1, 'logged_at': utc('03:35'), 'wet': True, 'dirty': True, 'wet_size': None, 'dirty_size': 'big', 'notes': ''}],
        weights = [{'id': 1, 'logged_at': utc('07:00'), 'grams': 3510, 'notes': 'clinic'}],
    )


class TestMigrationFromOldSchema:
    def test_old_rows_survive_with_defaults_for_the_new_columns(self, db_path):
        build_old_database(db_path)
        with open_app(db_path) as upgraded:
            result = upgraded.get('/api/events', params=WINDOW).json()

        expected = old_rows_as_served_now()
        assert result == expected

    def test_upgrading_twice_changes_nothing(self, db_path):
        build_old_database(db_path)
        with open_app(db_path):
            pass
        with open_app(db_path) as reopened:
            result = reopened.get('/api/events', params=WINDOW).json()

        expected = old_rows_as_served_now()
        assert result == expected

    def test_stored_values_of_old_rows_are_untouched(self, db_path):
        'Read straight from the tables: original columns unchanged, new ones at their defaults'
        build_old_database(db_path)
        Store(db_path).close()
        Store(db_path).close()
        with duckdb.connect(db_path) as conn:
            result = {
                'sleeps': conn.execute('SELECT id, notes, paused_seconds, paused_at FROM sleeps ORDER BY id').fetchall(),
                'feeds':  conn.execute('''
                    SELECT id, kind, amount_ml, paused_seconds, paused_at, left_seconds, right_seconds, active_side, side_since
                    FROM feeds ORDER BY id
                ''').fetchall(),
                'nappies': conn.execute('SELECT id, wet, dirty, wet_size, dirty_size FROM nappies ORDER BY id').fetchall(),
                'counts': conn.execute('''
                    SELECT (SELECT count(*) FROM nappies), (SELECT count(*) FROM weights), (SELECT count(*) FROM expresses)
                ''').fetchall(),
            }

        expected = {
            'sleeps': [(1, 'cot', 0, None), (2, '', 0, None)],
            'feeds':  [
                (1, 'bottle', 80, 0, None, None, None, None, None),
                (2, 'breast', None, 0, None, None, None, None, None),
                (3, 'breast', None, 0, None, None, None, None, None),
                (4, 'breast', None, 0, None, None, None, None, None),
            ],
            'nappies': [(1, True, True, None, 'big')],
            'counts': [(1, 1, 0)],
        }
        assert result == expected

    def test_new_ids_continue_after_the_old_rows(self, db_path, clock):
        build_old_database(db_path)
        with open_app(db_path) as upgraded:
            result = post(upgraded, 'sleeps', {'started_at': utc('08:00'), 'ended_at': utc('09:00')})

        expected = sleep_row(3, utc('08:00'), utc('09:00'))
        assert result == expected

    def test_nappy_logged_before_the_upgrade_can_take_a_wet_size(self, db_path, clock):
        build_old_database(db_path)
        with open_app(db_path) as upgraded:
            result = upgraded.put('/api/nappies/1', json={'wet': True, 'dirty': True, 'wet_size': 'heavy', 'dirty_size': 'big'}).json()

        expected = {'id': 1, 'logged_at': utc('03:35'), 'wet': True, 'dirty': True, 'wet_size': 'heavy', 'dirty_size': 'big', 'notes': ''}
        assert result == expected

    def test_sleep_started_before_the_upgrade_can_be_paused(self, db_path, clock):
        build_old_database(db_path)
        with open_app(db_path) as upgraded:
            result = post(upgraded, 'sleeps/2/pause')

        expected = sleep_row(2, utc('11:00'), None, paused_at=NOW)
        assert result == expected

    def test_feed_started_before_the_upgrade_can_take_a_side_and_stop(self, db_path, clock):
        build_old_database(db_path)
        with open_app(db_path) as upgraded:
            post(upgraded, 'feeds/4/side', {'side': 'right'})
            clock.advance(minutes=5)
            result = post(upgraded, 'feeds/4/stop')

        expected = default_breast_row(4, utc('11:45'), utc('12:05'), left_seconds=0, right_seconds=300, active_side='right')
        assert result == expected


# The expresses table as it was before express sessions could be timed: one moment and an amount.
UNTIMED_EXPRESSES = '''
CREATE SEQUENCE IF NOT EXISTS expresses_id;

CREATE TABLE IF NOT EXISTS expresses (
    id        BIGINT PRIMARY KEY DEFAULT nextval('expresses_id'),
    logged_at TIMESTAMP NOT NULL,
    amount_ml INTEGER NOT NULL,
    notes     VARCHAR NOT NULL DEFAULT ''
);

INSERT INTO expresses (logged_at, amount_ml, notes) VALUES
    ('2026-03-10 08:00:00', 60, 'left only'),
    ('2026-03-10 10:30:00', 45, '');
'''


def build_database_with_untimed_expresses(path: str) -> None:
    build_old_database(path)
    with duckdb.connect(path) as conn:
        conn.execute(UNTIMED_EXPRESSES)


class TestMigrationOfUntimedExpresses:
    def test_old_expresses_read_as_before_with_no_length(self, db_path):
        build_database_with_untimed_expresses(db_path)
        with open_app(db_path) as upgraded:
            result = upgraded.get('/api/events', params=WINDOW).json()['expresses']

        expected = [express_row(1, utc('08:00'), 60, 'left only'), express_row(2, utc('10:30'), 45)]
        assert result == expected

    def test_stored_values_of_old_expresses_are_untouched(self, db_path):
        build_database_with_untimed_expresses(db_path)
        Store(db_path).close()
        Store(db_path).close()
        with duckdb.connect(db_path) as conn:
            result = conn.execute('SELECT id, amount_ml, notes, started_at, ended_at, paused_seconds, paused_at FROM expresses ORDER BY id').fetchall()

        expected = [(1, 60, 'left only', None, None, 0, None), (2, 45, '', None, None, 0, None)]
        assert result == expected

    def test_old_expresses_still_count_in_the_summary(self, db_path, clock):
        build_database_with_untimed_expresses(db_path)
        with open_app(db_path) as upgraded:
            totals = upgraded.get('/api/summary', params=WINDOW).json()
        result = (totals['express_ml'], totals['express_count'])

        expected = (105, 2)
        assert result == expected

    def test_old_express_is_not_a_running_timer(self, db_path, clock):
        build_database_with_untimed_expresses(db_path)
        with open_app(db_path) as upgraded:
            status = upgraded.get('/api/status').json()
            result = (status['active']['express'], status['last']['express'], upgraded.post('/api/expresses/2/pause').status_code)

        expected = (None, express_row(2, utc('10:30'), 45), 409)
        assert result == expected

    def test_timer_starts_after_the_upgrade_beside_the_old_rows(self, db_path, clock):
        build_database_with_untimed_expresses(db_path)
        with open_app(db_path) as upgraded:
            post(upgraded, 'expresses')
            clock.advance(minutes=15)
            result = post(upgraded, 'expresses/3/stop', {'amount_ml': 70})

        expected = express_row(3, NOW, 70, ended_at=utc('12:15'))
        assert result == expected

    def test_old_express_can_be_edited_into_a_timed_session(self, db_path, clock):
        build_database_with_untimed_expresses(db_path)
        with open_app(db_path) as upgraded:
            body   = {'started_at': utc('07:45'), 'ended_at': utc('08:00'), 'amount_ml': 65, 'notes': 'left only'}
            result = upgraded.put('/api/expresses/1', json=body).json()

        expected = express_row(1, utc('07:45'), 65, 'left only', ended_at=utc('08:00'))
        assert result == expected


@contextmanager
def open_app(db_path: str, email: str = 'a@example.com') -> Iterator[TestClient]:
    '''
    The app on this database file with a signed-in client. The user takes over the pre-accounts
    baby when the file has one (as the owner does on first sign-in), else gets a new baby.
    '''
    with TestClient(create_app(db_path), headers={'Origin': origin()}) as client:
        store   = client.app.state.store
        user_id = int(str(store.upsert_user(f'sub-{email}', email, email.split('@')[0])['id']))
        member  = store.memberships(user_id)
        baby_id = int(str(member[0]['baby_id'])) if member else store.claim_legacy_baby(user_id)
        if baby_id is None:
            baby_id = int(str(store.create_baby('A')['id']))
            store.add_member(user_id, baby_id)
        token = secrets.token_urlsafe(32)
        store.create_session(auth.sha256(token), user_id, baby_id, db.utcnow() + timedelta(days=1))
        client.cookies.set(auth.COOKIE, token)
        yield client


# The database exactly as the release before accounts left it (db.SCHEMA + db.MIGRATION at that commit).
# Frozen here on purpose: it must keep describing databases already in use.
PRE_ACCOUNTS_SCHEMA = '''
CREATE SEQUENCE IF NOT EXISTS sleeps_id;
CREATE SEQUENCE IF NOT EXISTS feeds_id;
CREATE SEQUENCE IF NOT EXISTS nappies_id;
CREATE SEQUENCE IF NOT EXISTS weights_id;

CREATE TABLE IF NOT EXISTS sleeps (
    id         BIGINT PRIMARY KEY DEFAULT nextval('sleeps_id'),
    started_at TIMESTAMP NOT NULL,
    ended_at   TIMESTAMP,
    notes      VARCHAR NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS feeds (
    id              BIGINT PRIMARY KEY DEFAULT nextval('feeds_id'),
    kind            VARCHAR NOT NULL CHECK (kind IN ('bottle', 'breast')),
    started_at      TIMESTAMP NOT NULL,
    ended_at        TIMESTAMP,
    amount_ml       INTEGER,
    weight_before_g INTEGER,
    weight_after_g  INTEGER,
    notes           VARCHAR NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nappies (
    id         BIGINT PRIMARY KEY DEFAULT nextval('nappies_id'),
    logged_at         TIMESTAMP NOT NULL,
    wet        BOOLEAN NOT NULL DEFAULT false,
    dirty      BOOLEAN NOT NULL DEFAULT false,
    wet_size   VARCHAR CHECK (wet_size IN ('light', 'heavy')),
    dirty_size VARCHAR CHECK (dirty_size IN ('small', 'big')),
    notes      VARCHAR NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS weights (
    id    BIGINT PRIMARY KEY DEFAULT nextval('weights_id'),
    logged_at    TIMESTAMP NOT NULL,
    grams INTEGER NOT NULL,
    notes VARCHAR NOT NULL DEFAULT ''
);
CREATE SEQUENCE IF NOT EXISTS expresses_id;

CREATE TABLE IF NOT EXISTS expresses (
    id        BIGINT PRIMARY KEY DEFAULT nextval('expresses_id'),
    logged_at TIMESTAMP NOT NULL,
    amount_ml INTEGER NOT NULL,
    notes     VARCHAR NOT NULL DEFAULT ''
);

ALTER TABLE sleeps ADD COLUMN IF NOT EXISTS paused_seconds INTEGER DEFAULT 0;
ALTER TABLE sleeps ADD COLUMN IF NOT EXISTS paused_at      TIMESTAMP;
ALTER TABLE feeds  ADD COLUMN IF NOT EXISTS paused_seconds INTEGER DEFAULT 0;
ALTER TABLE feeds  ADD COLUMN IF NOT EXISTS paused_at      TIMESTAMP;
ALTER TABLE feeds  ADD COLUMN IF NOT EXISTS left_seconds   INTEGER;
ALTER TABLE feeds  ADD COLUMN IF NOT EXISTS right_seconds  INTEGER;
ALTER TABLE feeds  ADD COLUMN IF NOT EXISTS active_side    VARCHAR;
ALTER TABLE feeds  ADD COLUMN IF NOT EXISTS side_since     TIMESTAMP;
-- DuckDB cannot add a column with a CHECK constraint: on upgraded databases the model alone validates it.
ALTER TABLE nappies ADD COLUMN IF NOT EXISTS wet_size VARCHAR;
-- An express session timed like a feed. started_at NULL: a session logged at one moment (logged_at),
-- as every row was before the timer. Timed rows keep logged_at = started_at, and hold amount_ml 0
-- until an amount is given (the column is NOT NULL); the model reads that 0 as "no amount yet".
ALTER TABLE expresses ADD COLUMN IF NOT EXISTS started_at     TIMESTAMP;
ALTER TABLE expresses ADD COLUMN IF NOT EXISTS ended_at       TIMESTAMP;
ALTER TABLE expresses ADD COLUMN IF NOT EXISTS paused_seconds INTEGER DEFAULT 0;
ALTER TABLE expresses ADD COLUMN IF NOT EXISTS paused_at      TIMESTAMP;
-- What was in the bottle of a bottle feed (amount_ml is what the baby took of it). NULL: not recorded,
-- as on every feed from before the column existed. It is never part of intake.
ALTER TABLE feeds  ADD COLUMN IF NOT EXISTS bottle_ml      INTEGER;

-- The Settings page's figures for unweighed breast feeds, as a history: a feed uses the latest row
-- with effective_from <= its start (NULL: from the beginning). No rows: nothing is overridden.
CREATE SEQUENCE IF NOT EXISTS breast_settings_id;

CREATE TABLE IF NOT EXISTS breast_settings (
    id                     BIGINT PRIMARY KEY DEFAULT nextval('breast_settings_id'),
    effective_from         TIMESTAMP,
    default_ml             INTEGER,
    manual_rate_ml_per_min DOUBLE,
    created_at             TIMESTAMP NOT NULL
);

-- Reminders: a recurring task ("bath, every 2 days at 08:00") and each time it was ticked off.
-- every + unit is the cadence (unit 'once': one occurrence, on on_date 'YYYY-MM-DD' at at_time);
-- at_time ('HH:MM') and tz (IANA) are wall-clock, so the due moments are
-- worked out on read (babytracker/reminders.py), never stored. anchor_at is where the schedule starts
-- counting from: creation, or the last time the cadence was changed or the reminder resumed.
CREATE SEQUENCE IF NOT EXISTS reminders_id;
CREATE SEQUENCE IF NOT EXISTS reminder_completions_id;

CREATE TABLE IF NOT EXISTS reminders (
    id          BIGINT PRIMARY KEY DEFAULT nextval('reminders_id'),
    title       VARCHAR NOT NULL,
    description VARCHAR NOT NULL DEFAULT '',
    every       INTEGER NOT NULL,
    unit        VARCHAR NOT NULL CHECK (unit IN ('hours', 'days', 'weeks', 'once')),
    at_time     VARCHAR,
    on_date     VARCHAR,
    tz          VARCHAR NOT NULL,
    icon        VARCHAR NOT NULL DEFAULT 'bell',
    colour      VARCHAR NOT NULL DEFAULT 'neutral',
    active      BOOLEAN NOT NULL DEFAULT true,
    anchor_at   TIMESTAMP NOT NULL,
    created_at  TIMESTAMP NOT NULL
);

-- due_at is the occurrence the tick counted for (ticking early satisfies the upcoming one).
CREATE TABLE IF NOT EXISTS reminder_completions (
    id           BIGINT PRIMARY KEY DEFAULT nextval('reminder_completions_id'),
    reminder_id  BIGINT NOT NULL,
    completed_at TIMESTAMP NOT NULL,
    due_at       TIMESTAMP
);
'''

PRE_ACCOUNTS_ROWS = '''
INSERT INTO expresses (logged_at, amount_ml, notes) VALUES ('2026-03-10 08:00:00', 60, 'left only');
INSERT INTO breast_settings (effective_from, default_ml, manual_rate_ml_per_min, created_at)
    VALUES ('2026-03-11 00:00:00', 35, NULL, '2026-03-09 10:00:00');
INSERT INTO reminders (title, every, unit, at_time, tz, anchor_at, created_at)
    VALUES ('Bath', 2, 'days', '08:00', 'UTC', '2026-03-09 08:00:00', '2026-03-09 08:00:00');
INSERT INTO reminder_completions (reminder_id, completed_at, due_at)
    VALUES (1, '2026-03-10 08:05:00', '2026-03-10 08:00:00');
'''

BABY_TABLES = ('sleeps', 'feeds', 'nappies', 'weights', 'expresses', 'breast_settings', 'reminders')


def build_pre_accounts_database(path: str) -> None:
    with duckdb.connect(path) as conn:
        conn.execute(PRE_ACCOUNTS_SCHEMA)
        conn.execute(OLD_ROWS)
        conn.execute(PRE_ACCOUNTS_ROWS)


def stored(path: str) -> dict[str, object]:
    'Every row of every table that belongs to a baby, plus the babies, read straight from the file'
    with duckdb.connect(path) as conn:
        result: dict[str, object] = {t: conn.execute(f'SELECT * FROM {t} ORDER BY id').fetchall() for t in BABY_TABLES}
        result['completions'] = conn.execute('SELECT * FROM reminder_completions ORDER BY id').fetchall()
        result['babies']      = conn.execute('SELECT count(*) FROM babies').fetchall()
        result['legacy']      = conn.execute('SELECT value FROM app_meta WHERE key = ?', [LEGACY_KEY]).fetchall()
    return result


def owners(path: str) -> dict[str, set[object]]:
    'The distinct baby_id of each table: one baby owns everything when every set has that one id'
    with duckdb.connect(path) as conn:
        return {t: {r[0] for r in conn.execute(f'SELECT baby_id FROM {t}').fetchall()} for t in BABY_TABLES}


class TestLegacyBaby:
    @pytest.mark.parametrize('build', [build_old_database, build_pre_accounts_database])
    def test_every_row_is_assigned_to_one_baby(self, db_path, build):
        build(db_path)
        Store(db_path).close()
        result = owners(db_path)

        legacy = {1}
        expected = {t: legacy for t in BABY_TABLES}
        for table in ('expresses', 'breast_settings', 'reminders'):
            if build is build_old_database:
                expected[table] = set()
        assert result == expected

    @pytest.mark.parametrize('build', [build_old_database, build_pre_accounts_database])
    def test_owner_is_served_the_old_rows_unchanged(self, db_path, clock, build):
        build(db_path)
        with open_app(db_path) as owner:
            result = owner.get('/api/events', params=WINDOW).json()

        expected = old_rows_as_served_now()
        if build is build_pre_accounts_database:
            expected['expresses'] = [express_row(1, utc('08:00'), 60, 'left only')]
        assert result == expected

    def test_pre_accounts_reminders_and_settings_are_served_to_the_owner(self, db_path, clock):
        build_pre_accounts_database(db_path)
        with open_app(db_path) as owner:
            reminders = [r['title'] for r in owner.get('/api/reminders').json()]
            history   = [r['default_ml'] for r in owner.get('/api/settings/breast-estimate').json()['history']]
        result = (reminders, history)

        expected = (['Bath'], [35])
        assert result == expected

    @pytest.mark.parametrize('build', [build_old_database, build_pre_accounts_database])
    def test_opening_twice_changes_nothing_and_makes_one_legacy_baby(self, db_path, build):
        build(db_path)
        Store(db_path).close()
        first = stored(db_path)
        Store(db_path).close()
        Store(db_path).close()
        result = stored(db_path)

        assert result == first
        assert (result['babies'], result['legacy']) == ([(1,)], [('1',)])

    def test_no_row_is_lost_by_the_upgrade(self, db_path):
        build_pre_accounts_database(db_path)
        with duckdb.connect(db_path) as conn:
            before = {t: conn.execute(f'SELECT count(*) FROM {t}').fetchone() for t in (*BABY_TABLES, 'reminder_completions')}
        Store(db_path).close()
        with duckdb.connect(db_path) as conn:
            result = {t: conn.execute(f'SELECT count(*) FROM {t}').fetchone() for t in before}

        assert result == before

    def test_fresh_database_has_no_legacy_baby(self, db_path):
        Store(db_path).close()
        result = stored(db_path)

        assert (result['babies'], result['legacy']) == ([(0,)], [])


class TestAdminSignInClaimsLegacyBaby:
    def sign_in_through_callback(self, client, monkeypatch, sub: str, email: str):
        'The real /auth/login + /auth/callback flow, with only the two Google calls replaced'
        secret_file = Path(tempfile.mkdtemp()) / 'google_client_secret'
        secret_file.write_text('secret\n')
        monkeypatch.setenv('GOOGLE_CLIENT_SECRET_FILE', str(secret_file))
        monkeypatch.setattr(auth, 'exchange_code', lambda code, verifier, cfg: 'id-token')
        monkeypatch.setattr(auth, 'verify_id_token', lambda token, nonce, cfg: {'sub': sub, 'email': email, 'name': sub})
        login = client.get('/auth/login', follow_redirects=False)
        state = login.headers['location'].split('state=')[1].split('&')[0]
        # TestClient speaks HTTP, so a Secure cookie is not replayed automatically; copy it by hand.
        client.cookies.set(auth.LOGIN_COOKIE, login.cookies[auth.LOGIN_COOKIE])
        done  = client.get('/auth/callback', params={'code': 'c', 'state': state}, follow_redirects=False)
        assert done.status_code == 302, done.text
        client.cookies.clear()
        client.cookies.set(auth.COOKIE, done.cookies[auth.COOKIE])
        return client

    def test_admin_gets_the_old_rows_and_a_second_user_gets_nothing(self, db_path, clock, monkeypatch):
        build_old_database(db_path)
        with TestClient(create_app(db_path), headers={'Origin': origin()}) as client:
            client.app.state.store.add_admin('Owner@Example.com')
            self.sign_in_through_callback(client, monkeypatch, 'sub-owner', 'owner@example.com')
            owner_view = client.get('/api/events', params=WINDOW).json()
            self.sign_in_through_callback(client, monkeypatch, 'sub-other', 'other@example.com')
            other_status = client.get('/api/events', params=WINDOW).status_code
        result = (owner_view, other_status)

        expected = (old_rows_as_served_now(), 409)
        assert result == expected

    def test_second_user_cannot_switch_to_the_legacy_baby(self, db_path, clock, monkeypatch):
        build_old_database(db_path)
        with TestClient(create_app(db_path), headers={'Origin': origin()}) as client:
            client.app.state.store.add_admin('Owner@Example.com')
            self.sign_in_through_callback(client, monkeypatch, 'sub-other', 'other@example.com')
            status = client.put('/api/session/baby', json={'baby_id': 1}).status_code
            events = client.get('/api/events', params=WINDOW).status_code
        result = (status in (403, 404), events)

        expected = (True, 409)
        assert result == expected
