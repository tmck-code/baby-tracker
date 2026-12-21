from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

import duckdb
import pytest
from fastapi.testclient import TestClient

from babytracker import api, weather

from test.helper import origin, sign_in

UTC = timezone.utc

LOC = {
    'place_id':     1,
    'name':         'Testville',
    'admin1':       None,
    'country':      'Testland',
    'country_code': 'TT',
    'latitude':     10.0,
    'longitude':    20.0,
    'timezone':     'UTC',
}
WINDOW = {'start': '2026-03-10T00:00:00Z', 'end': '2026-03-11T00:00:00Z'}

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


def epoch(moment: datetime) -> int:
    return int(moment.timestamp())


def range_payload(params: dict[str, object], *, archive: bool = False, null_dates: set[str] | None = None) -> dict[str, object]:
    'A provider forecast/archive payload covering start_date..end_date, in the UTC test location'
    start = date.fromisoformat(str(params['start_date']))
    end = date.fromisoformat(str(params['end_date']))
    nulls = null_dates or set()
    hourly_time: list[int] = []
    temperatures: list[float | None] = []
    humidities: list[float | None] = []
    flags: list[int] = []
    daily_time: list[int] = []
    sunrises: list[int | None] = []
    sunsets: list[int | None] = []
    day = start
    base = 5.0 if archive else 10.0
    while day <= end:
        midnight = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
        midnight_epoch = epoch(midnight)
        missing = day.isoformat() in nulls
        daily_time.append(midnight_epoch)
        sunrises.append(None if missing else midnight_epoch + 6 * 3600)
        sunsets.append(None if missing else midnight_epoch + 18 * 3600)
        for hour in range(24):
            hourly_time.append(midnight_epoch + hour * 3600)
            temperatures.append(None if missing else base + hour)
            humidities.append(None if missing else (40.0 if archive else 50.0) + hour)
            flags.append(1 if 6 <= hour < 18 else 0)
        day += timedelta(days=1)
    return {
        'hourly': {
            'time':                 hourly_time,
            'temperature_2m':       temperatures,
            'relative_humidity_2m': humidities,
            'is_day':               flags,
        },
        'daily': {
            'time':    daily_time,
            'sunrise': sunrises,
            'sunset':  sunsets,
        },
    }


class Provider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.fail: set[str] = set()
        self.null_dates: set[str] = set()
        self.geocode: dict[str, object] = {'results': []}

    def __call__(self, url: str, params: dict[str, object]) -> dict[str, object]:
        self.calls.append((url, dict(params)))
        if url == weather.GEOCODE_URL:
            if 'geocode' in self.fail:
                raise RuntimeError('geocoding down')
            return self.geocode
        if url == weather.FORECAST_URL:
            if 'forecast' in self.fail:
                raise RuntimeError('forecast down')
            return range_payload(params)
        if url == weather.ARCHIVE_URL:
            if 'archive' in self.fail:
                raise RuntimeError('archive down')
            return range_payload(params, archive=True, null_dates=self.null_dates)
        raise AssertionError(f'unexpected url {url}')

    def to(self, url: str) -> list[dict[str, object]]:
        return [params for called, params in self.calls if called == url]


def set_location(client: TestClient, body: dict[str, object] = LOC) -> dict[str, object]:
    response = client.put('/api/settings/weather-location', json=body)
    assert response.status_code == 200, response.text
    result: dict[str, object] = response.json()
    assert result['location'] == {key: body.get(key) for key in (
        'place_id', 'name', 'admin1', 'country', 'country_code', 'latitude', 'longitude', 'timezone',
    )}
    return result


def baby_id_of(client: TestClient, name: str = 'A') -> int:
    rows = client.app.state.store.query('SELECT id FROM babies WHERE name = ?', [name])
    return int(str(rows[0]['id']))


def count_rows(client: TestClient, table: str, baby_id: int) -> int:
    rows = client.app.state.store.query(f'SELECT count(*) AS n FROM {table} WHERE baby_id = ?', [baby_id])
    return int(str(rows[0]['n']))


