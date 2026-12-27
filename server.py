"""LabLoom's local dashboard server.

v2.0 performance notes:
- HTTP/1.1 keep-alive: the dashboard polls every two seconds, so persistent
  connections remove a TCP handshake (and thread churn) from every poll.
- Static assets are read into memory once at startup, pre-compressed, and
  revalidated with ETags, so repeat loads cost a few hundred bytes each.
- JSON responses are gzipped on the fly when the client accepts them.
- Static configuration (catalog, metric specs, options) ships once from
  /api/config instead of riding along on every two-second dashboard poll.
"""
from concurrent.futures import ThreadPoolExecutor
from hashlib import pbkdf2_hmac, sha256
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, Thread
from urllib.parse import parse_qs, quote, urlsplit
from datetime import datetime, timezone
from queue import Empty, Full, Queue
import gzip
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import ssl
import sys
import tempfile
import time
import traceback

import ecovacs
import ecovacs_schedules
import history
import updates
from adapters import CATALOG, ECOVACS, EMPORIA
from metrics import METRICS, OPTIONS, collect_metrics, selected, unraid_numeric

VERSION = '3.3.0'
DATA = Path(os.getenv('LABLOOM_DATA', '/data'))
STATIC = Path(__file__).parent / 'static'
LOGO = Path(__file__).parent / 'assets' / 'labloom-icon.png'
ICONS = {f'/icons/{path.name}': path for path in (STATIC / 'icons').iterdir()
         if path.is_file() and path.suffix in ('.png', '.svg')}
LOCK = Lock()
WORKERS = ThreadPoolExecutor(max_workers=16)
WRITES = Queue(maxsize=512)
SECRET_FIELDS = {'email', 'key', 'password', 'username', 'local_username', 'local_password'}
SESSIONS = {}
ATTEMPTS = {}
CACHE = {}
POLL_STATE = {}
CLIENT_SEEN = 0.0  # last signed-in dashboard poll; the open dashboard refreshes every two seconds
STATE = {'password': None, 'passwordless': False, 'services': [], 'poll_intervals': {},
         'ecovacs_schedules': []}
POLL_DEFAULTS = {kind: {'unraid': 2, 'unifi': 4}.get(kind, 20) for kind in CATALOG}
POLL_MIN, POLL_MAX = 2, 3600
CLIENT_IDLE_AFTER = 30  # grace window: polls every two seconds keep an open dashboard "active"
BANNER_METRICS = ('cpu', 'ram', 'ram_available', 'video', 'render', 'copy', 'enhance')
MAX_POST = 32768
MAX_SERVICES = 200  # cap on saved integrations, enforced on the save path
MAX_HANDLERS = 32  # cap on concurrently running HTTP handlers
COMPRESS_MIN = 512  # below this, gzipping costs more than it saves
# Cloud-metadata / link-local literal IPs blocked for non-local integrations.
# Hostnames that resolve to these addresses cannot be checked here (resolution
# happens at connect time in the adapters); this only blocks literal IPs.
_BLOCKED_NETWORKS = (ipaddress.ip_network('169.254.0.0/16'),)
_BLOCKED_ADDRESSES = {ipaddress.ip_address('fd00:ec2::254')}


CSP = "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"


class Asset:
    """A static file held in memory: raw and gzip bodies plus a content ETag."""

    __slots__ = ('body', 'compressed', 'etag', 'media', 'cache')

    def __init__(self, body, media, cache='public, max-age=0, must-revalidate'):
        self.body = body
        self.etag = '"' + sha256(body).hexdigest()[:32] + '"'
        self.media = media
        self.cache = cache
        self.compressed = None
        if media.startswith(('text/', 'application/json', 'image/svg')):
            compressed = gzip.compress(body, 9)
            if len(compressed) < len(body):
                self.compressed = compressed


def load_assets():
    """Read every static file once at startup so requests are served from memory."""
    assets = {'/': Asset((STATIC / 'index.html').read_bytes(), 'text/html'),
              '/app.js': Asset((STATIC / 'app.js').read_bytes(), 'text/javascript'),
              '/style.css': Asset((STATIC / 'style.css').read_bytes(), 'text/css'),
              '/favicon.png': Asset(LOGO.read_bytes(), 'image/png')}
    for route, path in ICONS.items():
        assets[route] = Asset(path.read_bytes(), 'image/svg+xml' if path.suffix == '.svg' else 'image/png')
    return assets


ASSETS = load_assets()
# The integration catalog never changes while the process runs, so it is serialized once.
CONFIG = {'catalog': CATALOG, 'metrics': METRICS, 'options': OPTIONS}
CONFIG_BODY = json.dumps(CONFIG).encode()
CONFIG_ASSET = Asset(CONFIG_BODY, 'application/json', cache='private, max-age=0, must-revalidate')


def validate_loaded_state(value):
    """Require a persisted state file to be a dict with well-typed known keys."""
    if not isinstance(value, dict):
        raise ValueError('state file must contain a JSON object')
    if 'services' in value and not isinstance(value['services'], list):
        raise ValueError('state file services must be a list')
    if 'poll_intervals' in value and not isinstance(value['poll_intervals'], dict):
        raise ValueError('state file poll_intervals must be an object')
    if 'ecovacs_schedules' in value and not isinstance(value['ecovacs_schedules'], list):
        raise ValueError('state file ecovacs_schedules must be a list')
    if 'password' in value and value['password'] is not None and not isinstance(value['password'], dict):
        raise ValueError('state file password must be an object or null')
    if 'passwordless' in value:
        value = value | {'passwordless': bool(value['passwordless'])}
    return value


def secure_cookie():
    """Secure by default unless bound to loopback, unless explicitly overridden."""
    override = os.getenv('LABLOOM_SECURE_COOKIE')
    if override is not None:
        return override == '1'
    bind = os.getenv('LABLOOM_BIND', '0.0.0.0')
    return bind not in ('127.0.0.1', 'localhost', '::1') and not bind.startswith('127.')


