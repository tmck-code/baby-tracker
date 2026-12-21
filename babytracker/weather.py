'Open-Meteo place search and cached hourly weather (forecast and observed archive).'

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from babytracker.db import Row, Store
from babytracker.models import HomeLocation, PlaceResult
from babytracker.summary import local_midnight_utc

log = logging.getLogger(__name__)

FORECAST_URL = 'https://api.open-meteo.com/v1/forecast'
ARCHIVE_URL  = 'https://archive-api.open-meteo.com/v1/archive'
GEOCODE_URL  = 'https://geocoding-api.open-meteo.com/v1/search'

FORECAST_DAYS      = 6      # today through today + 5 inclusive
REFRESH_OK         = timedelta(minutes=30)
REFRESH_FAILED     = timedelta(minutes=5)
ACTUAL_GRACE_DAYS  = 7
ARCHIVE_CHUNK_DAYS = 90
MAX_HISTORY_DAYS   = 1100   # earliest past day ever fetched, matching the daily endpoint's reach

HOURLY_FIELDS = 'temperature_2m,relative_humidity_2m,is_day'
DAILY_FIELDS  = 'sunrise,sunset'

CURATED_PLACES: list[PlaceResult] = [
    PlaceResult(place_id=None, name='Melbourne', admin1='Victoria', country='Australia', country_code='AU',
                latitude=-37.8136, longitude=144.9631, timezone='Australia/Melbourne'),
    PlaceResult(place_id=None, name='Sydney', admin1='New South Wales', country='Australia', country_code='AU',
                latitude=-33.8688, longitude=151.2093, timezone='Australia/Sydney'),
    PlaceResult(place_id=None, name='Brisbane', admin1='Queensland', country='Australia', country_code='AU',
                latitude=-27.4698, longitude=153.0251, timezone='Australia/Brisbane'),
    PlaceResult(place_id=None, name='Perth', admin1='Western Australia', country='Australia', country_code='AU',
                latitude=-31.9505, longitude=115.8605, timezone='Australia/Perth'),
    PlaceResult(place_id=None, name='Adelaide', admin1='South Australia', country='Australia', country_code='AU',
                latitude=-34.9285, longitude=138.6007, timezone='Australia/Adelaide'),
    PlaceResult(place_id=None, name='Canberra', admin1='Australian Capital Territory', country='Australia', country_code='AU',
                latitude=-35.2809, longitude=149.1300, timezone='Australia/Sydney'),
    PlaceResult(place_id=None, name='Hobart', admin1='Tasmania', country='Australia', country_code='AU',
                latitude=-42.8821, longitude=147.3272, timezone='Australia/Hobart'),
    PlaceResult(place_id=None, name='Darwin', admin1='Northern Territory', country='Australia', country_code='AU',
                latitude=-12.4634, longitude=130.8456, timezone='Australia/Darwin'),
    PlaceResult(place_id=None, name='London', admin1='England', country='United Kingdom', country_code='GB',
                latitude=51.5074, longitude=-0.1278, timezone='Europe/London'),
    PlaceResult(place_id=None, name='Manchester', admin1='England', country='United Kingdom', country_code='GB',
                latitude=53.4808, longitude=-2.2426, timezone='Europe/London'),
    PlaceResult(place_id=None, name='New York', admin1='New York', country='United States', country_code='US',
                latitude=40.7128, longitude=-74.0060, timezone='America/New_York'),
    PlaceResult(place_id=None, name='Los Angeles', admin1='California', country='United States', country_code='US',
                latitude=34.0522, longitude=-118.2437, timezone='America/Los_Angeles'),
    PlaceResult(place_id=None, name='Chicago', admin1='Illinois', country='United States', country_code='US',
                latitude=41.8781, longitude=-87.6298, timezone='America/Chicago'),
    PlaceResult(place_id=None, name='Toronto', admin1='Ontario', country='Canada', country_code='CA',
                latitude=43.6532, longitude=-79.3832, timezone='America/Toronto'),
    PlaceResult(place_id=None, name='Vancouver', admin1='British Columbia', country='Canada', country_code='CA',
                latitude=49.2827, longitude=-123.1207, timezone='America/Vancouver'),
    PlaceResult(place_id=None, name='Auckland', admin1='Auckland', country='New Zealand', country_code='NZ',
                latitude=-36.8485, longitude=174.7633, timezone='Pacific/Auckland'),
    PlaceResult(place_id=None, name='Wellington', admin1='Wellington', country='New Zealand', country_code='NZ',
                latitude=-41.2865, longitude=174.7762, timezone='Pacific/Auckland'),
    PlaceResult(place_id=None, name='Singapore', admin1=None, country='Singapore', country_code='SG',
                latitude=1.3521, longitude=103.8198, timezone='Asia/Singapore'),
    PlaceResult(place_id=None, name='Tokyo', admin1='Tokyo', country='Japan', country_code='JP',
                latitude=35.6762, longitude=139.6503, timezone='Asia/Tokyo'),
    PlaceResult(place_id=None, name='Paris', admin1='Ile-de-France', country='France', country_code='FR',
                latitude=48.8566, longitude=2.3522, timezone='Europe/Paris'),
    PlaceResult(place_id=None, name='Berlin', admin1='Berlin', country='Germany', country_code='DE',
                latitude=52.5200, longitude=13.4050, timezone='Europe/Berlin'),
    PlaceResult(place_id=None, name='Dublin', admin1='Leinster', country='Ireland', country_code='IE',
                latitude=53.3498, longitude=-6.2603, timezone='Europe/Dublin'),
    PlaceResult(place_id=None, name='Madrid', admin1='Madrid', country='Spain', country_code='ES',
                latitude=40.4168, longitude=-3.7038, timezone='Europe/Madrid'),
]


