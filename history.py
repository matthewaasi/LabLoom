"""Optional Postgres-backed sample history for numeric metrics.

LabLoom stays useful with no database at all: history activates only when
LABLOOM_PG_URL or the LABLOOM_PG_* variables are present, and every failure
here is contained so a database outage never takes a dashboard card down.
The pg8000 driver is imported lazily, so development and tests run without it.
"""
import json
import os
import ssl
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from threading import Lock
from uuid import uuid5, NAMESPACE_URL
from time import time
from urllib.parse import urlsplit, unquote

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


class TransientError(HistoryError):
    """Retryable connection or transaction failure."""


def settings():
    """Return the parsed connection settings, or None when history is not configured."""
    url = os.getenv('LABLOOM_PG_URL', '').strip()
    if url:
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
        except ValueError:
            raise HistoryError('LABLOOM_PG_URL is invalid.') from None
        if parsed.scheme not in ('postgres', 'postgresql') or not hostname:
            raise HistoryError('LABLOOM_PG_URL must be a postgres:// connection URL.')
        try:
            port = parsed.port or 5432
        except ValueError:
            raise HistoryError('LABLOOM_PG_URL contains an invalid port.') from None
        try:
            user = unquote(parsed.username or '')
            password = unquote(parsed.password or '')
        except ValueError:
            raise HistoryError('LABLOOM_PG_URL is invalid.') from None
        return {'host': hostname, 'port': port,
                'database': unquote(parsed.path.lstrip('/')) or 'labloom',
                'user': user, 'password': password}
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
            if CONNECTION is not None:
                STATUS['error'] = None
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
        CONNECTION.run('CREATE INDEX IF NOT EXISTS labloom_kind_time ON labloom_samples (kind, captured_at)')
        CONNECTION.run('ALTER TABLE labloom_samples ADD COLUMN IF NOT EXISTS sample_id uuid')
        CONNECTION.run('CREATE UNIQUE INDEX IF NOT EXISTS labloom_sample_id ON labloom_samples (sample_id) '
                       'WHERE sample_id IS NOT NULL')
        READY = True
    STATUS['error'] = None


def retryable(error):
    detail = error.args[0] if error.args else None
    if isinstance(detail, dict):
        code = detail.get('C')
        if isinstance(code, str) and code:
            return code.startswith('08') or code in ('40001', '40P01', '57P01', '57P02', '57P03')
        # No usable SQLSTATE code: fall through to the text/OSError checks.
    return isinstance(error, (OSError, EOFError)) or any(
        text in str(error).lower() for text in ('network error', 'closed the connection', 'connection refused',
                                                'connection is closed', 'connection reset', 'broken pipe'))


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
                transient = retryable(error)
                STATUS['error'] = ('Postgres history connection interrupted.' if transient else
                                   'Postgres history request failed. Check database settings and permissions.')
                if isinstance(error, HistoryError):
                    STATUS['error'] = str(error)
                try:
                    if CONNECTION is not None:
                        CONNECTION.close()
                except Exception:
                    pass
                CONNECTION = None
                if not transient:
                    raise HistoryError(STATUS['error']) from None
                if attempt == 2:
                    raise TransientError(STATUS['error']) from None


def ping():
    """Verify the configured database answers a trivial query; raises HistoryError when it cannot."""
    if settings() is None:
        raise HistoryError('Postgres history is not configured.')
    _run('SELECT 1')


def record(service_id, kind, values, captured=None):
    """Reuse the capture identity across reconnects and delayed queue retries."""
    captured = captured or datetime.now(timezone.utc)
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=timezone.utc)
    sample_id = uuid5(NAMESPACE_URL, service_id + '/' + captured.isoformat())
    try:
        payload = json.dumps(values, allow_nan=False)
    except ValueError:
        raise HistoryError('History values contain non-finite numbers that cannot be stored.') from None
    _run('INSERT INTO labloom_samples (sample_id, service_id, kind, captured_at, values) '
         'VALUES (:sample_id, :service_id, :kind, :captured, :values) '
         'ON CONFLICT (sample_id) WHERE sample_id IS NOT NULL DO NOTHING',
         {'sample_id': str(sample_id), 'service_id': service_id, 'kind': kind,
          'captured': captured, 'values': payload})
    if captured.date() < datetime.now(timezone.utc).date():
        completed_window.cache_clear()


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
    completed_window.cache_clear()


