'DuckDB storage: one shared connection guarded by a lock (DuckDB is single-writer).'

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

Row = dict[str, object]

# All TIMESTAMP columns hold naive UTC. They are converted at this boundary:
# aware -> naive UTC on the way in, naive -> aware UTC on the way out.
SCHEMA = '''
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
'''

# Upgrades a database made by an earlier version, in place, at every startup. Additive only and
# safe to repeat: existing rows are never rewritten, they just read the new columns' defaults
# (DuckDB cannot add a NOT NULL column, so these are nullable and the models coerce NULL).
MIGRATION = '''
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

-- Accounts and sharing. A baby owns its rows; users reach babies through memberships (one role:
-- member). Only sha256 hashes of invite, session and login-state tokens are stored.
-- baby_id stays nullable in the schema (DuckDB cannot SET NOT NULL on tables with a primary key):
-- the Store always writes it, and backfills any legacy NULL rows at startup.
CREATE SEQUENCE IF NOT EXISTS users_id;
CREATE SEQUENCE IF NOT EXISTS babies_id;
CREATE SEQUENCE IF NOT EXISTS invites_id;

CREATE TABLE IF NOT EXISTS users (
    id         BIGINT PRIMARY KEY DEFAULT nextval('users_id'),
    sub        VARCHAR UNIQUE NOT NULL,
    email      VARCHAR,
    name       VARCHAR,
    created_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS babies (
    id         BIGINT PRIMARY KEY DEFAULT nextval('babies_id'),
    name       VARCHAR NOT NULL,
    created_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS memberships (
    user_id    BIGINT,
    baby_id    BIGINT,
    created_at TIMESTAMP,
    PRIMARY KEY (user_id, baby_id)
);

CREATE TABLE IF NOT EXISTS invites (
    id         BIGINT PRIMARY KEY DEFAULT nextval('invites_id'),
    token_hash VARCHAR UNIQUE NOT NULL,
    baby_id    BIGINT NOT NULL,
    created_by BIGINT NOT NULL,
    created_at TIMESTAMP,
    expires_at TIMESTAMP NOT NULL,
    used_at    TIMESTAMP,
    used_by    BIGINT,
    revoked_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash VARCHAR PRIMARY KEY,
    user_id    BIGINT NOT NULL,
    baby_id    BIGINT,
    created_at TIMESTAMP,
    expires_at TIMESTAMP NOT NULL
);

-- invite_token is a legacy column: the invite is now carried through sign-in in an HttpOnly cookie,
-- so no bearer token is ever written to the database file (only sha256 hashes are, as above).
CREATE TABLE IF NOT EXISTS login_states (
    state_hash    VARCHAR PRIMARY KEY,
    code_verifier VARCHAR,
    nonce         VARCHAR,
    invite_token  VARCHAR,
    created_at    TIMESTAMP,
    expires_at    TIMESTAMP
);

CREATE TABLE IF NOT EXISTS admins (
    email      VARCHAR PRIMARY KEY,
    created_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS app_meta (
    key   VARCHAR PRIMARY KEY,
    value VARCHAR
);

ALTER TABLE sleeps          ADD COLUMN IF NOT EXISTS baby_id BIGINT;
ALTER TABLE feeds           ADD COLUMN IF NOT EXISTS baby_id BIGINT;
ALTER TABLE nappies         ADD COLUMN IF NOT EXISTS baby_id BIGINT;
ALTER TABLE weights         ADD COLUMN IF NOT EXISTS baby_id BIGINT;
ALTER TABLE expresses       ADD COLUMN IF NOT EXISTS baby_id BIGINT;
ALTER TABLE breast_settings ADD COLUMN IF NOT EXISTS baby_id BIGINT;
ALTER TABLE reminders       ADD COLUMN IF NOT EXISTS baby_id BIGINT;

-- Tenancy lookups and the per-baby row caps below scan by baby_id; these keep both cheap.
CREATE INDEX IF NOT EXISTS sleeps_baby_id          ON sleeps(baby_id);
CREATE INDEX IF NOT EXISTS feeds_baby_id           ON feeds(baby_id);
CREATE INDEX IF NOT EXISTS nappies_baby_id         ON nappies(baby_id);
CREATE INDEX IF NOT EXISTS weights_baby_id         ON weights(baby_id);
CREATE INDEX IF NOT EXISTS expresses_baby_id       ON expresses(baby_id);
-- The Settings page weight-gain target: ordered week bands (start_week..end_week at grams_per_week).
CREATE TABLE IF NOT EXISTS weight_targets (
    baby_id        BIGINT,
    position       INTEGER,
    start_week     INTEGER,
    end_week       INTEGER,
    grams_per_week INTEGER,
    created_at     TIMESTAMP
);

CREATE INDEX IF NOT EXISTS breast_settings_baby_id ON breast_settings(baby_id);
CREATE INDEX IF NOT EXISTS reminders_baby_id       ON reminders(baby_id);
CREATE INDEX IF NOT EXISTS memberships_baby_id     ON memberships(baby_id);
CREATE INDEX IF NOT EXISTS memberships_user_id     ON memberships(user_id);
CREATE INDEX IF NOT EXISTS invites_baby_id         ON invites(baby_id);
CREATE INDEX IF NOT EXISTS login_states_expires_at ON login_states(expires_at);
CREATE INDEX IF NOT EXISTS sessions_user_id        ON sessions(user_id);

-- Per-baby home location and cached hourly weather. Hour timestamps are naive UTC; day keys are
-- local dates (YYYY-MM-DD) in the home timezone. Only additive tables: old databases gain them on open.
CREATE TABLE IF NOT EXISTS weather_locations (
    baby_id      BIGINT PRIMARY KEY,
    place_id     BIGINT,
    name         VARCHAR NOT NULL,
    admin1       VARCHAR,
    country      VARCHAR,
    country_code VARCHAR,
    latitude     DOUBLE NOT NULL,
    longitude    DOUBLE NOT NULL,
    timezone     VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS weather_hours (
    baby_id       BIGINT NOT NULL,
    hour          TIMESTAMP NOT NULL,
    temperature_c DOUBLE,
    humidity_pct  DOUBLE,
    is_day        BOOLEAN,
    source        VARCHAR NOT NULL,
    fetched_at    TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS weather_days (
    baby_id    BIGINT NOT NULL,
    day        VARCHAR NOT NULL,
    sunrise    TIMESTAMP,
    sunset     TIMESTAMP,
    source     VARCHAR NOT NULL,
    fetched_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS weather_sync (
    baby_id    BIGINT NOT NULL,
    key        VARCHAR NOT NULL,
    fetched_at TIMESTAMP NOT NULL,
    ok         BOOLEAN NOT NULL
);

CREATE INDEX IF NOT EXISTS weather_hours_baby_hour ON weather_hours(baby_id, hour);
CREATE INDEX IF NOT EXISTS weather_days_baby_day   ON weather_days(baby_id, day);
CREATE INDEX IF NOT EXISTS weather_sync_baby_key   ON weather_sync(baby_id, key);
'''