def get_json(url: str, params: dict[str, object]) -> dict[str, object]:
    'GET a provider JSON object. Network, HTTP and response-shape errors all raise.'
    log.debug('weather provider request %s %s', url, params)
    response = httpx.get(url, params=params, timeout=10.0)  # type: ignore[arg-type]
    response.raise_for_status()
    data: object = response.json()
    if not isinstance(data, dict):
        raise ValueError('provider response is not a JSON object')
    return cast(dict[str, object], data)


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _epoch(value: object) -> float | None:
    return _number(value)


def _moment(value: object) -> datetime | None:
    epoch = _epoch(value)
    return None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc)


def _flag(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == 0:
            return False
        if value == 1:
            return True
    return None


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _list_field(container: object, key: str) -> list[object]:
    if not isinstance(container, dict):
        return []
    value = cast(dict[str, object], container).get(key)
    return cast(list[object], value) if isinstance(value, list) else []


def _as_place(item: object) -> PlaceResult | None:
    if not isinstance(item, dict):
        return None
    raw      = cast(dict[str, object], item)
    name     = _text(raw.get('name'))
    latitude = _number(raw.get('latitude'))
    longitude = _number(raw.get('longitude'))
    tz       = _text(raw.get('timezone'))
    if name is None or latitude is None or longitude is None or tz is None:
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    raw_id   = raw.get('id')
    place_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
    return PlaceResult(
        place_id     = place_id,
        name         = name,
        admin1       = _text(raw.get('admin1')),
        country      = _text(raw.get('country')),
        country_code = _text(raw.get('country_code')),
        latitude     = latitude,
        longitude    = longitude,
        timezone     = tz,
    )


def search_places(query: str) -> list[PlaceResult]:
    'Curated cities for an empty query; otherwise Open-Meteo geocoding results'
    text = query.strip()
    if not text:
        return list(CURATED_PLACES)
    try:
        payload = get_json(GEOCODE_URL, {'name': text, 'count': 8, 'language': 'en', 'format': 'json'})
    except Exception as exc:
        log.warning('weather place search failed for %r: %s: %s', text, type(exc).__name__, exc)
        raise
    found = payload.get('results', [])
    if found is None:
        results: list[PlaceResult] = []
    elif not isinstance(found, list):
        raise ValueError('unexpected geocoding response')
    else:
        results = [place for place in (_as_place(item) for item in found) if place is not None]
    log.info('weather place search %r returned %d results', text, len(results))
    return results


def provider_params(latitude: float, longitude: float, start_date: str, end_date: str) -> dict[str, object]:
    return {
        'latitude':    latitude,
        'longitude':   longitude,
        'hourly':      HOURLY_FIELDS,
        'daily':       DAILY_FIELDS,
        'timezone':    'auto',
        'timeformat':  'unixtime',
        'start_date':  start_date,
        'end_date':    end_date,
    }


def parse_hourly(payload: dict[str, object]) -> dict[datetime, tuple[float | None, float | None, bool | None]]:
    'Hourly provider arrays keyed by UTC instants: (temperature_c, humidity_pct, is_day)'
    hourly = payload.get('hourly')
    times  = _list_field(hourly, 'time')
    temps  = _list_field(hourly, 'temperature_2m')
    hums   = _list_field(hourly, 'relative_humidity_2m')
    flags  = _list_field(hourly, 'is_day')
    result: dict[datetime, tuple[float | None, float | None, bool | None]] = {}
    for index, raw_time in enumerate(times):
        moment = _moment(raw_time)
        if moment is None:
            continue
        temp   = _number(temps[index]) if index < len(temps) else None
        hum    = _number(hums[index]) if index < len(hums) else None
        is_day = _flag(flags[index]) if index < len(flags) else None
        result[moment] = (temp, hum, is_day)
    return result


def parse_daily(payload: dict[str, object], tz: ZoneInfo) -> dict[date, tuple[datetime | None, datetime | None]]:
    'Daily provider arrays keyed by the home-local date: (sunrise, sunset) as UTC moments'
    daily    = payload.get('daily')
    times    = _list_field(daily, 'time')
    sunrises = _list_field(daily, 'sunrise')
    sunsets  = _list_field(daily, 'sunset')
    result: dict[date, tuple[datetime | None, datetime | None]] = {}
    for index, raw_time in enumerate(times):
        moment = _moment(raw_time)
        if moment is None:
            continue
        day = moment.astimezone(tz).date()
        sunrise = _moment(sunrises[index]) if index < len(sunrises) else None
        sunset  = _moment(sunsets[index]) if index < len(sunsets) else None
        result[day] = (sunrise, sunset)
    return result


def expected_hours(day: date, tz: ZoneInfo) -> list[datetime]:
    'Every UTC hour from local midnight to the next local midnight (23-25 hours across DST)'
    moment = local_midnight_utc(day, tz)
    end    = local_midnight_utc(day + timedelta(days=1), tz)
    hours: list[datetime] = []
    while moment < end:
        hours.append(moment)
        moment += timedelta(hours=1)
    return hours


def _fresh(row: Row | None, now: datetime) -> bool:
    if row is None:
        return False
    fetched = row['fetched_at']
    if not isinstance(fetched, datetime):
        return False
    ttl = REFRESH_OK if bool(row['ok']) else REFRESH_FAILED
    return now - fetched < ttl


def _actual_key(day: date) -> str:
    return f'actual:{day.isoformat()}'


def _hour_fields(row: Row) -> Row:
    return {key: row[key] for key in ('hour', 'temperature_c', 'humidity_pct', 'is_day', 'source', 'fetched_at')}


def _day_fields(row: Row) -> Row:
    return {key: row[key] for key in ('day', 'sunrise', 'sunset', 'source', 'fetched_at')}


def _forecast_missing(store: Store, baby_id: int, days: list[date], tz: ZoneInfo, start: datetime, end: datetime) -> bool:
    have_hours = {row['hour'] for row in store.weather_hours(baby_id, start, end)}
    if any(hour not in have_hours for day in days for hour in expected_hours(day, tz)):
        return True
    have_days = {row['day'] for row in store.weather_days(baby_id, days[0].isoformat(), days[-1].isoformat())}
    return any(day.isoformat() not in have_days for day in days)


def _fetch_forecast(
    store: Store, baby_id: int, location: HomeLocation, tz: ZoneInfo, today: date, now: datetime,
) -> None:
    days  = [today + timedelta(days=offset) for offset in range(FORECAST_DAYS)]
    start = local_midnight_utc(today, tz)
    end   = local_midnight_utc(today + timedelta(days=FORECAST_DAYS), tz)
    payload = get_json(FORECAST_URL, provider_params(location.latitude, location.longitude, days[0].isoformat(), days[-1].isoformat()))
    hourly  = parse_hourly(payload)
    daily   = parse_daily(payload, tz)

    existing_hours = {row['hour']: row for row in store.weather_hours(baby_id, start, end)}
    hours: list[Row] = []
    for day in days:
        for hour in expected_hours(day, tz):
            existing = existing_hours.get(hour)
            if existing is not None and existing['source'] == 'actual':
                hours.append(_hour_fields(existing))
                continue
            found = hourly.get(hour)
            temp, hum, is_day = found if found is not None else (None, None, None)
            if temp is not None and hum is not None:
                hours.append({
                    'hour': hour, 'temperature_c': temp, 'humidity_pct': hum,
                    'is_day': is_day, 'source': 'forecast', 'fetched_at': now,
                })
            else:
                hours.append({
                    'hour': hour, 'temperature_c': None, 'humidity_pct': None,
                    'is_day': is_day, 'source': 'unavailable', 'fetched_at': now,
                })

    existing_days = {row['day']: row for row in store.weather_days(baby_id, days[0].isoformat(), days[-1].isoformat())}
    day_rows: list[Row] = []
    for day in days:
        existing = existing_days.get(day.isoformat())
        if existing is not None and existing['source'] == 'actual':
            day_rows.append(_day_fields(existing))
            continue
        sunrise, sunset = daily.get(day, (None, None))
        if sunrise is not None and sunset is not None:
            day_rows.append({
                'day': day.isoformat(), 'sunrise': sunrise, 'sunset': sunset,
                'source': 'forecast', 'fetched_at': now,
            })
        else:
            day_rows.append({
                'day': day.isoformat(), 'sunrise': None, 'sunset': None,
                'source': 'unavailable', 'fetched_at': now,
            })

    store.replace_weather_hours(baby_id, start, end, hours)
    store.replace_weather_days(baby_id, days[0].isoformat(), days[-1].isoformat(), day_rows)
    unavailable = sum(1 for row in hours if row['source'] == 'unavailable')
    log.info(
        'weather forecast fetched for baby %s (%s): %s to %s, %d hours (%d unavailable), %d days',
        baby_id, location.name, days[0], days[-1], len(hours), unavailable, len(day_rows),
    )


def _past_dates(start: datetime, end: datetime, tz: ZoneInfo, today: date) -> list[date]:
    'Local dates touched by [start, end) that are before today, plus yesterday always'
    earliest = today - timedelta(days=MAX_HISTORY_DAYS)
    first = max(start.astimezone(tz).date(), earliest)
    last  = (end - timedelta(microseconds=1)).astimezone(tz).date()
    dates: set[date] = {today - timedelta(days=1)}
    day = first
    while day <= last:
        if day < today:
            dates.add(day)
        day += timedelta(days=1)
    return sorted(dates)


def _fully_covered(store: Store, baby_id: int, day: date, tz: ZoneInfo) -> bool:
    start = local_midnight_utc(day, tz)
    end   = local_midnight_utc(day + timedelta(days=1), tz)
    sources = {row['hour']: row['source'] for row in store.weather_hours(baby_id, start, end)}
    if any(sources.get(hour) not in ('actual', 'unavailable') for hour in expected_hours(day, tz)):
        return False
    days = store.weather_days(baby_id, day.isoformat(), day.isoformat())
    return bool(days) and days[0]['source'] in ('actual', 'unavailable')


def _contiguous_runs(days: list[date]) -> list[list[date]]:
    runs: list[list[date]] = []
    for day in days:
        if runs and day == runs[-1][-1] + timedelta(days=1) and len(runs[-1]) < ARCHIVE_CHUNK_DAYS:
            runs[-1].append(day)
        else:
            runs.append([day])
    return runs


def _fetch_actual_run(
    store: Store, baby_id: int, location: HomeLocation, tz: ZoneInfo, run: list[date], today: date, now: datetime,
) -> None:
    first = run[0]
    last  = run[-1]
    payload = get_json(ARCHIVE_URL, provider_params(location.latitude, location.longitude, first.isoformat(), last.isoformat()))
    hourly  = parse_hourly(payload)
    daily   = parse_daily(payload, tz)

    start = local_midnight_utc(first, tz)
    end   = local_midnight_utc(last + timedelta(days=1), tz)
    existing_hours = {row['hour']: row for row in store.weather_hours(baby_id, start, end)}
    existing_days  = {row['day']: row for row in store.weather_days(baby_id, first.isoformat(), last.isoformat())}
    old_cutoff = today - timedelta(days=ACTUAL_GRACE_DAYS)

    hours: list[Row] = []
    day_rows: list[Row] = []
    for day in run:
        recent = day > old_cutoff
        for hour in expected_hours(day, tz):
            existing = existing_hours.get(hour)
            if existing is not None and existing['source'] == 'actual':
                hours.append(_hour_fields(existing))
                continue
            found = hourly.get(hour)
            temp, hum, is_day = found if found is not None else (None, None, None)
            fallback_day = existing['is_day'] if existing is not None else None
            if temp is not None or hum is not None:
                hours.append({
                    'hour': hour, 'temperature_c': temp, 'humidity_pct': hum,
                    'is_day': is_day if is_day is not None else fallback_day,
                    'source': 'actual', 'fetched_at': now,
                })
            elif recent:
                if existing is not None and existing['source'] == 'forecast':
                    hours.append(_hour_fields(existing))
            else:
                hours.append({
                    'hour': hour, 'temperature_c': None, 'humidity_pct': None,
                    'is_day': is_day if is_day is not None else fallback_day,
                    'source': 'unavailable', 'fetched_at': now,
                })

        existing_day = existing_days.get(day.isoformat())
        sunrise, sunset = daily.get(day, (None, None))
        if existing_day is not None and existing_day['source'] == 'actual':
            day_rows.append(_day_fields(existing_day))
        elif sunrise is not None and sunset is not None:
            day_rows.append({
                'day': day.isoformat(), 'sunrise': sunrise, 'sunset': sunset,
                'source': 'actual', 'fetched_at': now,
            })
        elif recent:
            if existing_day is not None and existing_day['source'] == 'forecast':
                day_rows.append(_day_fields(existing_day))
        else:
            day_rows.append({
                'day': day.isoformat(), 'sunrise': None, 'sunset': None,
                'source': 'unavailable', 'fetched_at': now,
            })

    store.replace_weather_hours(baby_id, start, end, hours)
    store.replace_weather_days(baby_id, first.isoformat(), last.isoformat(), day_rows)

    final_hours = {row['hour']: row['source'] for row in hours}
    final_days  = {row['day']: row['source'] for row in day_rows}
    for day in run:
        hours_done = all(final_hours.get(hour) in ('actual', 'unavailable') for hour in expected_hours(day, tz))
        day_done   = final_days.get(day.isoformat()) in ('actual', 'unavailable')
        store.set_weather_sync(baby_id, _actual_key(day), now, hours_done and day_done)
    actual      = sum(1 for row in hours if row['source'] == 'actual')
    unavailable = sum(1 for row in hours if row['source'] == 'unavailable')
    kept        = len(hours) - actual - unavailable
    log.info(
        'weather archive fetched for baby %s (%s): %s to %s, %d hours (%d actual, %d forecast kept, %d unavailable), %d days',
        baby_id, location.name, first, last, len(hours), actual, kept, unavailable, len(day_rows),
    )


def ensure_weather(
    store: Store, baby_id: int, location: HomeLocation, start: datetime, end: datetime, now: datetime,
) -> bool:
    '''
    Bring the baby cached weather up to date for this request. Returns True iff an upstream provider
    request failed on this call; cached rows are left in place on failure and never raise.
    '''
    error = False
    tz    = ZoneInfo(location.timezone)
    today = now.astimezone(tz).date()

    days  = [today + timedelta(days=offset) for offset in range(FORECAST_DAYS)]
    f_start = local_midnight_utc(today, tz)
    f_end   = local_midnight_utc(today + timedelta(days=FORECAST_DAYS), tz)
    sync    = store.weather_sync(baby_id, 'forecast')
    missing = _forecast_missing(store, baby_id, days, tz, f_start, f_end)
    # A recent failure is not retried just because it left the rows missing; that is what the short
    # failed TTL is for (and stops an unreachable provider being called on every page refresh).
    if not _fresh(sync, now) or (missing and sync is not None and bool(sync['ok'])):
        try:
            _fetch_forecast(store, baby_id, location, tz, today, now)
        except Exception as exc:
            error = True
            log.warning(
                'weather forecast fetch failed for baby %s (%s): %s: %s',
                baby_id, location.name, type(exc).__name__, exc,
            )
            log.debug('weather forecast fetch traceback', exc_info=True)
            store.set_weather_sync(baby_id, 'forecast', now, False)
        else:
            store.set_weather_sync(baby_id, 'forecast', now, True)

    needed: list[date] = []
    for day in _past_dates(start, end, tz, today):
        if _fully_covered(store, baby_id, day, tz):
            continue
        if _fresh(store.weather_sync(baby_id, _actual_key(day)), now):
            continue
        needed.append(day)

    for run in _contiguous_runs(needed):
        try:
            _fetch_actual_run(store, baby_id, location, tz, run, today, now)
        except Exception as exc:
            error = True
            log.warning(
                'weather archive fetch failed for baby %s (%s) %s to %s: %s: %s',
                baby_id, location.name, run[0], run[-1], type(exc).__name__, exc,
            )
            log.debug('weather archive fetch traceback', exc_info=True)
            for day in run:
                store.set_weather_sync(baby_id, _actual_key(day), now, False)

    return error