EMPORIA_RESOLUTIONS = {'HOURS': 'hour', 'DAYS': 'day', 'MONTHS': 'month'}
# Legacy keys carry display names. New branch keys carry stable hardware IDs.
EMPORIA_CHART_KEY = {
    'emporia_vue': "(k.channel LIKE 'circuit:%' OR k.channel LIKE 'branch:%')",
    'emporia_evse': "k.channel = 'power'",
}


def chart_rows(kind, start, end, part, zone, device):
    # The ten-minute gap limit means an interval can cross at most one bucket edge.
    # Use elapsed hours for repeated hours at fall-back and local dates for longer buckets.
    boundary = {
        'hour': "bucket + interval '1 hour'",
        'day': "((bucket AT TIME ZONE :zone) + interval '1 day') AT TIME ZONE :zone",
        'month': "((bucket AT TIME ZONE :zone) + interval '1 month') AT TIME ZONE :zone",
    }[part]
    params = dict(kind=kind, part=part, start=start, end=end, zone=zone)
    device_filter = ''
    if device:
        device_filter = "AND (s.values ->> 'device') = :device"
        params['device'] = device
    return _run(f"""
WITH samples AS (
    SELECT s.values, s.captured_at,
           LEAD(s.captured_at) OVER (PARTITION BY s.values ->> 'device' ORDER BY s.captured_at) AS next_at
    FROM labloom_samples s
    WHERE s.kind = :kind {device_filter}
      AND s.captured_at >= CAST(:start AS timestamptz) - interval '10 minutes'
      AND s.captured_at < :end
), spans AS (
    SELECT values, GREATEST(captured_at, :start) AS t0,
           LEAST(COALESCE(next_at, :end), captured_at + interval '10 minutes', :end) AS t1
    FROM samples
), buckets AS (
    SELECT *, date_trunc(:part, t0, :zone) AS bucket FROM spans WHERE t1 > t0
), edges AS MATERIALIZED (
    SELECT *, {boundary} AS edge FROM buckets
), pieces AS (
    SELECT values, bucket AS stamp, EXTRACT(EPOCH FROM LEAST(edge, t1) - t0)::float8 AS seconds FROM edges
    UNION ALL
    SELECT values, edge, EXTRACT(EPOCH FROM t1 - edge)::float8 FROM edges WHERE t1 > edge
)
SELECT k.channel, stamp, SUM(k.watts::float8 * seconds) / 3600000.0,
       p.values -> 'labels' ->> k.channel AS label, p.values ->> 'device' AS serial,
       CASE WHEN k.channel LIKE 'circuit:%' THEN ARRAY(
           SELECT branch.key
           FROM jsonb_each(p.values) branch
           WHERE branch.key LIKE 'branch:%'
             AND jsonb_typeof(branch.value) = 'number'
           ORDER BY branch.key
       ) END AS overlapping
FROM pieces p CROSS JOIN LATERAL jsonb_each(p.values) k(channel, watts)
WHERE {EMPORIA_CHART_KEY[kind]} AND jsonb_typeof(k.watts) = 'number'
GROUP BY k.channel, stamp, label, serial, overlapping ORDER BY stamp, k.channel
""".strip(), params)


def device_rows(kind, start, end):
    return _run("SELECT DISTINCT s.values ->> 'device' FROM labloom_samples s "
                "WHERE s.kind = :kind AND s.captured_at >= CAST(:start AS timestamptz) - interval '10 minutes' "
                "AND s.captured_at < :end", dict(kind=kind, start=start, end=end))


@lru_cache(maxsize=1024)
def completed_window(query, kind, start, end, *args):
    return query(kind, start, end, *args)