def clean_poll_intervals(intervals):
    if not isinstance(intervals, dict):
        raise ValueError('Provide a polling interval for each integration type you want to change.')
    overrides = {}
    for kind, seconds in intervals.items():
        if kind not in POLL_DEFAULTS:
            raise ValueError('Unknown integration type in polling settings.')
        if type(seconds) is not int or not POLL_MIN <= seconds <= POLL_MAX:
            raise ValueError(f'{CATALOG[kind][0]} must poll between {POLL_MIN} and {POLL_MAX} seconds.')
        if seconds != POLL_DEFAULTS[kind]:
            overrides[kind] = seconds
    return overrides


def save(value):
    # Crash-safe: write to a unique temp file in DATA, fsync it, then atomically
    # replace the state file and fsync the directory so the rename survives a crash.
    fd, temp_name = tempfile.mkstemp(dir=DATA, prefix='.dashboard-', suffix='.tmp')
    try:
        if hasattr(os, 'fchmod'):  # restrict before any bytes are written
            os.fchmod(fd, 0o600)
        else:  # Windows has no fchmod; mkstemp is already private, tighten by path
            os.chmod(temp_name, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps(STATE | value, indent=2))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, DATA / 'dashboard.json')
    except BaseException:
        try:
            os.close(fd)  # no-op if fdopen already closed it
        except OSError:
            pass
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    try:  # best effort: some filesystems do not allow fsync on a directory
        dir_fd = os.open(DATA, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    STATE.update(value)


def password_hash(password, salt):
    return pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), 600_000).hex()


def clean(data, old=None):
    kind = data.get('kind')
    if kind not in CATALOG:
        raise ValueError('Choose an integration type.')
    name, group, fields = CATALOG[kind]
    url = str(data.get('url', '')).strip().rstrip('/')
    parsed = urlsplit(url)
    schemes = ('tcp',) if kind == 'apcups' else ('http', 'https')
    if kind == 'unraid' or kind in EMPORIA or kind in ECOVACS:
        url = ''
    elif parsed.scheme not in schemes or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('Enter a base URL using ' + ' or '.join(schemes) + ' without embedded credentials.')
    else:
        try:
            port = parsed.port
        except ValueError:
            raise ValueError('Enter a valid port.') from None
        if port is not None and port < 1:
            raise ValueError('Enter a valid port.')
        # SSRF guard for non-local kinds only (unraid/apcups/emporia are local by
        # design): block literal cloud-metadata / link-local IPs. RFC1918 and
        # loopback stay allowed for LAN services. Hostnames resolving to these
        # addresses cannot be checked here; resolution happens at connect time.
        if kind != 'apcups':
            try:
                address = ipaddress.ip_address(parsed.hostname)
            except ValueError:
                address = None
            if address is not None and (address in _BLOCKED_ADDRESSES
                                        or any(address in network for network in _BLOCKED_NETWORKS)):
                raise ValueError('Enter a base URL that is not a cloud metadata or link-local address.')
    record = {
        'id': old['id'] if old else secrets.token_hex(12),
        'kind': kind,
        'name': str(data.get('name', '')).strip()[:80] or name,
        'group': str(data.get('group', '')).strip()[:80] or group,
        'url': url,
        'allow_self_signed': data.get('allow_self_signed') is True,
    }
    same_kind = old if old and old['kind'] == kind else {}
    changed = bool(same_kind) and (url != old.get('url', '') or
                                   (record['allow_self_signed'] and not old.get('allow_self_signed')))
    for field in fields:
        previous = same_kind.get(field, '')
        if field in SECRET_FIELDS and changed and previous and not data.get(field):
            raise ValueError('Re-enter credentials after changing the service address or TLS verification.')
        record[field] = str(data.get(field, previous))[:4096]
    if any(ord(ch) < 32 or ord(ch) > 126 for ch in record.get('key', '')):
        raise ValueError('The API key contains invalid header characters.')
    for field, _ in OPTIONS.get(kind, []):
        if changed and field in SECRET_FIELDS and same_kind.get(field) and not data.get(field):
            raise ValueError('Re-enter local credentials after changing the service address or TLS verification.')
        if field.startswith('show_'):
            # Reading toggles default to on for new and pre-toggle cards.
            record[field] = True if field not in data and field not in same_kind else data.get(field, same_kind.get(field)) is True
        else:
            value = data.get(field, same_kind.get(field, ''))
            record[field] = value is True if field == 'viewer_details' else str(value).strip()[:256]
    if same_kind:
        for user, password in (('email', 'password'), ('username', 'password'), ('local_username', 'local_password')):
            if record.get(user) != old.get(user, '') and user in record and old.get(password) and not data.get(password):
                raise ValueError('Re-enter the password after changing the account.')
    if record.get('rate_unit') not in (None, '', 'Mbps', 'MiB/s'):
        raise ValueError('Choose Mbps or MiB/s for transfer rates.')
    if record.get('temp_unit') not in (None, '', '°F', '°C'):
        raise ValueError('Choose °F or °C for sensor temperatures.')
    fields_requested = data.get('metrics', same_kind.get('metrics'))
    if fields_requested is not None:
        allowed = {field['id'] for field in METRICS[kind]}
        if not isinstance(fields_requested, list) or any(not isinstance(field, str) or field not in allowed for field in fields_requested):
            raise ValueError('Choose valid metrics for this integration.')
        record['metrics'] = list(dict.fromkeys(fields_requested))
    if 'key' in fields and not record['key']:
        raise ValueError('Enter an API key or token.')
    if kind in EMPORIA and (not record['email'] or not record['password']):
        raise ValueError('Enter the email and password for your Emporia account.')
    if kind in ECOVACS:
        if not record['email'] or not record['password']:
            raise ValueError('Enter the email and password for your EcoVacs account.')
        country = record.get('country', '').strip().upper()
        if country and not re.fullmatch(r'[A-Z]{2}', country):
            raise ValueError('Enter a two-letter country code, such as US.')
        record['country'] = country
    for field in ('site_id', 'device_id'):
        # EcoVacs device selection accepts a friendly device name, which may
        # contain spaces, so only the other kinds get the strict ID shape.
        if record.get(field) and kind not in ECOVACS and not re.fullmatch(r'[a-zA-Z0-9-]{1,80}', record[field]):
            raise ValueError('Enter a valid UniFi ID.' if kind == 'unifi' else 'Enter a valid device serial.')
    return record