class TestWeatherLocationSettings:
    def test_default_location_is_null(self, client):
        response = client.get('/api/settings/weather-location')
        assert response.status_code == 200
        assert response.json() == {'location': None}

    def test_put_round_trip_and_persisted(self, client):
        assert set_location(client) == {'location': LOC}
        assert client.get('/api/settings/weather-location').json() == {'location': LOC}
        stored = client.app.state.store.weather_location(baby_id_of(client))
        assert stored is not None
        assert stored['name'] == LOC['name']
        assert stored['latitude'] == LOC['latitude']

    @pytest.mark.parametrize('changes', [
        {'latitude': 91},
        {'latitude': -91},
        {'longitude': 181},
        {'longitude': -181},
        {'timezone': 'Not/AZone'},
        {'name': '   '},
        {'name': ''},
    ])
    def test_invalid_location_is_422(self, client, changes):
        response = client.put('/api/settings/weather-location', json={**LOC, **changes})
        assert response.status_code == 422, response.text
        assert client.get('/api/settings/weather-location').json() == {'location': None}

    def test_delete_clears_location_and_cached_weather(self, client, monkeypatch):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        client.get('/api/weather', params=WINDOW)
        baby_id = baby_id_of(client)
        assert count_rows(client, 'weather_hours', baby_id) > 0
        assert count_rows(client, 'weather_days', baby_id) > 0
        assert count_rows(client, 'weather_sync', baby_id) > 0

        response = client.delete('/api/settings/weather-location')
        assert response.status_code == 200
        assert response.json() == {'location': None}
        assert count_rows(client, 'weather_hours', baby_id) == 0
        assert count_rows(client, 'weather_days', baby_id) == 0
        assert count_rows(client, 'weather_sync', baby_id) == 0

        calls_before = len(provider.calls)
        result = client.get('/api/weather', params=WINDOW).json()
        assert result == {
            'location': None, 'start': '2026-03-10T00:00:00Z', 'end': '2026-03-11T00:00:00Z',
            'hours': [], 'days': [], 'error': False,
        }
        assert len(provider.calls) == calls_before

    def test_saving_same_location_keeps_cache_but_moving_clears_it(self, client, monkeypatch, clock):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        client.get('/api/weather', params=WINDOW)
        baby_id = baby_id_of(client)
        assert count_rows(client, 'weather_hours', baby_id) == 168
        forecast_calls = len(provider.to(weather.FORECAST_URL))

        set_location(client)
        assert count_rows(client, 'weather_hours', baby_id) == 168
        assert count_rows(client, 'weather_days', baby_id) == 7
        clock.advance(minutes=5)
        client.get('/api/weather', params=WINDOW)
        assert len(provider.to(weather.FORECAST_URL)) == forecast_calls

        moved = {**LOC, 'latitude': LOC['latitude'] + 1.0}
        set_location(client, moved)
        assert count_rows(client, 'weather_hours', baby_id) == 0
        assert count_rows(client, 'weather_days', baby_id) == 0
        assert count_rows(client, 'weather_sync', baby_id) == 0
        client.get('/api/weather', params=WINDOW)
        assert len(provider.to(weather.FORECAST_URL)) == forecast_calls + 1


class TestWeatherLocationSearch:
    def test_empty_query_returns_curated_places_without_network(self, client, monkeypatch):
        def forbidden(url: str, params: dict[str, object]) -> dict[str, object]:
            raise AssertionError('network must not be called for an empty query')

        monkeypatch.setattr(weather, 'get_json', forbidden)
        for params in ({}, {'q': ''}, {'q': '   '}):
            response = client.get('/api/weather/locations', params=params)
            assert response.status_code == 200
            results = response.json()['results']
            assert len(results) >= 20
            names = {place['name'] for place in results}
            assert {'Melbourne', 'Sydney', 'London', 'New York', 'Tokyo'} <= names
            places = {place['name']: place for place in results}
            melbourne = places['Melbourne']
            assert melbourne['place_id'] is None
            assert melbourne['timezone'] == 'Australia/Melbourne'
            assert melbourne['latitude'] == pytest.approx(-37.8136)
            assert melbourne['longitude'] == pytest.approx(144.9631)

    def test_query_calls_geocoding_and_maps_valid_results(self, client, monkeypatch):
        provider = Provider()
        provider.geocode = {
            'results': [
                {
                    'id': 42, 'name': 'Springfield', 'admin1': 'Illinois', 'country': 'United States',
                    'country_code': 'US', 'latitude': 39.8017, 'longitude': -89.6437, 'timezone': 'America/Chicago',
                },
                {'id': 7, 'name': 'Missing Timezone', 'latitude': 1.0, 'longitude': 2.0},
                {'id': 8, 'name': 'Bad Coords', 'latitude': 95.0, 'longitude': 2.0, 'timezone': 'UTC'},
                {'id': 'bad', 'name': 'Bad Id', 'latitude': 3.0, 'longitude': 4.0, 'timezone': 'UTC'},
            ],
        }
        monkeypatch.setattr(weather, 'get_json', provider)
        response = client.get('/api/weather/locations', params={'q': 'Springfield'})
        assert response.status_code == 200
        assert provider.to(weather.GEOCODE_URL) == [
            {'name': 'Springfield', 'count': 8, 'language': 'en', 'format': 'json'},
        ]
        assert response.json() == {
            'results': [
                {
                    'place_id': 42, 'name': 'Springfield', 'admin1': 'Illinois', 'country': 'United States',
                    'country_code': 'US', 'latitude': 39.8017, 'longitude': -89.6437, 'timezone': 'America/Chicago',
                },
                {
                    'place_id': None, 'name': 'Bad Id', 'admin1': None, 'country': None,
                    'country_code': None, 'latitude': 3.0, 'longitude': 4.0, 'timezone': 'UTC',
                },
            ],
        }

    def test_upstream_failure_is_503(self, client, monkeypatch):
        provider = Provider()
        provider.fail.add('geocode')
        monkeypatch.setattr(weather, 'get_json', provider)
        response = client.get('/api/weather/locations', params={'q': 'London'})
        assert response.status_code == 503
        assert 'unavailable' in response.json()['detail']

    def test_weather_routes_require_a_session(self, anon_client):
        assert anon_client.get('/api/weather/locations').status_code == 401
        assert anon_client.get('/api/settings/weather-location').status_code == 401
        assert anon_client.get('/api/weather', params=WINDOW).status_code == 401


