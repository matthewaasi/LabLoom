"""Optional Postgres-backed sample history for numeric metrics.

LabLoom stays useful with no database at all: history activates only when
LABLOOM_PG_URL or the LABLOOM_PG_* variables are present, and every failure
here is contained so a database outage never takes a dashboard card down.
The pg8000 driver is imported lazily, so development and tests run without it.
"""
import json
import os
import ssl
from threading import Lock
from time import time
from urllib.parse import urlsplit

DEFAULT_DAYS = 90
MIN_DAYS, MAX_DAYS = 1, 3650
POINTS = 180  # sparkline resolution after downsampling
SCHEMA = """CREATE TABLE IF NOT EXISTS labloom_samples (
    service_id text NOT NULL,
    kind text NOT NULL,
    captured_at timestamptz NOT NULL DEFAULT now(),
    values jsonb NOT NULL
)"""
INDEX = 'CREATE INDEX IF NOT EXISTS labloom_samples_service_time ON labloom_samples (service_id, captured_at DESC)'

LOCK = Lock()
CONNECTION = None
READY = False
PRUNED_AT = 0.0
STATUS = {'error': None}


class HistoryError(ValueError):
    """A database configuration or connection failure with a displayable message."""


def settings():
    """Return the parsed connection settings, or None when history is not configured."""
    url = os.getenv('LABLOOM_PG_URL', '').strip()
    if url:
        parsed = urlsplit(url)
        if parsed.scheme not in ('postgres', 'postgresql') or not parsed.hostname:
            raise HistoryError('LABLOOM_PG_URL must be a postgres:// connection URL.')
        try:
            port = parsed.port or 5432
        except ValueError:
            raise HistoryError('LABLOOM_PG_URL contains an invalid port.') from None
        return {'host': parsed.hostname, 'port': port,
                'database': (parsed.path or '/labloom').lstrip('/') or 'labloom',
                'user': parsed.username or '', 'password': parsed.password or ''}
    host = os.getenv('LABLOOM_PG_HOST', '').strip()
    if not host:
        return None
    try:
        port = int(os.getenv('LABLOOM_PG_PORT') or 5432)
    except ValueError:
        raise HistoryError('LABLOOM_PG_PORT must be a number.') from None
    return {'host': host, 'port': port, 'database': os.getenv('LABLOOM_PG_DATABASE', 'labloom'),
            'user': os.getenv('LABLOOM_PG_USER', ''), 'password': os.getenv('LABLOOM_PG_PASSWORD', '')}


def enabled():
    try:
        return settings() is not None
    except HistoryError:
        return True  # misconfigured on purpose; surface the error in the UI instead of hiding it


def status():
    with LOCK:
        configured = False
        try:
            configured = settings() is not None
        except HistoryError as error:
            STATUS['error'] = str(error)
        return {'configured': configured, 'connected': CONNECTION is not None and STATUS['error'] is None,
                'error': STATUS['error'], 'default_days': DEFAULT_DAYS, 'min_days': MIN_DAYS, 'max_days': MAX_DAYS}


def _driver():
    try:
        import pg8000.native
    except ImportError:
        raise HistoryError('The Postgres history needs the pg8000 package. Rebuild the LabLoom image or install pg8000.') from None
    return pg8000.native


def _connect():
    global CONNECTION, READY
    driver = _driver()
    options = settings()
    if options is None:
        raise HistoryError('Postgres history is not configured.')
    kwargs = {name: options[name] for name in ('host', 'port', 'database', 'user')}
    if options['password']:
        kwargs['password'] = options['password']
    if os.getenv('LABLOOM_PG_SSL') == '1':
        kwargs['ssl_context'] = ssl.create_default_context()
    CONNECTION = driver.Connection(timeout=10, **kwargs)
    if not READY:
        CONNECTION.run(SCHEMA)
        CONNECTION.run(INDEX)
        READY = True
    STATUS['error'] = None


def _run(sql, params=None):
    """Execute one statement, reconnecting once when the pooled connection is stale.

    pg8000's native interface binds parameters by name (:placeholder style),
    not the DB-API %s markers, so params must be a mapping of names.
    """
    global CONNECTION
    with LOCK:
        for attempt in (1, 2):
            try:
                if CONNECTION is None:
                    _connect()
                return CONNECTION.run(sql, **(params or {}))
            except Exception as error:
                message = str(error) or type(error).__name__
                STATUS['error'] = f'Postgres history: {message}'
                try:
                    if CONNECTION is not None:
                        CONNECTION.close()
                finally:
                    CONNECTION = None
                if attempt == 2:
                    raise HistoryError(STATUS['error']) from None


def ping():
    """Verify the configured database answers a trivial query; raises HistoryError when it cannot."""
    if settings() is None:
        raise HistoryError('Postgres history is not configured.')
    _run('SELECT 1')


def record(service_id, kind, values):
    """Store one numeric sample; callers treat this as best effort."""
    _run('INSERT INTO labloom_samples (service_id, kind, captured_at, values) '
         'VALUES (:service_id, :kind, now(), :values)',
         {'service_id': service_id, 'kind': kind, 'values': json.dumps(values)})