def clean_banner_metrics(value):
    if not isinstance(value, list) or any(item not in BANNER_METRICS for item in value):
        raise ValueError('Choose Unraid banner graphs from CPU, RAM used, RAM available, Video, Render/3D, Copy, and Video Enhance.')
    return list(dict.fromkeys(value))


def emporia_window(params, name):
    """Parse one ISO window bound from the viewer's query string into a datetime."""
    try:
        return datetime.fromisoformat((params.get(name) or [''])[0][:40].replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('Enter a valid history window.') from None


def clean_history_days(value):
    if type(value) is not int or not history.MIN_DAYS <= value <= history.MAX_DAYS:
        raise ValueError(f'History retention must be between {history.MIN_DAYS} and {history.MAX_DAYS} days.')
    return value


def safe_message(record, message):
    for field in SECRET_FIELDS:
        secret = record.get(field)
        if not secret:
            continue
        # Secrets can leak URL-quoted, JSON-escaped, or repr-escaped in errors.
        variants = {secret, repr(secret)[1:-1], quote(secret), json.dumps(secret)[1:-1]}
        if any(variant and variant in message for variant in variants):
            return 'The service request failed. Check credentials and connection settings.'
    return message


def snapshot(record, raw=None, runtime=None):
    try:
        metrics, options, notes = collect_metrics(record, raw, runtime)
        notes = {name: safe_message(record, note) for name, note in notes.items()}
        return {'status': 'online', 'metrics': metrics, 'options': options, 'notes': notes, 'checked': time.time()}
    except ssl.SSLCertVerificationError:
        message = 'Certificate verification failed. Use a trusted certificate or allow an unverified TLS certificate for this integration.'
    except json.JSONDecodeError:
        message = 'The service did not return JSON. Check the base URL.'
    except ValueError as error:
        message = str(error)
        if getattr(error, 'verification_required', False):
            return {'status': 'error', 'error': safe_message(record, message),
                    'verification_required': True, 'checked': time.time()}
    except (OSError, TimeoutError):
        message = 'Could not reach the service. Check the host, port, and Docker network.'
    except Exception:
        # Never swallow the cause silently: the card only shows a generic
        # message, but the container log needs the real exception.
        print(f'LabLoom snapshot failed for {record.get("kind", "?")}:', file=sys.stderr, flush=True)
        traceback.print_exc()
        message = 'The service returned an unexpected response.'
    return {'status': 'error', 'error': safe_message(record, message), 'checked': time.time()}


def collect(record):
    try:
        raw = {} if history.enabled() else None
        with LOCK:
            if not any(item is record for item in STATE['services']):
                return
            runtime = POLL_STATE.setdefault(record['id'], {})
        result = snapshot(record, raw=raw, runtime=runtime)
        captured = datetime.now(timezone.utc)
        with LOCK:
            # Each save replaces the record, even when an edit is later undone.
            if not any(item is record for item in STATE['services']):
                return
            CACHE[record['id']] = result
            if result['status'] == 'online' and raw and any(type(v) in (int, float) for k, v in raw.items() if k != 'device'):
                try:
                    WRITES.put_nowait((record, captured, raw))
                except Full:
                    print('History queue full. Dropping sample.', file=sys.stderr, flush=True)
    except Exception as error:
        # Clear the 'running' flag no matter what happened: a failure here must not
        # wedge the integration out of future polling. The next schedule() tick retries.
        print(f'LabLoom collection failed for {record["kind"]}: {type(error).__name__}', file=sys.stderr, flush=True)
        with LOCK:
            cached = CACHE.get(record['id'])
            if any(item['id'] == record['id'] and item is not record for item in STATE['services']):
                return
            if isinstance(cached, dict) and cached.get('running'):
                CACHE[record['id']] = {key: value for key, value in cached.items() if key != 'running'}


def service_view(record):
    return {field: value for field, value in record.items() if field not in SECRET_FIELDS} | {
        'snapshot': CACHE.get(record['id'], {'status': 'pending'})
    }


def has_ecovacs():
    """True when an EcoVacs integration is configured (caller may hold LOCK)."""
    return any(isinstance(item, dict) and item.get('kind') in ECOVACS for item in STATE.get('services', []))


def dismissed_updates():
    value = STATE.get('dismissed_updates')
    return {str(name): str(version) for name, version in value.items()
            if isinstance(name, str) and isinstance(version, str)} if isinstance(value, dict) else {}


def updates_payload(force=False):
    """Dependency-update status, gated on an EcoVacs integration existing."""
    if not has_ecovacs():
        return {'enabled': False, 'packages': [], 'visible': [], 'has_update': False,
                'checked_at': None, 'error': None, 'dismissed': {}}
    result = updates.check(force=force)
    dismissed = dismissed_updates()
    visible = updates.visible_updates(result['packages'], dismissed)
    return {'enabled': True, 'packages': result['packages'], 'visible': visible,
            'has_update': bool(visible), 'checked_at': result['checked_at'],
            'error': result['error'], 'dismissed': dismissed}


SWEEP_EVERY = 60
SWEPT_AT = 0.0


def sweep():
    """Drop expired sessions and stale login-attempt windows at most once a minute.

    Without this, SESSIONS and ATTEMPTS keep entries forever on a long-running
    instance: expired tokens are only removed during a successful sign-in."""
    global SWEPT_AT
    now = time.time()
    if now - SWEPT_AT < SWEEP_EVERY:
        return
    SWEPT_AT = now
    with LOCK:
        for token in [key for key, expires in SESSIONS.items() if expires <= now]:
            del SESSIONS[token]
        for address in [key for key, attempts in ATTEMPTS.items() if not any(now - stamp < 60 for stamp in attempts)]:
            del ATTEMPTS[address]


def mark_client():
    """Note that a signed-in dashboard just polled, so non-Emporia collection stays on."""
    global CLIENT_SEEN
    CLIENT_SEEN = time.time()


def schedule():
    with LOCK:
        now = time.time()
        intervals = STATE.get('poll_intervals')
        if not isinstance(intervals, dict):
            intervals = {}
        services = STATE.get('services')
        if not isinstance(services, list):
            services = []
        client_open = now - CLIENT_SEEN < CLIENT_IDLE_AFTER
        for record in services:
            if not isinstance(record, dict) or not record.get('id'):
                continue
            if record['kind'] == 'link':  # retired integration; stop polling leftovers from old state files
                continue
            if not client_open and record['kind'] not in EMPORIA:
                # Only Emporia samples around the clock; the rest pause while no one is
                # watching so an idle instance does not keep knocking on every service.
                continue
            cached = CACHE.get(record['id'], {})
            interval = intervals.get(record['kind'], POLL_DEFAULTS.get(record['kind'], 20))
            if cached.get('running') or now - cached.get('checked', 0) < interval:
                continue
            CACHE[record['id']] = cached | {'running': True}
            WORKERS.submit(collect, record)
    sweep()


def stored_schedules():
    """Validated EcoVacs schedules from STATE (caller may hold LOCK)."""
    schedules = STATE.get('ecovacs_schedules')
    return [item for item in schedules if isinstance(item, dict)] if isinstance(schedules, list) else []


def run_ecovacs_schedules(now=None):
    """Fire any EcoVacs schedules due now, regardless of whether a client is open.

    Unlike polling in schedule(), schedules are explicit user actions, so the
    client-idle pause does not apply. Each occurrence is claimed (last_fired
    persisted) under LOCK before dispatching on a worker, so two ticks can
    never fire the same occurrence twice.
    """
    from datetime import datetime as _datetime, timezone as _timezone
    if now is None:
        now = _datetime.now(_timezone.utc)
    with LOCK:
        records = {item['id']: item for item in STATE.get('services', []) if isinstance(item, dict) and item.get('id')}
        due = [(schedule, key) for schedule, key in ecovacs_schedules.due_schedules(stored_schedules(), now)
               if schedule.get('service_id') in records and records[schedule['service_id']].get('kind') in ECOVACS]
        if not due:
            return
        updated = stored_schedules()
        claimed = []
        for schedule, key in due:
            for stored in updated:
                if stored.get('id') == schedule.get('id') and stored.get('last_fired') != key:
                    stored['last_fired'] = key
                    claimed.append((stored, records[stored['service_id']]))
                    break
        if claimed:
            save({'ecovacs_schedules': updated})
    for schedule, record in claimed:
        WORKERS.submit(_fire_ecovacs_schedule, dict(schedule), dict(record))


def _fire_ecovacs_schedule(schedule, record):
    action, params = ecovacs_schedules.control_params_for_schedule(schedule)
    try:
        message = ecovacs.control(*ecovacs.for_record(record), action=action, params=params)
        result, error = message, None
    except Exception as error_:  # robot offline, bad credentials, ...: record, never raise
        print(f'LabLoom EcoVacs schedule {schedule.get("name", schedule.get("id"))} failed: '
              f'{type(error_).__name__}', file=sys.stderr, flush=True)
        result, error = None, 'The robot did not answer. The schedule was marked fired so it will not retry this occurrence.'
    with LOCK:
        updated = stored_schedules()
        for stored in updated:
            if stored.get('id') == schedule.get('id'):
                stored['last_result'] = result
                stored['last_error'] = error
                break
        else:
            return
        save({'ecovacs_schedules': updated})


def history_worker(stop):
    """Keep database I/O off the scheduler and HTTP request paths."""
    pending = None
    retry_delay = 1
    while not stop.is_set() or pending or not WRITES.empty():
        try:
            if not pending:
                try:
                    pending = WRITES.get(timeout=1)
                except Empty:
                    pass
            if pending:
                record, captured, raw = pending
                with LOCK:
                    current = any(item is record for item in STATE['services'])
                if current:
                    history.record(record['id'], record['kind'], raw, captured)
                pending = None
            history.prune(STATE.get('history_days', history.DEFAULT_DAYS))
            retry_delay = 1
        except Exception as error:
            if not isinstance(error, history.TransientError):
                pending = None
            if stop.wait(retry_delay):
                break
            retry_delay = min(60, retry_delay * 2)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'  # keep-alive: the two-second poller reuses one connection
    timeout = 75  # idle keep-alive connections release their thread; clients reconnect silently
    disable_nagle_algorithm = True  # TCP_NODELAY keeps small poll responses off the delayed-ack path
    server_version = 'LabLoom'  # no version in the Server header
    sys_version = ''

    def version_string(self):
        return 'LabLoom'

    def log_message(self, *_):
        pass

    def accepts_gzip(self):
        """True when the client lists gzip without explicitly rejecting it (q=0)."""
        for part in self.headers.get('Accept-Encoding', '').split(','):
            tokens = part.split(';')
            if tokens[0].strip().lower() != 'gzip':
                continue
            for parameter in tokens[1:]:
                if '=' not in parameter:
                    continue
                name, value = parameter.split('=', 1)
                if name.strip().lower() == 'q':
                    try:
                        if float(value.strip()) == 0:
                            return False
                    except ValueError:
                        pass
            return True
        return False

    def _fallback_respond(self, status, payload):
        """Respond to a handler fault once, without double-responding."""
        if getattr(self, '_response_sent', False):
            self.close_connection = True
            return
        try:
            self.respond(status, payload)
        except Exception:
            self.close_connection = True

    def respond(self, status, payload, content_type='application/json', headers=None):
        if content_type == 'application/json':
            payload = json.dumps(payload).encode()
        encoded = None
        if content_type != 'image/png' and len(payload) >= COMPRESS_MIN and self.accepts_gzip():
            encoded = gzip.compress(payload, 6)
            if len(encoded) >= len(payload):
                encoded = None
        body = encoded if encoded is not None else payload
        self._response_sent = True
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        if encoded is not None:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Permissions-Policy', 'none')
        self.send_header('Content-Security-Policy', CSP)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    @staticmethod
    def _etag_matches(header, etag):
        """Accept '*', comma-separated lists, and weak (W/) validators."""
        for candidate in header.split(','):
            candidate = candidate.strip()
            if candidate == '*':
                return True
            if candidate.startswith('W/'):
                candidate = candidate[2:].strip()
            if candidate == etag:
                return True
        return False

    def respond_asset(self, asset):
        """Serve an in-memory static asset with ETag revalidation and gzip."""
        not_modified = self._etag_matches(self.headers.get('If-None-Match', ''), asset.etag)
        self._response_sent = True
        self.send_response(304 if not_modified else 200)
        self.send_header('Content-Type', asset.media)
        self.send_header('ETag', asset.etag)
        self.send_header('Cache-Control', asset.cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Permissions-Policy', 'none')
        self.send_header('Content-Security-Policy', CSP)
        if not_modified:
            self.end_headers()  # 304 responses carry no body and no Content-Length
            return
        compressed = asset.compressed is not None and self.accepts_gzip()
        body = asset.compressed if compressed else asset.body
        if compressed:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def do_HEAD(self):
        # HEAD follows the GET routes; respond() and respond_asset() omit the body.
        self.do_GET()

    def do_GET(self):
        self._response_sent = False
        try:
            return self.get()
        except Exception:
            # A handler fault must still produce a response; without one the client
            # only sees a dropped connection and cannot tell a server bug from a network issue.
            return self._fallback_respond(500, {'error': 'The server could not complete the request.'})

    def get(self):
        path = urlsplit(self.path).path
        asset = ASSETS.get(path)
        if asset is not None:
            return self.respond_asset(asset)
        if path == '/healthz':
            return self.respond(200, {'ok': True})
        if path == '/api/version':
            return self.respond(200, {'version': VERSION})
        if path == '/api/session':
            with LOCK:
                session = {'configured': bool(STATE['password']) or STATE['passwordless'],
                           'passwordless': STATE['passwordless'], 'authenticated': self.authenticated()}
            return self.respond(200, session)
        if not self.authenticated():
            return self.respond(401, {'error': 'Sign in to continue.'})
        if path == '/api/config':
            return self.respond_asset(CONFIG_ASSET)
        if path == '/api/settings':
            with LOCK:
                overrides = STATE.get('poll_intervals', {}).copy()
                days = STATE.get('history_days', history.DEFAULT_DAYS)
                banner = STATE.get('unraid_banner', list(BANNER_METRICS))
            return self.respond(200, {'poll_intervals': overrides, 'defaults': POLL_DEFAULTS,
                                      'min': POLL_MIN, 'max': POLL_MAX,
                                      'history_days': days, 'history': history.status(),
                                      'unraid_banner': banner})
        if path == '/api/dashboard':
            mark_client()
            schedule()
            with LOCK:
                services = [service_view(item) for item in STATE['services'] if item['kind'] != 'link']
                banner = STATE.get('unraid_banner', list(BANNER_METRICS))
            graphs = unraid_numeric() if banner and any(s['kind'] == 'unraid' for s in services) else {}
            return self.respond(200, {'services': services, 'history_enabled': history.enabled(),
                                      'unraid_graphs': {name: value for name, value in graphs.items() if name in banner},
                                      'unraid_ram_total': graphs.get('ram_total')})
        if path == '/api/history':
            params = parse_qs(urlsplit(self.path).query)
            service_id = (params.get('id') or [''])[0]
            try:
                # Fractional hours are allowed so card sparklines can chart a short
                # live window; one minute is the smallest window worth querying.
                hours = min(720, max(1 / 60, float((params.get('hours') or ['24'])[0])))
            except ValueError:
                hours = 24
            with LOCK:
                known = next((item for item in STATE['services'] if item['id'] == service_id), None)
            if not known:
                return self.respond(404, {'error': 'Integration no longer exists.'})
            try:
                keys = sorted(set(selected(known)) & {'power', 'rate'}) if known['kind'] in EMPORIA else []
                samples = history.series(service_id, hours, metrics=keys) if keys and history.enabled() else {}
            except Exception as error:  # do not leak raw exception text to clients
                print(f'LabLoom history query failed: {type(error).__name__}', file=sys.stderr, flush=True)
                return self.respond(200, {'enabled': True, 'series': {}, 'error': 'History is temporarily unavailable.'})
            return self.respond(200, {'enabled': history.enabled(), 'series': samples})
        if path == '/api/emporia/history':
            params = parse_qs(urlsplit(self.path).query)
            zone = (params.get('tz') or ['UTC'])[0]
            if not re.fullmatch(r'[A-Za-z0-9_+/-]{1,64}', zone):
                zone = 'UTC'
            try:
                device = (params.get('device_id') or [''])[0]
                if device and not re.fullmatch(r'[a-zA-Z0-9-]{1,80}', device):
                    raise ValueError('Enter a valid device serial.')
                payload = history.emporia_series(
                    (params.get('kind') or ['emporia_vue'])[0],
                    (params.get('resolution') or ['HOURS'])[0],
                    emporia_window(params, 'start'), emporia_window(params, 'end'), zone, device=device or None)
            except ValueError as error:
                return self.respond(200, {'error': str(error)})
            return self.respond(200, payload)
        if path == '/api/emporia/live':
            params = parse_qs(urlsplit(self.path).query)
            try:
                minutes = int((params.get('minutes') or [''])[0])
            except ValueError:
                minutes = history.LIVE_WINDOW_MINUTES
            try:
                device = (params.get('device_id') or [''])[0]
                if device and not re.fullmatch(r'[a-zA-Z0-9-]{1,80}', device):
                    raise ValueError('Enter a valid device serial.')
                payload = history.emporia_live((params.get('kind') or ['emporia_vue'])[0], minutes,
                                               device=device or None)
            except ValueError as error:
                return self.respond(200, {'error': str(error)})
            return self.respond(200, payload)
        if path == '/api/updates':
            return self.respond(200, updates_payload())
        if path == '/api/ecovacs/schedules':
            params = parse_qs(urlsplit(self.path).query)
            service_id = (params.get('id') or [''])[0]
            with LOCK:
                record = next((item for item in STATE['services'] if item['id'] == service_id), None)
                schedules = [dict(item) for item in stored_schedules() if item.get('service_id') == service_id]
            if not record or record['kind'] not in ECOVACS:
                return self.respond(404, {'error': 'EcoVacs integration not found.'})
            from datetime import datetime as _datetime, timezone as _timezone
            now = _datetime.now(_timezone.utc)
            for stored in schedules:
                upcoming = ecovacs_schedules.next_occurrence(stored, now)
                stored['next'] = upcoming.isoformat() if upcoming else None
            return self.respond(200, {'schedules': schedules})
        if path in ('/api/ecovacs/rooms', '/api/ecovacs/scenarios', '/api/ecovacs/page', '/api/ecovacs/map'):
            params = parse_qs(urlsplit(self.path).query)
            with LOCK:
                record = next((item for item in STATE['services'] if item['id'] == (params.get('id') or [''])[0]), None)
            if not record or record['kind'] not in ECOVACS:
                return self.respond(404, {'error': 'EcoVacs integration not found.'})
            try:
                if path == '/api/ecovacs/rooms':
                    return self.respond(200, {'rooms': ecovacs.rooms(*ecovacs.for_record(record))})
                if path == '/api/ecovacs/page':
                    return self.respond(200, ecovacs.page(*ecovacs.for_record(record)))
                if path == '/api/ecovacs/map':
                    return self.respond(200, {'svg': ecovacs.map_svg(*ecovacs.for_record(record))})
                return self.respond(200, {'scenarios': ecovacs.scenarios(*ecovacs.for_record(record))})
            except ValueError as error:
                return self.respond(200, {'error': safe_message(record, str(error))})
            except Exception:
                return self.respond(200, {'error': 'The robot did not answer. Try again shortly.'})
        self.respond(404, {'error': 'Page not found.'})

    def authenticated(self):
        return STATE['passwordless'] or SESSIONS.get(self.token(), 0) > time.time()

    def token(self):
        cookie = SimpleCookie()
        cookie.load(self.headers.get('Cookie', ''))
        return cookie['labloom'].value if 'labloom' in cookie else ''

    def do_POST(self):
        self._response_sent = False
        # Framing we cannot trust must close the connection: an unread or
        # chunked body would otherwise desynchronize keep-alive parsing.
        if self.headers.get('Transfer-Encoding'):
            self.close_connection = True
            return self.respond(400, {'error': 'Invalid request length.'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            self.close_connection = True
            return self.respond(400, {'error': 'Invalid request length.'})
        if length < 0:
            self.close_connection = True
            return self.respond(400, {'error': 'Invalid request length.'})
        if length == 0 or length > MAX_POST:
            if length > MAX_POST:  # oversized: do not drain, just close after the 400
                self.close_connection = True
            return self.respond(400, {'error': 'Invalid request length.'})
        body = self.rfile.read(length)
        try:
            if self.headers.get_content_type() != 'application/json':
                return self.respond(415, {'error': 'Expected JSON.'})
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError('Expected an object.')
            self.post(urlsplit(self.path).path, data)
        except (ValueError, TypeError, KeyError) as error:
            self._fallback_respond(400, {'error': str(error)})
        except Exception:
            self._fallback_respond(500, {'error': 'The server could not complete the request.'})

    def post(self, path, data):
        if path in ('/api/setup', '/api/login'):
            return self.sign_in(path, data)
        if path == '/api/passwordless':
            with LOCK:
                if not self.authenticated():
                    return self.respond(401, {'error': 'Sign in to continue.'})
                save({'password': None, 'passwordless': True})
                SESSIONS.clear()
            return self.respond(200, {'ok': True})
        if path == '/api/password':
            with LOCK:
                if not STATE['passwordless']:
                    return self.respond(409, {'error': 'A password is already required or setup is incomplete.'})
                self.enable_password(data.get('password'))
            return self.respond(200, {'ok': True})
        if not self.authenticated():
            return self.respond(401, {'error': 'Sign in to continue.'})
        if path == '/api/ecovacs/action':
            with LOCK:
                record = next((item for item in STATE['services'] if item['id'] == data.get('id')), None)
            if not record or record['kind'] not in ECOVACS:
                return self.respond(404, {'error': 'EcoVacs integration not found.'})
            if not isinstance(data.get('action'), str) or not data['action']:
                return self.respond(400, {'error': 'Choose an EcoVacs action.'})
            params = {key: value for key, value in data.items() if key not in ('id', 'action')}
            try:
                message = ecovacs.control(*ecovacs.for_record(record), action=data['action'], params=params)
            except ValueError as error:
                return self.respond(200, {'error': safe_message(record, str(error))})
            except Exception:
                return self.respond(200, {'error': 'The robot did not answer the command. Try again shortly.'})
            CACHE.pop(record['id'], None)
            return self.respond(200, {'ok': True, 'message': message})
        if path == '/api/ecovacs/schedules':
            if data.get('action') == 'delete':
                with LOCK:
                    schedules = stored_schedules()
                    kept = [item for item in schedules if item.get('id') != data.get('id')]
                    if len(kept) == len(schedules):
                        return self.respond(404, {'error': 'Schedule no longer exists.'})
                    save({'ecovacs_schedules': kept})
                return self.respond(200, {'ok': True})
            with LOCK:
                existing = next((item for item in stored_schedules() if item.get('id') == data.get('id')), None)
                if data.get('id') and not existing:
                    return self.respond(404, {'error': 'Schedule no longer exists.'})
                record = next((item for item in STATE['services']
                               if item['id'] == data.get('service_id')), None)
                if not record or record['kind'] not in ECOVACS:
                    return self.respond(404, {'error': 'EcoVacs integration not found.'})
                schedule = ecovacs_schedules.validate_schedule(data, existing)
                schedules = stored_schedules()
                if not existing and len([item for item in schedules
                                          if item.get('service_id') == record['id']]) >= ecovacs_schedules.MAX_SCHEDULES_PER_SERVICE:
                    return self.respond(400, {'error': f'At most {ecovacs_schedules.MAX_SCHEDULES_PER_SERVICE} schedules per integration.'})
                if existing:
                    schedules = [schedule if item.get('id') == existing['id'] else item for item in schedules]
                else:
                    schedules = schedules + [schedule]
                save({'ecovacs_schedules': schedules})
            return self.respond(200, {'ok': True, 'schedule': schedule})
        if path == '/api/ecovacs/verify':
            with LOCK:
                record = next((item for item in STATE['services'] if item['id'] == data.get('id')), None)
            if record and record['kind'] not in ECOVACS:
                return self.respond(404, {'error': 'EcoVacs integration not found.'})
            email = record['email'] if record else str(data.get('email') or '').strip()
            password = record['password'] if record else str(data.get('password') or '')
            country = ((record.get('country') if record else None) or data.get('country') or 'US').upper()
            action = data.get('action')
            try:
                if action == 'request':
                    ecovacs.request_verification(email, password, country)
                    return self.respond(200, {'ok': True, 'message': 'Verification code sent. Check your email.'})
                if action == 'verify':
                    ecovacs.verify_device(email, password, str(data.get('code') or ''), country)
                    if record:
                        CACHE.pop(record['id'], None)
                    return self.respond(200, {'ok': True, 'message': 'Device verified. Testing the connection again…'})
            except ValueError as error:
                print(f'LabLoom EcoVacs verification failed: {type(error).__name__}: {error}', file=sys.stderr, flush=True)
                return self.respond(200, {'error': safe_message(record or {}, str(error))})
            except Exception:
                print('LabLoom EcoVacs verification failed:', file=sys.stderr, flush=True)
                traceback.print_exc()
                return self.respond(200, {'error': 'EcoVacs did not answer the verification request. Try again shortly.'})
            return self.respond(400, {'error': 'Choose a verification action.'})
        if path == '/api/updates/check':
            if not has_ecovacs():
                return self.respond(200, {'enabled': False, 'packages': [], 'visible': [], 'has_update': False})
            return self.respond(200, updates_payload(force=True))
        if path == '/api/updates/dismiss':
            if not has_ecovacs():
                return self.respond(404, {'error': 'Dependency updates are only shown with an EcoVacs integration.'})
            incoming = {}
            if isinstance(data.get('dismissed'), dict):
                incoming = {str(name)[:80]: str(version)[:40] for name, version in data['dismissed'].items()
                            if isinstance(name, str) and isinstance(version, str) and name and version}
            if isinstance(data.get('name'), str) and isinstance(data.get('latest'), str):
                incoming[data['name'][:80]] = data['latest'][:40]
            if not incoming:
                return self.respond(400, {'error': 'Choose a package and version to dismiss.'})
            with LOCK:
                save({'dismissed_updates': dismissed_updates() | incoming})
            return self.respond(200, updates_payload())
        if path == '/api/settings':
            intervals = clean_poll_intervals(data.get('poll_intervals'))
            changes = {'poll_intervals': intervals}
            if 'history_days' in data:
                changes['history_days'] = clean_history_days(data['history_days'])
            if 'unraid_banner' in data:
                changes['unraid_banner'] = clean_banner_metrics(data['unraid_banner'])
            with LOCK:
                save(changes)
            return self.respond(200, changes)
        if path == '/api/test-history':
            try:
                history.ping()
            except history.HistoryError as error:
                return self.respond(200, {'error': str(error)})
            return self.respond(200, {'ok': True})
        if path == '/api/logout':
            with LOCK:
                SESSIONS.pop(self.token(), None)
            return self.respond(200, {}, headers={'Set-Cookie': 'labloom=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict'})
        with LOCK:
            services = STATE['services']
            old = next((item for item in services if item['id'] == data.get('id')), None)
            if data.get('id') and not old:
                return self.respond(404, {'error': 'Integration no longer exists.'})
            if path == '/api/delete' and old:
                changes = {'services': [item for item in services if item != old]}
                if old.get('kind') in ECOVACS:
                    changes['ecovacs_schedules'] = [item for item in stored_schedules()
                                                     if item.get('service_id') != old['id']]
                save(changes)
                CACHE.pop(old['id'], None)
                POLL_STATE.pop(old['id'], None)
            elif path == '/api/move' and old:
                items = services.copy()
                current = items.index(old)
                direction = -1 if data.get('direction') == 'up' else 1
                target = current + direction
                # New clients identify the adjacent visible sibling, including when filtered.
                if 'adjacent_id' in data:
                    target = next((i for i, item in enumerate(items)
                                   if item['id'] == data['adjacent_id'] and item.get('group') == old.get('group')), -1)
                    if target < 0 or (target - current) * direction <= 0:
                        return self.respond(409, {'error': 'Dashboard order changed. Refresh and try again.'})
                if 0 <= target < len(items):
                    items[current], items[target] = items[target], items[current]
                    save({'services': items})
            elif path in ('/api/save', '/api/test'):
                record = clean(data, old)
                if path == '/api/save':
                    if not old and len(services) >= MAX_SERVICES:
                        return self.respond(400, {'error': f'At most {MAX_SERVICES} integrations can be configured.'})
                    if record.get('allow_self_signed'):
                        print(f"Warning: allow_self_signed enabled for '{record.get('name', record.get('kind', ''))}'", file=sys.stderr, flush=True)
                    save({'services': [record if item == old else item for item in services] if old else services + [record]})
                    CACHE.pop(record['id'], None)
                    POLL_STATE.pop(record['id'], None)
            else:
                return self.respond(404, {'error': 'Action not found.'})
        if path == '/api/test':
            return self.respond(200, snapshot(record))
        self.respond(200, {'ok': True})

    def sign_in(self, path, data):
        password = data.get('password', '')
        with LOCK:
            existing = STATE['password']
            if path == '/api/setup' and (existing or STATE['passwordless']):
                return self.respond(409, {'error': 'LabLoom is already set up.'})
            if path == '/api/setup' and data.get('passwordless') is True:
                save({'password': None, 'passwordless': True})
                return self.respond(200, {'ok': True})
            if not isinstance(password, str) or not 1 <= len(password) <= 256:
                raise ValueError('Enter a valid password.')
            now = time.time()
            address = self.client_address[0]
            recent = [attempt for attempt in ATTEMPTS.get(address, []) if now - attempt < 60]
            if len(recent) >= 6:
                return self.respond(429, {'error': 'Too many attempts. Try again in a minute.'})
            ATTEMPTS[address] = recent + [now]
            credential = existing
        # PBKDF2 takes a few hundred milliseconds; running it outside the global lock
        # keeps one visitor's sign-in from stalling every other request. If the stored
        # password changes mid-flight the attempt fails and the client simply retries.
        digest = password_hash(password, credential['salt']) if credential else None
        with LOCK:
            if path == '/api/setup':
                if STATE['password'] or STATE['passwordless']:
                    return self.respond(409, {'error': 'LabLoom is already set up.'})
                self.enable_password(password)
            elif (credential is None or STATE['password'] is not credential
                  or not hmac.compare_digest(credential['digest'], digest)):
                return self.respond(401, {'error': 'Incorrect password.'})
            ATTEMPTS.pop(address, None)
            for token in list(SESSIONS):
                if SESSIONS[token] <= now:
                    del SESSIONS[token]
            token = secrets.token_urlsafe(32)
            SESSIONS[token] = now + 86400
        secure = '; Secure' if secure_cookie() else ''
        self.respond(200, {'ok': True}, headers={'Set-Cookie': f'labloom={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=86400{secure}'})

    @staticmethod
    def enable_password(password):
        if not isinstance(password, str) or not 12 <= len(password) <= 256:
            raise ValueError('Use a password between 12 and 256 characters.')
        salt = secrets.token_hex(16)
        save({'password': {'salt': salt, 'digest': password_hash(password, salt)}, 'passwordless': False})
        SESSIONS.clear()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64  # room for bursts of concurrent pollers instead of a 5-deep backlog
    _handler_slots = BoundedSemaphore(MAX_HANDLERS)

    def process_request_thread(self, request, client_address):
        # Cap concurrent handlers; excess connections are closed promptly
        # instead of spawning unbounded handler threads.
        if not self._handler_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._handler_slots.release()

    def handle_error(self, request, client_address):
        # Idle keep-alive timeouts and clients hanging up are normal traffic, not bugs.
        if isinstance(sys.exc_info()[1], (TimeoutError, ConnectionError)):
            return
        super().handle_error(request, client_address)


def ticker(stop):
    """Background scheduler; a failure must never kill the thread.

    EcoVacs schedules run on every tick too, independent of schedule()'s
    client-idle pause, so a scheduled clean fires with no browser open.
    """
    while not stop.wait(1.0):
        try:
            schedule()
        except Exception as error:
            print(f'LabLoom scheduler tick failed: {type(error).__name__}: {error}', file=sys.stderr, flush=True)
        try:
            run_ecovacs_schedules()
        except Exception as error:
            print(f'LabLoom EcoVacs schedule tick failed: {type(error).__name__}: {error}', file=sys.stderr, flush=True)


if __name__ == '__main__':
    os.umask(0o077)
    DATA.mkdir(parents=True, exist_ok=True)
    if (DATA / 'dashboard.json').exists():
        try:
            STATE.update(validate_loaded_state(json.loads((DATA / 'dashboard.json').read_text())))
        except (ValueError, OSError) as error:
            # Refuse to start on a corrupt state file: continuing would silently reset
            # the dashboard and the next save would overwrite the real configuration.
            print(f'LabLoom could not read {DATA / "dashboard.json"}: {error}', flush=True)
            sys.exit(1)
    try:
        port = int(os.getenv('PORT', '8080'))
    except ValueError:
        print('LabLoom PORT must be an integer between 1 and 65535.', flush=True)
        sys.exit(1)
    if not 1 <= port <= 65535:
        print('LabLoom PORT must be between 1 and 65535.', flush=True)
        sys.exit(1)
    print(f'LabLoom listening on port {port}', flush=True)
    server = Server((os.getenv('LABLOOM_BIND', '0.0.0.0'), port), Handler)

    # The kernel ignores default-action signals for PID 1, so without a handler
    # docker stop would only kill the container after the SIGKILL grace period.
    def request_shutdown(*_):
        Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    # Emporia must sample around the clock even with no browser open, so a background
    # tick runs the same schedule() pass a browser poll triggers. Other integrations
    # only sample while a dashboard is open (or was seen within CLIENT_IDLE_AFTER);
    # schedule() is LOCK-guarded and throttled per integration, so a concurrent
    # /api/dashboard call is harmless. EcoVacs schedules are the exception:
    # run_ecovacs_schedules() fires them on every tick regardless.
    stop_ticker = Event()
    writer = Thread(target=history_worker, args=(stop_ticker,), daemon=True, name='labloom-history')
    writer.start()
    Thread(target=ticker, args=(stop_ticker,), daemon=True, name='labloom-scheduler').start()
    try:
        server.serve_forever()
    finally:
        stop_ticker.set()
        print('LabLoom shutting down', flush=True)
        WORKERS.shutdown(wait=False, cancel_futures=True)
        writer.join(timeout=3)