class TestWeatherFetching:
    def test_forecast_fetch_stores_six_days_and_is_cached(self, client, monkeypatch, clock):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        response = client.get('/api/weather', params={'start': '2026-03-10T00:00:00Z', 'end': '2026-03-16T00:00:00Z'})
        assert response.status_code == 200
        data = response.json()
        assert data['error'] is False
        forecast_calls = provider.to(weather.FORECAST_URL)
        assert len(forecast_calls) == 1
        call = forecast_calls[0]
        assert call['start_date'] == '2026-03-10'
        assert call['end_date'] == '2026-03-15'
        assert call['hourly'] == 'temperature_2m,relative_humidity_2m,is_day'
        assert call['daily'] == 'sunrise,sunset'
        assert call['timezone'] == 'auto'
        assert call['timeformat'] == 'unixtime'
        assert len(data['hours']) == 144
        assert len(data['days']) == 6
        assert all(hour['source'] == 'forecast' for hour in data['hours'])
        assert data['hours'][0] == {
            'time': '2026-03-10T00:00:00Z', 'temperature_c': 10.0, 'humidity_pct': 50.0,
            'is_day': False, 'source': 'forecast',
        }
        assert data['hours'][6]['is_day'] is True
        assert data['hours'][18]['is_day'] is False
        assert data['days'][0] == {
            'date': '2026-03-10', 'sunrise': '2026-03-10T06:00:00Z', 'sunset': '2026-03-10T18:00:00Z',
            'source': 'forecast',
        }
        assert data['days'][-1]['date'] == '2026-03-15'

        clock.advance(minutes=10)
        again = client.get('/api/weather', params={'start': '2026-03-10T00:00:00Z', 'end': '2026-03-16T00:00:00Z'})
        assert again.status_code == 200
        assert len(provider.to(weather.FORECAST_URL)) == 1
        assert len(again.json()['hours']) == 144

    def test_past_days_fetch_archive_and_always_include_yesterday(self, client, monkeypatch):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        response = client.get('/api/weather', params={'start': '2026-03-06T00:00:00Z', 'end': '2026-03-09T00:00:00Z'})
        assert response.status_code == 200
        data = response.json()
        archive_calls = provider.to(weather.ARCHIVE_URL)
        assert len(archive_calls) == 1
        assert archive_calls[0]['start_date'] == '2026-03-06'
        assert archive_calls[0]['end_date'] == '2026-03-09'
        assert len(data['hours']) == 72
        assert all(hour['source'] == 'actual' for hour in data['hours'])
        assert data['hours'][0]['temperature_c'] == 5.0
        assert data['hours'][0]['humidity_pct'] == 40.0
        assert len(data['days']) == 3
        assert all(day['source'] == 'actual' for day in data['days'])
        assert data['days'][0]['sunrise'] == '2026-03-06T06:00:00Z'
        assert data['days'][0]['sunset'] == '2026-03-06T18:00:00Z'

        store = client.app.state.store
        yesterday = store.query(
            'SELECT source FROM weather_hours WHERE hour >= ? AND hour < ?',
            [datetime(2026, 3, 9, tzinfo=UTC), datetime(2026, 3, 10, tzinfo=UTC)],
        )
        assert len(yesterday) == 24
        assert all(row['source'] == 'actual' for row in yesterday)

    def test_archive_null_old_date_becomes_unavailable_and_is_not_refetched(self, client, monkeypatch):
        provider = Provider()
        provider.null_dates.add('2026-03-01')
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        window = {'start': '2026-03-01T00:00:00Z', 'end': '2026-03-02T00:00:00Z'}
        response = client.get('/api/weather', params=window)
        assert response.status_code == 200
        data = response.json()
        assert len(data['hours']) == 24
        assert all(hour['source'] == 'unavailable' for hour in data['hours'])
        assert all(hour['temperature_c'] is None and hour['humidity_pct'] is None for hour in data['hours'])
        assert data['days'] == [{'date': '2026-03-01', 'sunrise': None, 'sunset': None, 'source': 'unavailable'}]
        archive_starts = {call['start_date'] for call in provider.to(weather.ARCHIVE_URL)}
        assert {'2026-03-01', '2026-03-09'} <= archive_starts

        calls_before = len(provider.to(weather.ARCHIVE_URL))
        again = client.get('/api/weather', params=window)
        assert again.status_code == 200
        assert len(provider.to(weather.ARCHIVE_URL)) == calls_before
        assert again.json()['days'][0]['source'] == 'unavailable'

    def test_recent_archive_null_preserves_forecast_and_retries_after_five_minutes(self, client, monkeypatch, clock):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        first_window = {'start': '2026-03-10T00:00:00Z', 'end': '2026-03-11T00:00:00Z'}
        client.get('/api/weather', params=first_window)
        clock.advance(minutes=12 * 60 + 5)
        provider.null_dates.add('2026-03-10')
        window = {'start': '2026-03-10T00:00:00Z', 'end': '2026-03-12T00:00:00Z'}
        response = client.get('/api/weather', params=window)
        assert response.status_code == 200
        data = response.json()
        march10 = [hour for hour in data['hours'] if str(hour['time']).startswith('2026-03-10')]
        assert len(march10) == 24
        assert all(hour['source'] == 'forecast' for hour in march10)
        day10 = next(day for day in data['days'] if day['date'] == '2026-03-10')
        assert day10['source'] == 'forecast'

        def archive_march10() -> list[dict[str, object]]:
            return [
                call for call in provider.to(weather.ARCHIVE_URL)
                if str(call['start_date']) <= '2026-03-10' <= str(call['end_date'])
            ]

        calls_after_first = len(archive_march10())
        assert calls_after_first >= 1
        clock.advance(minutes=4)
        client.get('/api/weather', params=window)
        assert len(archive_march10()) == calls_after_first

        provider.null_dates.clear()
        clock.advance(minutes=1)
        retried = client.get('/api/weather', params=window)
        assert retried.status_code == 200
        assert len(archive_march10()) == calls_after_first + 1
        retried_march10 = [hour for hour in retried.json()['hours'] if str(hour['time']).startswith('2026-03-10')]
        assert all(hour['source'] == 'actual' for hour in retried_march10)
        assert retried_march10[0]['temperature_c'] == 5.0

    def test_rollover_fetches_yesterdays_actual_and_refreshes_forecast(self, client, monkeypatch, clock):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        client.get('/api/weather', params=WINDOW)
        store = client.app.state.store
        before = store.query(
            'SELECT source FROM weather_hours WHERE hour >= ? AND hour < ?',
            [datetime(2026, 3, 10, tzinfo=UTC), datetime(2026, 3, 11, tzinfo=UTC)],
        )
        assert len(before) == 24
        assert all(row['source'] == 'forecast' for row in before)

        clock.advance(minutes=12 * 60 + 5)
        window = {'start': '2026-03-10T00:00:00Z', 'end': '2026-03-12T00:00:00Z'}
        response = client.get('/api/weather', params=window)
        assert response.status_code == 200
        data = response.json()
        march10 = [hour for hour in data['hours'] if str(hour['time']).startswith('2026-03-10')]
        assert len(march10) == 24
        assert all(hour['source'] == 'actual' for hour in march10)
        assert march10[0]['temperature_c'] == 5.0
        day10 = next(day for day in data['days'] if day['date'] == '2026-03-10')
        assert day10['source'] == 'actual'
        archive_calls = provider.to(weather.ARCHIVE_URL)
        assert any(call['start_date'] == '2026-03-10' and call['end_date'] == '2026-03-10' for call in archive_calls)
        forecast_calls = provider.to(weather.FORECAST_URL)
        assert len(forecast_calls) == 2
        assert forecast_calls[-1]['start_date'] == '2026-03-11'
        assert forecast_calls[-1]['end_date'] == '2026-03-16'

    def test_forecast_failure_returns_cached_data_with_error_and_retries(self, client, monkeypatch, clock):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        first = client.get('/api/weather', params=WINDOW)
        assert first.status_code == 200
        cached = first.json()['hours']
        assert first.json()['error'] is False
        assert len(cached) == 24

        clock.advance(minutes=31)
        provider.fail.add('forecast')
        failed = client.get('/api/weather', params=WINDOW)
        assert failed.status_code == 200
        assert failed.json()['error'] is True
        assert failed.json()['hours'] == cached
        forecast_count = len(provider.to(weather.FORECAST_URL))

        clock.advance(minutes=4)
        immediate = client.get('/api/weather', params=WINDOW)
        assert immediate.status_code == 200
        assert immediate.json()['error'] is False
        assert immediate.json()['hours'] == cached
        assert len(provider.to(weather.FORECAST_URL)) == forecast_count

        clock.advance(minutes=1)
        retried = client.get('/api/weather', params=WINDOW)
        assert retried.status_code == 200
        assert retried.json()['error'] is True
        assert retried.json()['hours'] == cached
        assert len(provider.to(weather.FORECAST_URL)) == forecast_count + 1

    def test_failed_first_forecast_waits_five_minutes_before_retrying(self, client, monkeypatch, clock):
        provider = Provider()
        provider.fail.add('forecast')
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        failed = client.get('/api/weather', params=WINDOW)
        assert failed.status_code == 200
        assert failed.json()['error'] is True
        assert failed.json()['hours'] == []
        count = len(provider.to(weather.FORECAST_URL))

        clock.advance(minutes=4)
        immediate = client.get('/api/weather', params=WINDOW)
        assert immediate.status_code == 200
        assert immediate.json()['error'] is False
        assert len(provider.to(weather.FORECAST_URL)) == count

        provider.fail.clear()
        clock.advance(minutes=1)
        retried = client.get('/api/weather', params=WINDOW)
        assert retried.status_code == 200
        assert retried.json()['error'] is False
        assert len(retried.json()['hours']) == 24
        assert len(provider.to(weather.FORECAST_URL)) == count + 1

    def test_archive_failure_returns_forecast_with_error_and_retries(self, client, monkeypatch, clock):
        provider = Provider()
        provider.fail.add('archive')
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        response = client.get('/api/weather', params=WINDOW)
        assert response.status_code == 200
        data = response.json()
        assert data['error'] is True
        assert len(data['hours']) == 24
        assert all(hour['source'] == 'forecast' for hour in data['hours'])
        archive_count = len(provider.to(weather.ARCHIVE_URL))
        assert archive_count >= 1

        immediate = client.get('/api/weather', params=WINDOW)
        assert immediate.status_code == 200
        assert immediate.json()['error'] is False
        assert len(immediate.json()['hours']) == 24
        assert len(provider.to(weather.ARCHIVE_URL)) == archive_count

        clock.advance(minutes=5)
        retried = client.get('/api/weather', params=WINDOW)
        assert retried.status_code == 200
        assert retried.json()['error'] is True
        assert len(provider.to(weather.ARCHIVE_URL)) == archive_count + 1