def prune(days):
    """Delete samples older than the retention window, at most once per hour.

    The clock advances before the delete, so an unreachable database backs off like
    a healthy one: retrying on every dashboard poll would pile blocked request
    threads up behind the connect timeout instead."""
    global PRUNED_AT
    if not enabled():
        return
    with LOCK:
        if time() - PRUNED_AT < 3600:
            return
        PRUNED_AT = time()
    _run("DELETE FROM labloom_samples WHERE captured_at < now() - make_interval(days => :days)",
         {'days': int(days)})


EMPORIA_RESOLUTIONS = {'HOURS': 'hour', 'DAYS': 'day', 'MONTHS': 'month'}
# The Emporia tab charts circuit-level keys for the Vue and whole-home power for the
# charger; the charger's 'rate' key is amps, not energy, and stays out of the chart.
EMPORIA_CHART_KEY = {'emporia_vue': "k.channel LIKE 'circuit:%'", 'emporia_evse': "k.channel = 'power'"}


def emporia_series(kind, resolution, start, end, zone='UTC', device=None):
    """Aggregate recorded Emporia power samples into kWh buckets for the history viewer.

    Samples are instantaneous watts captured at polling time, so each bucket's energy
    integrates every sample's power across the time until the next sample, capping any
    gap at ten minutes so outages do not invent energy; the final sample integrates up
    to the window's end. Vue circuits are recorded under 'circuit:<name>' keys and the
    charger's whole-home power under 'power'. Passing `device` restricts the chart to
    one device serial, and the response lists the devices recorded in the window so the
    viewer can offer a selector. Returns the viewer payload: one series per circuit
    with ISO bucket starts and kWh values.
    """
    if kind not in EMPORIA_CHART_KEY:
        raise HistoryError('Choose an Emporia Vue or Emporia EV Charger integration first.')
    part = EMPORIA_RESOLUTIONS.get(resolution)
    if part is None:
        raise HistoryError('Unknown history resolution.')
    if settings() is None:
        raise HistoryError('The Emporia tab charts the Postgres history, which is not configured. Set the LABLOOM_PG_* variables on the container to start recording samples.')
    window = {'kind': kind, 'start': start, 'end': end}
    device_filter = ''
    if device:
        device_filter = "AND (s.values ->> 'device') = :device "
        window['device'] = device
    rows = _run(
        'WITH samples AS (SELECT k.channel AS channel, s.captured_at AS captured_at, '
        '(s.values ->> k.channel)::double precision AS watts, '
        'LEAD(s.captured_at) OVER (PARTITION BY k.channel ORDER BY s.captured_at) AS next_at '
        'FROM labloom_samples s '
        'CROSS JOIN LATERAL (SELECT jsonb_object_keys(s.values) AS channel) k '
        'WHERE s.kind = :kind AND ' + EMPORIA_CHART_KEY[kind] + ' ' + device_filter +
        'AND s.captured_at >= :start AND s.captured_at < :end) '
        'SELECT channel, date_trunc(:part, captured_at AT TIME ZONE :zone) AS bucket, '
        'SUM(watts * LEAST(EXTRACT(EPOCH FROM COALESCE(next_at, :end) - captured_at), 600)) / 3600000.0 AS kwh '
        'FROM samples '
        'GROUP BY channel, bucket ORDER BY channel, bucket',
        dict(window, part=part, zone=zone))
    series = {}
    for channel, bucket, kwh in rows:
        channel = str(channel)
        name = 'Charging' if kind == 'emporia_evse' else channel[len('circuit:'):] if channel.startswith('circuit:') else channel
        try:
            energy = round(float(kwh), 4)  # SUM of numerics arrives as Decimal from pg8000
        except (TypeError, ValueError):
            energy = 0
        points = series.setdefault(name, [])
        points.append({'start': bucket.isoformat() if hasattr(bucket, 'isoformat') else str(bucket),
                       'kwh': energy})
    device_rows = _run("SELECT DISTINCT s.values ->> 'device' FROM labloom_samples s "
                       'WHERE s.kind = :kind AND s.captured_at >= :start AND s.captured_at < :end',
                       {'kind': kind, 'start': start, 'end': end})
    devices = sorted({row[0] for row in device_rows if row and row[0]})
    return {'resolution': resolution, 'devices': [{'device_id': item, 'name': item} for item in devices],
            'series': [{'name': name, 'points': points} for name, points in series.items()]}


def series(service_id, hours=24, points=POINTS):
    """Return {metric id: [[epoch seconds, value], ...]} reduced to at most `points` samples."""
    rows = _run('SELECT captured_at, values FROM labloom_samples '
                'WHERE service_id = :service_id AND captured_at > now() - make_interval(hours => :hours) '
                'ORDER BY captured_at', {'service_id': service_id, 'hours': int(hours)})
    buckets = {}
    span = max(1, len(rows)) / max(1, points)
    for index, row in enumerate(rows):
        stamp, values = row[0], row[1]
        if isinstance(values, str):
            try:
                values = json.loads(values)
            except ValueError:
                continue
        if not isinstance(values, dict):
            continue
        bucket = buckets.setdefault(int(index / span), {})
        for metric, value in values.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                bucket.setdefault(metric, []).append((stamp.timestamp(), float(value)))
    output = {}
    for entries in buckets.values():
        for metric, samples in entries.items():
            window = max(1, len(samples))
            average = sum(sample[1] for sample in samples) / window
            output.setdefault(metric, []).append([round(samples[0][0]), round(average, 3)])
    return {metric: sorted(samples) for metric, samples in output.items()}