def window_rows(query, kind, start, end, *args):
    # Small UTC slices keep each query bounded even at two-second polling.
    # Reuse finished days across refreshes. Split intervals add back into local buckets.
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if start is None or end is None or start >= midnight:
        return query(kind, start, end, *args)
    rows = []
    cursor = start.astimezone(timezone.utc)
    while cursor < min(midnight, end):
        boundary = cursor.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        stop = min(boundary, end)
        rows.extend(completed_window(query, kind, cursor, stop, *args))
        cursor = stop
    if cursor < end:
        rows.extend(query(kind, cursor, end, *args))
    return rows


def emporia_series(kind, resolution, start, end, zone='UTC', device=None):
    if kind not in EMPORIA_CHART_KEY:
        raise HistoryError('Choose an Emporia Vue or Emporia EV Charger integration first.')
    part = EMPORIA_RESOLUTIONS.get(resolution)
    if part is None:
        raise HistoryError('Unknown history resolution.')
    if settings() is None:
        raise HistoryError('The Emporia tab charts the Postgres history, which is not configured. '
                           'Set the LABLOOM_PG_* variables on the container to start recording samples.')
    if start is None or end is None:
        raise HistoryError('Enter an ordered history window with time zone offsets.')
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        raise HistoryError('Enter an ordered history window with time zone offsets.')
    if end - start > timedelta(days=MAX_DAYS + 1):
        raise HistoryError('History window exceeds the maximum retention period.')
    end = min(end, datetime.now(timezone.utc))
    if end <= start:
        return {'resolution': resolution, 'devices': [], 'series': [], 'device_id': ''}
    devices = sorted({str(row[0]) for row in window_rows(device_rows, kind, start, end) if row and row[0]})
    if start is not None and device not in devices:
        device = devices[0] if devices else None
    rows = window_rows(chart_rows, kind, start, end, part, zone, device)
    channels_by_label = {}
    if kind == 'emporia_vue':
        for channel, _, _, *metadata in rows:
            if len(metadata) < 2:
                continue
            label, serial = metadata[:2]
            if channel.startswith('branch:') and serial and label:
                channels_by_label.setdefault((serial, label), set()).add(channel)

    totals = {}
    names = {}
    for channel, bucket, kwh, *metadata in rows:
        label, serial, overlapping = (metadata + [None, None, None])[:3]
        name = 'Charging' if kind == 'emporia_evse' else channel.removeprefix('circuit:')
        # Use the whole chart window to resolve legacy names, including cached days.
        # Keep ambiguous names separate and prefer the hardware reading within a sample.
        if kind == 'emporia_vue' and channel.startswith('circuit:'):
            candidates = channels_by_label.get((serial, name), ())
            if len(candidates) == 1:
                channel = next(iter(candidates))
                if channel in (overlapping or ()):
                    continue
        key = (serial, channel)
        if label:
            names[key] = label
        else:
            names.setdefault(key, name)
        points = totals.setdefault(key, {})
        points[bucket] = points.get(bucket, 0.0) + float(kwh)
    # Flatten the per-device grouping back to channel-only series, keeping
    # same-named circuits from different devices as separate entries.
    display_names = {}
    for (serial, channel), buckets in totals.items():
        name = names[(serial, channel)]
        if Counter(names.values())[name] > 1:
            name += ' (' + channel.removeprefix('branch:') + ')'
        display_names[(serial, channel)] = name
    if len(display_names) != len(set(display_names.values())):
        seen = Counter(display_names.values())
        for key, name in list(display_names.items()):
            if seen[name] > 1 and key[0]:
                display_names[key] = f'{name} ({key[0]})'
    series = []
    for (serial, channel), buckets in totals.items():
        series.append({'name': display_names[(serial, channel)],
                       'points': [{'start': stamp.isoformat(), 'kwh': round(value, 6)}
                                  for stamp, value in sorted(buckets.items())]})
    return {'resolution': resolution, 'devices': [{'device_id': item, 'name': item} for item in devices],
            'device_id': device or '', 'series': series}


LIVE_WINDOW_MINUTES = 30
LIVE_MAX_MINUTES = 240