TIMED_TABLES   = ('sleeps', 'feeds', 'expresses')
INSTANT_TABLES = ('nappies', 'weights')
TABLES         = TIMED_TABLES + INSTANT_TABLES
# An express logged at one moment has neither started_at nor ended_at, and is not in progress.
IN_PROGRESS    = 'started_at IS NOT NULL AND ended_at IS NULL'
SETTINGS_TABLE = 'breast_settings'
REMINDERS      = 'reminders'
COMPLETIONS    = 'reminder_completions'
# Tables whose rows carry baby_id themselves (reminder_completions is reached through its reminder).
BABY_TABLES    = TABLES + (SETTINGS_TABLE, REMINDERS)
LEGACY_KEY     = 'legacy_baby_id'

# Hard limits so one self-registered account cannot exhaust the shared single-writer service or its
# disk. They are deliberately generous for a real family and far below the numbers a flood needs.
MAX_ROWS_PER_BABY      = 50_000              # per entry table (sleeps, feeds, nappies, weights, expresses)
MAX_REMINDERS_PER_BABY = 200
MAX_SETTINGS_PER_BABY  = 200
MAX_INVITES_PER_BABY   = 20                  # open (unused, unrevoked, unexpired) invites at once
MAX_BABIES_PER_USER    = 50
MAX_LOGIN_STATES       = 1_000               # pending sign-ins kept at once
MAX_MEMBERSHIPS        = 100                 # rows listed by memberships(); above MAX_BABIES_PER_USER
INVITE_RETENTION_DAYS  = 7                   # used/revoked/expired invites are deleted after this


class LastMemberError(Exception):
    'The last remaining member of a baby cannot leave or be removed'


class QuotaExceededError(Exception):
    'A per-baby or per-user hard limit was reached'