class TestWeatherLogging:
    def test_forecast_and_archive_fetches_are_logged(self, client, monkeypatch, clock, caplog):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        with caplog.at_level(logging.INFO, logger='babytracker.weather'):
            response = client.get('/api/weather', params={'start': '2026-03-08T00:00:00Z', 'end': '2026-03-10T00:00:00Z'})
        assert response.status_code == 200
        messages = [record.getMessage() for record in caplog.records if record.name == 'babytracker.weather']
        assert any('weather forecast fetched' in m and 'Testville' in m and '2026-03-10 to 2026-03-15' in m for m in messages)
        assert any('weather archive fetched' in m and '2026-03-08 to 2026-03-09' in m for m in messages)

    def test_fetch_failures_log_a_warning(self, client, monkeypatch, clock, caplog):
        provider = Provider()
        provider.fail.update({'forecast', 'archive'})
        monkeypatch.setattr(weather, 'get_json', provider)
        set_location(client)
        with caplog.at_level(logging.WARNING, logger='babytracker.weather'):
            response = client.get('/api/weather', params=WINDOW)
        assert response.status_code == 200
        assert response.json()['error'] is True
        warnings = [record.getMessage() for record in caplog.records
                    if record.name == 'babytracker.weather' and record.levelno == logging.WARNING]
        assert any(m.startswith('weather forecast fetch failed') and 'RuntimeError: forecast down' in m for m in warnings)
        assert any(m.startswith('weather archive fetch failed') and 'RuntimeError: archive down' in m for m in warnings)

    def test_place_search_logs_success_and_failure(self, client, monkeypatch, caplog):
        provider = Provider()
        provider.geocode = {'results': [{
            'id': 1, 'name': 'Ballarat', 'latitude': -37.56, 'longitude': 143.85, 'timezone': 'Australia/Melbourne',
        }]}
        monkeypatch.setattr(weather, 'get_json', provider)
        with caplog.at_level(logging.INFO, logger='babytracker.weather'):
            assert client.get('/api/weather/locations', params={'q': 'Ballarat'}).status_code == 200
        assert any('weather place search' in r.getMessage() and 'returned 1 results' in r.getMessage() for r in caplog.records)

        caplog.clear()
        provider.fail.add('geocode')
        with caplog.at_level(logging.WARNING, logger='babytracker.weather'):
            assert client.get('/api/weather/locations', params={'q': 'Ballarat'}).status_code == 503
        assert any('weather place search failed' in r.getMessage() and 'geocoding down' in r.getMessage() for r in caplog.records)