def live_circuits(rows):
    """Group Vue snapshots by hardware channel, including older name-keyed samples."""
    names = {}
    channels_by_label = {}
    for _, values in rows:
        for channel, label in (values.get('labels') or {}).items():
            if channel.startswith('branch:') and label:
                names[channel] = label
                channels_by_label.setdefault((values.get('device'), label), set()).add(channel)

    circuits = {}
    for stamp, values in rows:
        for key, watts in values.items():
            if not key.startswith(('branch:', 'circuit:')) or type(watts) not in (int, float):
                continue
            channel = key
            if key.startswith('circuit:'):
                candidates = channels_by_label.get((values.get('device'), key.removeprefix('circuit:')), ())
                if len(candidates) == 1:
                    channel = next(iter(candidates))
                    if type(values.get(channel)) in (int, float):
                        continue
            circuits.setdefault(channel, []).append({'t': round(stamp, 1), 'w': round(watts, 1)})

    labels = {key: names.get(key) or (f"Circuit {key.removeprefix('branch:')}" if key.startswith('branch:')
                                     else key.removeprefix('circuit:')) for key in circuits}
    counts = Counter(labels.values())
    return [{'id': key, 'name': f"{name} ({key.removeprefix('branch:')})" if counts[name] > 1 else name,
             'points': circuits[key]} for key, name in sorted(labels.items())]


def emporia_live(kind, minutes=LIVE_WINDOW_MINUTES, device=None):
    """Raw power samples for the live view: near-live watts over the last few minutes.

    The energy chart buckets samples into kWh; the live view instead replays the most
    recent power readings as they were recorded, including the Vue's branch circuits.
    """
    if kind not in EMPORIA_CHART_KEY:
        raise HistoryError('Choose an Emporia Vue or Emporia EV Charger integration first.')
    if settings() is None:
        raise HistoryError('The Emporia tab charts the Postgres history, which is not configured. '
                           'Set the LABLOOM_PG_* variables on the container to start recording samples.')
    minutes = min(LIVE_MAX_MINUTES, max(1, int(minutes)))
    end = datetime.now(timezone.utc)
    devices = sorted({str(row[0]) for row in device_rows(kind, end - timedelta(minutes=minutes), end)
                      if row and row[0]})
    if device not in devices:
        device = devices[0] if devices else None
    device_filter = ''
    params = {'kind': kind, 'minutes': minutes}
    if device:
        device_filter = "AND (s.values ->> 'device') = :device"
        params['device'] = device
    rows = _run(f"""
SELECT EXTRACT(EPOCH FROM s.captured_at)::float8, s.values
FROM labloom_samples s
WHERE s.kind = :kind {device_filter}
  AND s.captured_at >= now() - make_interval(mins => :minutes)
  AND s.captured_at <= now()
ORDER BY s.captured_at
""".strip(), params)
    points = [{'t': round(stamp, 1), 'w': round(values['power'], 1)} for stamp, values in rows
              if type(values.get('power')) in (int, float)]
    return {'minutes': minutes, 'devices': [{'device_id': item, 'name': item} for item in devices],
            'device_id': device or '', 'points': points,
            'circuits': live_circuits(rows) if kind == 'emporia_vue' else []}


def series(service_id, hours=24, points=POINTS, metrics=('power', 'rate')):
    """Return at most one average per visible metric per time bucket.

    hours accepts fractional values so card sparklines can chart a short live window
    (the overview cards request fifteen minutes) instead of a whole day.
    """
    if hours <= 0:
        raise HistoryError('History window must be positive.')
    keys = sorted(set(metrics) & {'power', 'rate'})
    if not keys:
        return {}
    rows = _run("""
SELECT metric, MIN(EXTRACT(EPOCH FROM captured_at)), AVG((values ->> metric)::double precision)
FROM labloom_samples CROSS JOIN unnest(CAST(:keys AS text[])) AS m(metric)
WHERE service_id = :service_id AND captured_at > now() - make_interval(hours => :hours)
  AND captured_at <= now() AND jsonb_typeof(values -> metric) = 'number'
GROUP BY metric, floor(EXTRACT(EPOCH FROM (now() - captured_at)) * CAST(:points AS integer) / (:hours * 3600))
ORDER BY 2
""".strip(), dict(service_id=service_id, keys=keys, hours=float(hours), points=max(1, int(points))))
    output = {}
    for metric, stamp, average in rows:
        output.setdefault(metric, []).append([round(float(stamp)), round(float(average), 3)])
    return output