def utcnow() -> datetime:
    'Current time, truncated to whole seconds'
    return datetime.now(timezone.utc).replace(microsecond=0)


def _to_db(value: object) -> object:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _from_db(value: object) -> object:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc)
    return value


class Store:
    'Thin data-access layer. Table names only ever come from the TABLES constants.'

    def __init__(self, path: str) -> None:
        if path != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock  = threading.RLock()
        self._conn = duckdb.connect(path)
        self._conn.execute(SCHEMA)
        self._conn.execute(MIGRATION)
        self._backfill_legacy_baby()
        self.purge_login_states(utcnow())
        self.purge_invites(utcnow())

    def _backfill_legacy_baby(self) -> None:
        'Give rows from before accounts (NULL baby_id) to one baby, created once. Safe to repeat.'
        with self.lock:
            orphaned = any(
                self.query(f'SELECT 1 AS x FROM {t} WHERE baby_id IS NULL LIMIT 1') for t in BABY_TABLES
            )
            if not orphaned:
                return
            found = self.query('SELECT value FROM app_meta WHERE key = ?', [LEGACY_KEY])
            if found:
                baby_id = int(str(found[0]['value']))
            else:
                baby_id = int(str(self.create_baby('Baby')['id']))
                self.query('INSERT INTO app_meta (key, value) VALUES (?, ?)', [LEGACY_KEY, str(baby_id)])
            for table in BABY_TABLES:
                self.query(f'UPDATE {table} SET baby_id = ? WHERE baby_id IS NULL', [baby_id])

    def close(self) -> None:
        with self.lock:
            self._conn.close()

    def query(self, sql: str, params: list[object] | None = None) -> list[Row]:
        with self.lock:
            cursor  = self._conn.execute(sql, [_to_db(p) for p in params or []])
            columns = [d[0] for d in cursor.description or []]
            rows    = cursor.fetchall()
        return [{c: _from_db(v) for c, v in zip(columns, row)} for row in rows]

    def _owns_reminder(self, baby_id: int, reminder_id: int) -> bool:
        return bool(self.query(f'SELECT 1 AS x FROM {REMINDERS} WHERE id = ? AND baby_id = ?', [reminder_id, baby_id]))

    def _check_quota(self, baby_id: int, table: str) -> None:
        'Reject a row that would take a baby past one of its hard limits.'
        limit = {REMINDERS: MAX_REMINDERS_PER_BABY, SETTINGS_TABLE: MAX_SETTINGS_PER_BABY}.get(
            table, MAX_ROWS_PER_BABY if table in TABLES else None
        )
        if limit is None:
            return
        count = int(str(self.query(f'SELECT count(*) AS n FROM {table} WHERE baby_id = ?', [baby_id])[0]['n']))
        if count >= limit:
            raise QuotaExceededError(f'{table} limit of {limit} rows per baby reached')

    def insert(self, baby_id: int, table: str, values: Row) -> Row:
        'Insert a row for this baby. A completion of a reminder this baby does not own raises LookupError.'
        if table == COMPLETIONS:
            if not self._owns_reminder(baby_id, int(str(values['reminder_id']))):
                raise LookupError(f'reminder {values["reminder_id"]} not found')
        else:
            values = {**values, 'baby_id': baby_id}
        self._check_quota(baby_id, table)
        columns = ', '.join(values)
        marks   = ', '.join('?' for _ in values)
        return self.query(f'INSERT INTO {table} ({columns}) VALUES ({marks}) RETURNING *', list(values.values()))[0]

    def _owned(self, baby_id: int, table: str) -> tuple[str, list[object]]:
        'WHERE clause (on id) and its leading params restricting a table to one baby'
        if table == COMPLETIONS:
            return f'id = ? AND reminder_id IN (SELECT id FROM {REMINDERS} WHERE baby_id = ?)', [baby_id]
        return 'id = ? AND baby_id = ?', [baby_id]

    def update(self, baby_id: int, table: str, row_id: int, values: Row) -> Row | None:
        assignments = ', '.join(f'{c} = ?' for c in values)
        where, _    = self._owned(baby_id, table)
        rows        = self.query(f'UPDATE {table} SET {assignments} WHERE {where} RETURNING *', [*values.values(), row_id, baby_id])
        return rows[0] if rows else None

    def delete(self, baby_id: int, table: str, row_id: int) -> bool:
        where, _ = self._owned(baby_id, table)
        return bool(self.query(f'DELETE FROM {table} WHERE {where} RETURNING id', [row_id, baby_id]))

    def get(self, baby_id: int, table: str, row_id: int) -> Row | None:
        where, _ = self._owned(baby_id, table)
        rows     = self.query(f'SELECT * FROM {table} WHERE {where}', [row_id, baby_id])
        return rows[0] if rows else None

    def in_progress(self, baby_id: int, table: str) -> Row | None:
        'The open (started, no end time) row of a timed table, if any'
        rows = self.query(f'SELECT * FROM {table} WHERE baby_id = ? AND {IN_PROGRESS} ORDER BY started_at DESC LIMIT 1', [baby_id])
        return rows[0] if rows else None

    def latest(self, baby_id: int, table: str, column: str, where: str = 'true') -> Row | None:
        sql  = f'SELECT * FROM {table} WHERE baby_id = ? AND ({where}) ORDER BY {column} DESC LIMIT 1'
        rows = self.query(sql, [baby_id])
        return rows[0] if rows else None

    def overlapping(self, baby_id: int, table: str, start: datetime, end: datetime) -> list[Row]:
        'Timed rows that overlap [start, end); in-progress rows count as still running'
        sql = f'SELECT * FROM {table} WHERE baby_id = ? AND started_at < ? AND (ended_at IS NULL OR ended_at > ?) ORDER BY started_at'
        return self.query(sql, [baby_id, end, start])

    def weighed_breast_feeds(self, baby_id: int) -> list[Row]:
        'Finished breast feeds weighed before and after, whenever they were'
        where = "kind = 'breast' AND ended_at IS NOT NULL AND weight_before_g IS NOT NULL AND weight_after_g IS NOT NULL"
        return self.query(f'SELECT * FROM feeds WHERE baby_id = ? AND {where}', [baby_id])

    def weight_targets(self, baby_id: int) -> list[Row]:
        'The baby weight-gain target bands, in order'
        return self.query('SELECT * FROM weight_targets WHERE baby_id = ? ORDER BY position', [baby_id])

    def replace_weight_targets(self, baby_id: int, rows: list[Row]) -> None:
        'Replace all of the baby target bands with the given ones (none: clear)'
        now = utcnow()
        with self.lock:
            self._conn.execute('BEGIN')
            try:
                self.query('DELETE FROM weight_targets WHERE baby_id = ?', [baby_id])
                for position, row in enumerate(rows):
                    self.query(
                        'INSERT INTO weight_targets VALUES (?, ?, ?, ?, ?, ?)',
                        [baby_id, position, row['start_week'], row['end_week'], row['grams_per_week'], now],
                    )
                self._conn.execute('COMMIT')
            except Exception:
                self._conn.execute('ROLLBACK')
                raise

    def first_weight(self, baby_id: int) -> Row | None:
        'The earliest weigh-in of the baby, if any'
        rows = self.query('SELECT logged_at, grams FROM weights WHERE baby_id = ? ORDER BY logged_at, id LIMIT 1', [baby_id])
        return rows[0] if rows else None

    def breast_settings(self, baby_id: int) -> list[Row]:
        'Every saved settings row of the baby, in the order they take effect (same moment: in the order saved)'
        return self.query(f'SELECT * FROM {SETTINGS_TABLE} WHERE baby_id = ? ORDER BY effective_from NULLS FIRST, id', [baby_id])

    def replace_breast_settings(self, baby_id: int, values: Row | None) -> None:
        'Drop the baby settings history, leaving the one given row (or none) in its place'
        with self.lock:
            self._conn.execute('BEGIN')
            try:
                self.query(f'DELETE FROM {SETTINGS_TABLE} WHERE baby_id = ?', [baby_id])
                if values is not None:
                    self.insert(baby_id, SETTINGS_TABLE, values)
                self._conn.execute('COMMIT')
            except Exception:
                self._conn.execute('ROLLBACK')
                raise

    def reminders(self, baby_id: int) -> list[Row]:
        return self.query(f'SELECT * FROM {REMINDERS} WHERE baby_id = ? ORDER BY id', [baby_id])

    def completions(self, baby_id: int, reminder_id: int, limit: int) -> list[Row]:
        'The ticks of one reminder of the baby, newest first'
        sql = f'''
            SELECT c.* FROM {COMPLETIONS} c JOIN {REMINDERS} r ON r.id = c.reminder_id
            WHERE c.reminder_id = ? AND r.baby_id = ? ORDER BY c.completed_at DESC, c.id DESC LIMIT ?
        '''
        return self.query(sql, [reminder_id, baby_id, limit])

    def reminder_progress(self, baby_id: int) -> dict[object, Row]:
        '''
        What the ticks of each reminder come to, by reminder id, in one query: the latest tick, and
        of the ticks since the schedule's anchor the latest and the furthest occurrence ticked.
        '''
        sql = f'''
            SELECT c.reminder_id,
                   max(c.completed_at)                                               AS last_completed_at,
                   arg_max(c.id, c.completed_at)                                     AS last_id,
                   max(c.completed_at) FILTER (WHERE c.completed_at >= r.anchor_at)  AS counted_at,
                   max(c.due_at)       FILTER (WHERE c.completed_at >= r.anchor_at)  AS counted_due_at
            FROM {COMPLETIONS} c JOIN {REMINDERS} r ON r.id = c.reminder_id
            WHERE r.baby_id = ?
            GROUP BY c.reminder_id
        '''
        return {row['reminder_id']: row for row in self.query(sql, [baby_id])}

    def delete_reminder(self, baby_id: int, reminder_id: int) -> bool:
        'Drop a reminder together with its ticks'
        with self.lock:
            self._conn.execute('BEGIN')
            try:
                found = self._owns_reminder(baby_id, reminder_id)
                if found:
                    self.query(f'DELETE FROM {COMPLETIONS} WHERE reminder_id = ?', [reminder_id])
                    self.delete(baby_id, REMINDERS, reminder_id)
                self._conn.execute('COMMIT')
            except Exception:
                self._conn.execute('ROLLBACK')
                raise
        return found

    def between(self, baby_id: int, table: str, start: datetime, end: datetime) -> list[Row]:
        'Instant rows with start <= logged_at < end'
        sql = f'SELECT * FROM {table} WHERE baby_id = ? AND logged_at >= ? AND logged_at < ? ORDER BY logged_at'
        return self.query(sql, [baby_id, start, end])

    def earliest_timestamp(self, baby_id: int) -> datetime | None:
        sql = '''
            SELECT min(t) AS t FROM (
                SELECT min(started_at) AS t FROM sleeps WHERE baby_id = ?
                UNION ALL SELECT min(started_at) FROM feeds WHERE baby_id = ?
                UNION ALL SELECT min(logged_at) FROM nappies WHERE baby_id = ?
                UNION ALL SELECT min(logged_at) FROM weights WHERE baby_id = ?
                UNION ALL SELECT min(logged_at) FROM expresses WHERE baby_id = ?
            )
        '''
        value = self.query(sql, [baby_id] * 5)[0]['t']
        return value if isinstance(value, datetime) else None

    # ---- weather ----

    def weather_location(self, baby_id: int) -> Row | None:
        'The baby home weather location, if one was chosen'
        rows = self.query('SELECT * FROM weather_locations WHERE baby_id = ?', [baby_id])
        return rows[0] if rows else None

    def _clear_weather(self, baby_id: int) -> None:
        for table in ('weather_hours', 'weather_days', 'weather_sync'):
            self.query(f'DELETE FROM {table} WHERE baby_id = ?', [baby_id])

    def save_weather_location(self, baby_id: int, values: Row | None) -> None:
        'Save or clear the baby home location; a new place or a move drops that baby cached weather'
        with self.lock:
            self._conn.execute('BEGIN')
            try:
                old = self.weather_location(baby_id)
                if values is None or old is None:
                    moved = True
                else:
                    moved = any(old[field] != values.get(field) for field in ('latitude', 'longitude', 'timezone'))
                if moved:
                    self._clear_weather(baby_id)
                self.query('DELETE FROM weather_locations WHERE baby_id = ?', [baby_id])
                if values is not None:
                    columns = ('place_id', 'name', 'admin1', 'country', 'country_code', 'latitude', 'longitude', 'timezone')
                    marks   = ', '.join('?' for _ in columns)
                    self.query(
                        f'INSERT INTO weather_locations (baby_id, {", ".join(columns)}) VALUES (?, {marks})',
                        [baby_id, *(values[column] for column in columns)],
                    )
                self._conn.execute('COMMIT')
            except Exception:
                self._conn.execute('ROLLBACK')
                raise

    def weather_hours(self, baby_id: int, start: datetime, end: datetime) -> list[Row]:
        'Stored weather hours of the baby with start <= hour < end, in time order'
        sql = 'SELECT * FROM weather_hours WHERE baby_id = ? AND hour >= ? AND hour < ? ORDER BY hour'
        return self.query(sql, [baby_id, start, end])

    def replace_weather_hours(self, baby_id: int, start: datetime, end: datetime, rows: list[Row]) -> None:
        'Replace the baby weather hours in [start, end) with the given rows'
        with self.lock:
            self._conn.execute('BEGIN')
            try:
                self.query('DELETE FROM weather_hours WHERE baby_id = ? AND hour >= ? AND hour < ?', [baby_id, start, end])
                for row in rows:
                    self.query(
                        'INSERT INTO weather_hours (baby_id, hour, temperature_c, humidity_pct, is_day, source, fetched_at) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?)',
                        [
                            baby_id, row['hour'], row['temperature_c'], row['humidity_pct'],
                            row['is_day'], row['source'], row['fetched_at'],
                        ],
                    )
                self._conn.execute('COMMIT')
            except Exception:
                self._conn.execute('ROLLBACK')
                raise

    def weather_days(self, baby_id: int, first_day: str, last_day: str) -> list[Row]:
        'Stored weather days of the baby from first_day through last_day inclusive, in date order'
        sql = 'SELECT * FROM weather_days WHERE baby_id = ? AND day >= ? AND day <= ? ORDER BY day'
        return self.query(sql, [baby_id, first_day, last_day])

    def replace_weather_days(self, baby_id: int, first_day: str, last_day: str, rows: list[Row]) -> None:
        'Replace the baby weather days from first_day through last_day inclusive with the given rows'
        with self.lock:
            self._conn.execute('BEGIN')
            try:
                self.query(
                    'DELETE FROM weather_days WHERE baby_id = ? AND day >= ? AND day <= ?',
                    [baby_id, first_day, last_day],
                )
                for row in rows:
                    self.query(
                        'INSERT INTO weather_days (baby_id, day, sunrise, sunset, source, fetched_at) VALUES (?, ?, ?, ?, ?, ?)',
                        [baby_id, row['day'], row['sunrise'], row['sunset'], row['source'], row['fetched_at']],
                    )
                self._conn.execute('COMMIT')
            except Exception:
                self._conn.execute('ROLLBACK')
                raise

    def weather_sync(self, baby_id: int, key: str) -> Row | None:
        'The last fetch record for one weather sync key of the baby'
        rows = self.query('SELECT * FROM weather_sync WHERE baby_id = ? AND key = ?', [baby_id, key])
        return rows[0] if rows else None

    def set_weather_sync(self, baby_id: int, key: str, fetched_at: datetime, ok: bool) -> None:
        'Record the outcome and time of one weather sync attempt for the baby'
        with self.lock:
            self._conn.execute('BEGIN')
            try:
                self.query('DELETE FROM weather_sync WHERE baby_id = ? AND key = ?', [baby_id, key])
                self.query(
                    'INSERT INTO weather_sync (baby_id, key, fetched_at, ok) VALUES (?, ?, ?, ?)',
                    [baby_id, key, fetched_at, ok],
                )
                self._conn.execute('COMMIT')
            except Exception:
                self._conn.execute('ROLLBACK')
                raise

    # ---- accounts ----

    def upsert_user(self, sub: str, email: str | None, name: str | None) -> Row:
        'Create the user for a Google subject, or refresh its email and name'
        with self.lock:
            found = self.query('SELECT id FROM users WHERE sub = ?', [sub])
            if found:
                return self.query('UPDATE users SET email = ?, name = ? WHERE sub = ? RETURNING *', [email, name, sub])[0]
            sql = 'INSERT INTO users (sub, email, name, created_at) VALUES (?, ?, ?, ?) RETURNING *'
            return self.query(sql, [sub, email, name, utcnow()])[0]

    def create_baby(self, name: str) -> Row:
        return self.query('INSERT INTO babies (name, created_at) VALUES (?, ?) RETURNING *', [name, utcnow()])[0]

    def add_member(self, user_id: int, baby_id: int) -> None:
        sql = 'INSERT INTO memberships (user_id, baby_id, created_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING'
        self.query(sql, [user_id, baby_id, utcnow()])

    def remove_member(self, user_id: int, baby_id: int) -> bool:
        'Drop a membership. False when not a member; raises LastMemberError for the last member.'
        with self.lock:
            if not self.is_member(user_id, baby_id):
                return False
            count = self.query('SELECT count(*) AS n FROM memberships WHERE baby_id = ?', [baby_id])[0]['n']
            if count == 1:
                raise LastMemberError(f'baby {baby_id} would have no members')
            # The removed member must not be able to rejoin with an invite they minted beforehand.
            self.query(
                'UPDATE invites SET revoked_at = ? WHERE baby_id = ? AND created_by = ? AND used_at IS NULL AND revoked_at IS NULL',
                [utcnow(), baby_id, user_id],
            )
            self.query('DELETE FROM memberships WHERE user_id = ? AND baby_id = ?', [user_id, baby_id])
            return True

    def members(self, baby_id: int) -> list[Row]:
        sql = '''
            SELECT m.user_id, u.email, u.name, m.created_at
            FROM memberships m JOIN users u ON u.id = m.user_id
            WHERE m.baby_id = ? ORDER BY m.created_at, m.user_id
        '''
        return self.query(sql, [baby_id])

    def memberships(self, user_id: int) -> list[Row]:
        sql = '''
            SELECT m.baby_id, b.name, m.created_at
            FROM memberships m JOIN babies b ON b.id = m.baby_id
            WHERE m.user_id = ? ORDER BY m.created_at, m.baby_id LIMIT ?
        '''
        return self.query(sql, [user_id, MAX_MEMBERSHIPS])

    def membership_count(self, user_id: int) -> int:
        'How many babies the user belongs to (for the per-user cap in the sign-up path)'
        return int(str(self.query('SELECT count(*) AS n FROM memberships WHERE user_id = ?', [user_id])[0]['n']))

    def is_member(self, user_id: int, baby_id: int) -> bool:
        return bool(self.query('SELECT 1 AS x FROM memberships WHERE user_id = ? AND baby_id = ?', [user_id, baby_id]))

    def create_invite(self, token_hash: str, baby_id: int, created_by: int, expires_at: datetime) -> Row:
        with self.lock:
            now = utcnow()
            self.purge_invites(now)
            open_count = int(str(self.query(
                'SELECT count(*) AS n FROM invites WHERE baby_id = ? AND used_at IS NULL AND revoked_at IS NULL AND expires_at > ?',
                [baby_id, now],
            )[0]['n']))
            if open_count >= MAX_INVITES_PER_BABY:
                raise QuotaExceededError(f'invite limit of {MAX_INVITES_PER_BABY} per baby reached')
            sql = '''
                INSERT INTO invites (token_hash, baby_id, created_by, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?) RETURNING *
            '''
            return self.query(sql, [token_hash, baby_id, created_by, now, expires_at])[0]

    def purge_invites(self, now: datetime) -> None:
        'Delete invites old enough that no state a caller can still see matters (bounded growth).'
        cutoff = now - timedelta(days=INVITE_RETENTION_DAYS)
        self.query('DELETE FROM invites WHERE expires_at <= ?', [cutoff])

    def invite_by_hash(self, token_hash: str) -> Row | None:
        'The invite with its baby name, in any state (the caller judges used, revoked, expired)'
        sql = '''
            SELECT i.*, b.name AS baby_name FROM invites i JOIN babies b ON b.id = i.baby_id
            WHERE i.token_hash = ?
        '''
        rows = self.query(sql, [token_hash])
        return rows[0] if rows else None

    def redeem_invite(self, token_hash: str, user_id: int, now: datetime) -> Row | None:
        'Use an invite once and add the user to its baby, atomically. None when unusable.'
        with self.lock:
            self._conn.execute('BEGIN')
            try:
                rows = []
                candidate = self.query('SELECT baby_id, created_by FROM invites WHERE token_hash = ?', [token_hash])
                if candidate:
                    baby_id = int(str(candidate[0]['baby_id']))
                    creator = int(str(candidate[0]['created_by']))
                    # An invite dies with its creator's membership: a removed member cannot rejoin.
                    if self.is_member(creator, baby_id):
                        sql = '''
                            UPDATE invites SET used_at = ?, used_by = ?
                            WHERE token_hash = ? AND used_at IS NULL AND revoked_at IS NULL AND expires_at > ?
                            RETURNING *
                        '''
                        rows = self.query(sql, [now, user_id, token_hash, now])
                        if rows:
                            self.add_member(user_id, int(str(rows[0]['baby_id'])))
                self._conn.execute('COMMIT')
            except Exception:
                self._conn.execute('ROLLBACK')
                raise
        return rows[0] if rows else None

    def revoke_invite(self, invite_id: int, baby_id: int) -> bool:
        'Revoke an unused, unrevoked invite of this baby'
        sql = '''
            UPDATE invites SET revoked_at = ?
            WHERE id = ? AND baby_id = ? AND used_at IS NULL AND revoked_at IS NULL RETURNING id
        '''
        return bool(self.query(sql, [utcnow(), invite_id, baby_id]))

    def open_invites(self, baby_id: int, now: datetime) -> list[Row]:
        self.purge_invites(now)
        sql = '''
            SELECT * FROM invites
            WHERE baby_id = ? AND used_at IS NULL AND revoked_at IS NULL AND expires_at > ?
            ORDER BY created_at DESC, id DESC LIMIT ?
        '''
        return self.query(sql, [baby_id, now, MAX_INVITES_PER_BABY])

    def create_session(self, token_hash: str, user_id: int, baby_id: int | None, expires_at: datetime) -> None:
        sql = 'INSERT INTO sessions (token_hash, user_id, baby_id, created_at, expires_at) VALUES (?, ?, ?, ?, ?)'
        self.query(sql, [token_hash, user_id, baby_id, utcnow(), expires_at])

    def session(self, token_hash: str, now: datetime) -> Row | None:
        rows = self.query('SELECT * FROM sessions WHERE token_hash = ? AND expires_at > ?', [token_hash, now])
        return rows[0] if rows else None

    def set_session_baby(self, token_hash: str, baby_id: int | None) -> None:
        self.query('UPDATE sessions SET baby_id = ? WHERE token_hash = ?', [baby_id, token_hash])

    def delete_session(self, token_hash: str) -> None:
        self.query('DELETE FROM sessions WHERE token_hash = ?', [token_hash])

    def save_login_state(self, state_hash: str, code_verifier: str, nonce: str, expires_at: datetime) -> None:
        'Remember a pending sign-in. Expired rows are purged and the table is capped (no bearer token is stored).'
        with self.lock:
            now = utcnow()
            self.purge_login_states(now)
            count = int(str(self.query('SELECT count(*) AS n FROM login_states')[0]['n']))
            if count >= MAX_LOGIN_STATES:
                excess = count - MAX_LOGIN_STATES + 1
                self.query(
                    'DELETE FROM login_states WHERE state_hash IN '
                    '(SELECT state_hash FROM login_states ORDER BY created_at, state_hash LIMIT ?)',
                    [excess],
                )
            sql = '''
                INSERT INTO login_states (state_hash, code_verifier, nonce, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
            '''
            self.query(sql, [state_hash, code_verifier, nonce, now, expires_at])

    def purge_login_states(self, now: datetime) -> None:
        'Forgotten pending sign-ins hold no useful state past their expiry.'
        self.query('DELETE FROM login_states WHERE expires_at <= ?', [now])

    def pop_login_state(self, state_hash: str, now: datetime) -> Row | None:
        'Single use: the state is deleted whether or not it has expired'
        rows = self.query('DELETE FROM login_states WHERE state_hash = ? RETURNING *', [state_hash])
        if not rows or rows[0]['expires_at'] <= now:  # type: ignore[operator]
            return None
        return rows[0]

    def claim_legacy_baby(self, user_id: int) -> int | None:
        'Make the user the first member of the pre-accounts baby, if it exists and has no members'
        with self.lock:
            found = self.query('SELECT value FROM app_meta WHERE key = ?', [LEGACY_KEY])
            if not found:
                return None
            baby_id = int(str(found[0]['value']))
            if self.query('SELECT 1 AS x FROM memberships WHERE baby_id = ? LIMIT 1', [baby_id]):
                return None
            self.add_member(user_id, baby_id)
            return baby_id

    def add_admin(self, email: str) -> None:
        self.query(
            'INSERT INTO admins (email, created_at) VALUES (?, ?) ON CONFLICT DO NOTHING',
            [email.strip().lower(), utcnow()],
        )

    def remove_admin(self, email: str) -> bool:
        return bool(self.query('DELETE FROM admins WHERE email = ? RETURNING email', [email.strip().lower()]))

    def admins(self) -> list[Row]:
        return self.query('SELECT email, created_at FROM admins ORDER BY email')

    def is_admin(self, email: str) -> bool:
        return bool(self.query('SELECT 1 AS x FROM admins WHERE email = ?', [email.strip().lower()]))