class TestWeatherIsolationAndMigration:
    def test_locations_and_cached_weather_are_isolated_per_baby(self, make_client, monkeypatch):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        a = make_client('a@example.com', 'A')
        b = make_client('b@example.com', 'B')
        set_location(a, LOC)
        assert b.get('/api/settings/weather-location').json() == {'location': None}
        b_loc = {**LOC, 'name': 'Other', 'latitude': -10.0, 'longitude': 30.0}
        set_location(b, b_loc)

        a_data = a.get('/api/weather', params=WINDOW).json()
        b_data = b.get('/api/weather', params=WINDOW).json()
        assert a_data['location']['name'] == 'Testville'
        assert b_data['location']['name'] == 'Other'
        assert len(a_data['hours']) == 24
        assert len(b_data['hours']) == 24

        a_id, b_id = baby_id_of(a, 'A'), baby_id_of(a, 'B')
        assert count_rows(a, 'weather_hours', a_id) == 168
        assert count_rows(a, 'weather_hours', b_id) == 168
        forecast_calls = len(provider.to(weather.FORECAST_URL))

        set_location(a, {**LOC, 'longitude': LOC['longitude'] + 1.0})
        assert count_rows(a, 'weather_hours', a_id) == 0
        assert count_rows(a, 'weather_hours', b_id) == 168
        b_again = b.get('/api/weather', params=WINDOW)
        assert b_again.status_code == 200
        assert len(b_again.json()['hours']) == 24
        assert len(provider.to(weather.FORECAST_URL)) == forecast_calls

        a.delete('/api/settings/weather-location')
        assert count_rows(a, 'weather_hours', b_id) == 168
        assert b.get('/api/settings/weather-location').json()['location']['name'] == 'Other'

    def test_old_database_gains_weather_tables_and_endpoints_work(self, db_path, clock, monkeypatch):
        provider = Provider()
        monkeypatch.setattr(weather, 'get_json', provider)
        with duckdb.connect(db_path) as conn:
            conn.execute(OLD_SCHEMA)
        with TestClient(api.create_app(db_path), headers={'Origin': origin()}) as old:
            sign_in(old, old.app.state.store)
            assert old.get('/api/settings/weather-location').json() == {'location': None}
            set_location(old)
            response = old.get('/api/weather', params=WINDOW)
            assert response.status_code == 200
            data = response.json()
            assert data['error'] is False
            assert len(data['hours']) == 24
            assert len(data['days']) == 1
        with duckdb.connect(db_path) as conn:
            tables = {row[0] for row in conn.execute('SELECT table_name FROM information_schema.tables').fetchall()}
        assert {'weather_locations', 'weather_hours', 'weather_days', 'weather_sync'} <= tables
