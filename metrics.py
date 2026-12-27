"""Selectable, read-only dashboard metrics with independent data sources."""
from datetime import datetime, timedelta, timezone
import http.client
import json
import math
import os
from pathlib import Path
from threading import BoundedSemaphore
from contextlib import nullcontext
from time import time, monotonic
from urllib.parse import quote, urlencode
from xml.etree import ElementTree

import ecovacs
import emporia
from adapters import ECOVACS, EMPORIA, Client, ServiceError, apcups, traffic


# Stable identifiers are persisted. A leading asterisk marks a default.
SPEC = {
    'radarr': ('*queued:Active downloads|*imports:Imports needing attention|*health:Health warnings|missing:Monitored movies missing|'
               'owned:Movies with files|upcoming:Upcoming releases (7 days)|space:Free space by root folder|queue:Queue details'),
    'sonarr': ('*queued:Active downloads|*imports:Imports needing attention|*health:Health warnings|missing:Missing monitored episodes|'
               'upcoming:Episodes airing (7 days)|series:Monitored series|space:Free space by root folder|queue:Queue details'),
    'lidarr': ('*queued:Active downloads|*imports:Imports needing attention|*health:Health warnings|missing:Missing monitored tracks|'
               'owned:Artists with files|upcoming:Albums releasing (7 days)|artists:Monitored artists|space:Free space by root folder|queue:Queue details'),
    'slskd': ('*connection:Soulseek connection|*down:Active downloads|*up:Active uploads|*queued:Queued downloads|'
              'queued_uploads:Queued uploads|down_rate:Download rate|up_rate:Upload rate|rates:Download / upload rates|failed:Failed transfers|'
              'shared:Shared files|scan:Share scan|transfers:Active transfers|messages:Unread messages'),
    'qbittorrent': ('*down_rate:Download rate|*up_rate:Upload rate|*down:Active downloads|*seeding:Seeding|'
                    'rates:Download / upload rates|stalled:Stalled torrents|errors:Errored torrents|paused:Paused torrents|space:Download volume free|'
                    'received:Downloaded this session|sent:Uploaded this session|torrents:Active torrents'),
    'deluge': ('*connection:Daemon connection|*down_rate:Download rate|*up_rate:Upload rate|*down:Active downloads|*seeding:Seeding|'
               'rates:Download / upload rates|queued:Queued torrents|paused:Paused torrents|errors:Errored torrents|'
               'space:Download folder free|peers:Connected peers|torrents:Active torrents'),
    'sabnzbd': ('*status:Queue status|*queued:Active downloads|*down_rate:Download rate|*remaining:Queue remaining|'
                'eta:Queue time left|warnings:Warnings|temporary_space:Temporary folder free|complete_space:Completed folder free|'
                'failed:Failed jobs|postprocessing:Post-processing jobs|today:Downloaded today|queue:Queue details|history:Recent history'),
    'jellyfin': ('*playing:Playing|*paused:Paused|*transcodes:Transcodes|now:Now playing|libraries:Library counts|recent:Recently added'),
    'plex': ('*playing:Playing|*paused:Paused|*transcodes:Transcodes|now:Now playing|local:Local streams|remote:Remote streams|'
             'libraries:Library counts|recent:Recently added'),
    'seerr': ('*pending:Pending requests|*approved:Approved requests|*available:Available requests|failed:Failed requests|'
              'total:All requests|issues:Open issues|recent:Recent requests'),
    'audiobookshelf': ('*items:Library items|*duration:Audio hours|*storage:Library storage|libraries:Libraries|authors:Authors|'
                       'recent:Recently added|progress:Continue Listening|today:Listening today|all_time:Listening all time'),
    'immich': ('*photos:Photos|*videos:Videos|*free:Disk free|*failed:Failed jobs|storage:Media storage|jobs:Jobs by type|users:Usage by user'),
    'unifi': ('*down_rate:WAN download|*up_rate:WAN upload|*sample:Gateway sample|*offline:Offline devices|'
              'clients:Connected clients|uptime:Gateway uptime|cpu:Gateway CPU|memory:Gateway memory|updates:Device updates|'
              'latency:WAN latency|loss:WAN packet loss|failover:WAN failover state'),
    'unifi_protect_sensors': ('*count:Environmental sensors|*sensors:Sensor readings|*leaks:Leak reports|*battery:Low battery'),
    'apcups': ('*power:Power|*battery:Battery|*runtime:Estimated runtime|*load:Load|voltage:Input voltage|'
               'on_battery:Time on battery|last_transfer:Last transfer reason|transfers:Transfers since daemon start|self_test:Last self-test'),
    'unraid': ('*cpu:CPU usage|*ram:RAM used|*ram_available:RAM available|*video:Intel iGPU Video|*render:Intel iGPU Render/3D|'
               'ram_total:RAM total|copy:Intel iGPU Copy|enhance:Intel iGPU Video Enhance|system_age:CPU / RAM sample age|gpu_age:iGPU sample age'),
    'emporia_vue': ('*power:Whole-home power|*circuits:Circuit breakdown|*connection:Monitor connection'),
    'emporia_evse': ('*status:Charger status|*rate:Charge rate|*session:Current session|*power:Charging power'),
    'ecovacs': ('*state:Robot state|*battery:Battery|*station:Station|*suction:Suction|*work_mode:Work mode|'
                'water:Water level|last_clean:Last clean|totals:Totals|lifespan:Component lifespan|error:Error|rooms:Rooms'),
}
METRICS = {
    kind: [{'id': ident.lstrip('*'), 'label': label, 'default': ident.startswith('*')}
           for ident, label in (item.split(':', 1) for item in spec.split('|'))]
    for kind, spec in SPEC.items()
}
OPTIONS = {
    'qbittorrent': [('category', 'Torrent category'), ('rate_unit', 'Transfer rate units')],
    'deluge': [('rate_unit', 'Transfer rate units')],
    'slskd': [('rate_unit', 'Transfer rate units')],
    'audiobookshelf': [('library_id', 'Audiobookshelf library')],
    'unifi': [('legacy_site', 'UniFi local site slug (WAN health)'), ('local_username', 'UniFi local username (optional)'),
              ('local_password', 'UniFi local password (optional)')],
    'jellyfin': [('viewer_details', 'Include viewer and device names')],
    'plex': [('viewer_details', 'Include viewer and device names')],
    'emporia_vue': [('device_id', 'Vue serial (optional)')],
    'emporia_evse': [('device_id', 'Charger serial (optional)')],
    'ecovacs': [('device_id', 'Device name or ID (optional)'), ('country', 'Country code (default US)')],
    'unifi_protect_sensors': [('temp_unit', 'Temperature units'),
                              ('show_temperature', 'Show temperature'), ('show_humidity', 'Show relative humidity'),
                              ('show_light', 'Show ambient light'), ('show_battery', 'Show battery'),
                              ('show_state', 'Show connection state'),
                              ('sensor_names', 'Sensors to show (optional)')],
}


def selected(config):
    fields = METRICS[config['kind']]
    metrics = config.get('metrics')
    if metrics is None:
        metrics = [field['id'] for field in fields if field['default']]
    return metrics


def size(value):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(amount) or amount < 0:
        return None
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if amount < 1024 or unit == 'TiB':
            return f'{amount:,.1f} {unit}'
        amount /= 1024


def duration(seconds):
    if seconds is None or seconds < 0:
        return None
    minutes = int(seconds) // 60
    hours, minutes = divmod(minutes, 60)
    return f'{hours:,}h {minutes}m' if hours else f'{minutes}m'


def pct(value, factor=1):
    return f'{value * factor:.1f}%' if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0 else None


def sqft(area):
    try:
        value = float(area)
    except (TypeError, ValueError):
        return None
    return f'{round(value * 10.7639):,} sq ft' if math.isfinite(value) else None


def rate(value):
    return traffic(value) if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0 else None


def watts(value):
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return f'{value / 1000:,.2f} kW' if value >= 1000 else f'{value:,.0f} W'


def torrent_rates(down, up, units):
    def display(value):
        if units == 'MiB/s' and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
            return f'{value / 1024**2:,.2f} MiB/s'
        return rate(value)
    down, up = display(down), display(up)
    combined = details(f'↓ {down}' if down else '↓ Unavailable', f'↑ {up}' if up else '↑ Unavailable') if down or up else None
    return {'down_rate': down, 'up_rate': up, 'rates': combined}


def details(*parts):
    return ' · '.join(str(part) for part in parts if part is not None and part != '')[:500]


# Endpoints that only exist as full lists (libraries, torrent queues, slskd transfers)
# can be large on busy instances; LabLoom reduces them to counts locally.
LIST_LIMIT = 64_000_000
LARGE_READS = BoundedSemaphore(2)
INVENTORY_TTL = 300


def query(path, **params):
    return path + '?' + urlencode(params)


def segment(value):
    return quote(str(value), safe='')


class Reader:
    def __init__(self, config):
        self.client = Client(config)
        self.runtime = {}
        self.ids = set(selected(config))
        self.values = {}
        self.raw = {}  # numeric originals for history logging, keyed by metric id
        self.failures = []
        self.notes = {}
        self.successes = 0
        key = config.get('key', '')
        self.headers = {'X-Api-Key': key}

    def get(self, path, **kwargs):
        if 'headers' not in kwargs:
            kwargs['headers'] = self.headers
        return self.client.request(path, **kwargs)

    def source(self, keys, load, summarize, *, probe=False, inventory=False, large=False):
        if not probe and self.ids.isdisjoint(keys):
            return
        try:
            cached = self.runtime.get(keys) if inventory else None
            if cached and cached[0] > monotonic():
                values = cached[1]
            else:
                with LARGE_READS if large else nullcontext():
                    values = summarize(load())
                if inventory:
                    self.runtime[keys] = (monotonic() + INVENTORY_TTL, values)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ElementTree.ParseError,
                http.client.HTTPException, OverflowError, ZeroDivisionError) as error:
            if isinstance(error, TimeoutError):
                reason = 'The request timed out before the service replied.'
            elif isinstance(error, (OSError, http.client.HTTPException, UnicodeError)):
                reason = 'The service request failed. Check the address and connection.'
            else:
                reason = str(error) or type(error).__name__
            for key in keys:
                self.notes[key] = reason
            self.failures.append(error)
        else:
            self.successes += 1
            self.values.update(values)


def arr(config, r):
    is_movie = config['kind'] == 'radarr'
    is_music = config['kind'] == 'lidarr'
    base = '/api/v1' if is_music else '/api/v3'
    include = {'includeMovie': 'true'} if is_movie else (
        {'includeArtist': 'true', 'includeTrack': 'true'} if is_music else {'includeSeries': 'true', 'includeEpisode': 'true'})
    def listing(path):
        # Full-library listings can be large and slow on big collections.
        return r.get(path, limit=LIST_LIMIT, timeout=15)

    r.source(('health',), lambda: r.get(base + '/health'), lambda data: {'health': len(data)}, probe=True)

    def queue_data():
        if r.ids.isdisjoint(('imports', 'queue')):
            return r.get(query(base + '/queue', page=1, pageSize=1))
        output = []
        page = 1
        while True:
            response = r.get(query(base + '/queue', page=page, pageSize=100, **include))
            batch = response['records']
            output.extend(batch)
            total = response['totalRecords']
            if len(output) >= total or not batch:
                return {'totalRecords': total, 'records': output}
            if page == 20:
                return {'totalRecords': total, 'records': output, 'truncated': True}
            page += 1

    def queue_summary(data):
        entries = data.get('records', [])
        def warning(item):
            return str(item.get('trackedDownloadState', '')).lower() in ('importpending', 'importblocked', 'importfailed') and (
                str(item.get('trackedDownloadStatus', '')).lower() in ('warning', 'error')
                or str(item.get('trackedDownloadState', '')).lower() in ('importblocked', 'importfailed')
            )
        rows = []
        for item in sorted(entries, key=lambda item: not warning(item))[:5]:
            total = item.get('size') or 0
            left = item.get('sizeleft')
            progress = pct((total - left) / total, 100) if total and left is not None else None
            reasons = [message for section in item.get('statusMessages', []) for message in section.get('messages', [])]
            title, subtitle = item.get('title'), None
            if is_movie:
                title = (item.get('movie') or {}).get('title') or title
            elif is_music:
                title = (item.get('artist') or {}).get('title') or title
                subtitle = (item.get('album') or {}).get('title')
            else:
                title = (item.get('series') or {}).get('title') or title
                subtitle = (item.get('episode') or {}).get('title')
            rows.append(details(title, subtitle, progress, item.get('timeleft'), reasons[0] if reasons else item.get('errorMessage')))
        return {'queued': data['totalRecords'], 'imports': None if data.get('truncated') else sum(map(warning, entries)),
                'queue': rows}

    r.source(('queued', 'imports', 'queue'), queue_data, queue_summary)
    if is_movie:
        r.source(('missing', 'owned'), lambda: listing(base + '/movie'), lambda items: {
            'missing': sum(item.get('monitored') is True and item.get('hasFile') is False for item in items),
            'owned': sum(item.get('hasFile') is True for item in items)}, inventory=True, large=True)
    else:
        r.source(('missing',), lambda: r.get(query(base + '/wanted/missing', page=1, pageSize=1, monitored='true')),
                 lambda data: {'missing': data['totalRecords']})
        if is_music:
            r.source(('owned', 'artists'), lambda: listing(base + '/artist'), lambda items: {
                'owned': sum(item.get('hasFile') is True for item in items),
                'artists': sum(item.get('monitored') is True for item in items)}, inventory=True, large=True)
        else:
            r.source(('series',), lambda: listing(base + '/series'),
                     lambda items: {'series': sum(item.get('monitored') is True for item in items)}, inventory=True, large=True)
    if 'upcoming' in r.ids:
        first = datetime.now(timezone.utc).date()
        last = first + timedelta(days=7)
        r.source(('upcoming',), lambda: r.get(query(base + '/calendar', start=first.isoformat(), end=last.isoformat())),
                 lambda items: {'upcoming': len(items)})
    def root_space():
        roots = r.get(base + '/rootfolder')
        return roots, r.get(base + '/diskspace') if any(root.get('freeSpace') is None for root in roots) else None
    def root_summary(data):
        roots, disks = data
        rows = []
        for root in roots:
            free = root.get('freeSpace')
            if free is None and disks:
                path = root['path']
                matches = [disk for disk in disks if path == disk['path'] or path.startswith(disk['path'].rstrip('/\\') + '/')
                           or path.startswith(disk['path'].rstrip('/\\') + '\\')]
                if matches:
                    free = max(matches, key=lambda disk: len(disk['path'])).get('freeSpace')
            rows.append(details(root['path'], size(free) or 'Unavailable'))
        return {'space': rows}
    r.source(('space',), root_space, root_summary)


def slskd(config, r):
    root = '/api/v0'
    units = config.get('rate_unit')
    def application(data):
        server = data['server']
        shares = data.get('shares') or data.get('share') or {}
        connected = server.get('isConnected')
        scanning = shares.get('isScanning')
        return {'connection': None if connected is None else 'Connected' if connected else 'Disconnected',
                'shared': shares.get('fileCount', shares.get('files')),
                'scan': shares.get('scanState') if scanning is None else 'Scanning' if scanning else 'Idle'}
    r.source(('connection', 'shared', 'scan'), lambda: r.get(root + '/application'), application, probe=True)
    if 'messages' in r.ids:
        # slskd tracks read state for private conversations; sum the unacknowledged counts.
        def unread(data):
            conversations = data.get('conversations') if isinstance(data, dict) else data
            return {'messages': sum(int(conversation.get('unAcknowledgedMessageCount') or 0)
                                    for conversation in conversations or [])}
        r.source(('messages',), lambda: r.get(root + '/conversations'), unread)
    results = {}
    totals = {}
    def summarize(users, direction):
        items = [file for user in users for directory in user.get('directories', []) for file in directory.get('files', [])]
        def in_state(item, *terms):
            state = str(item.get('state', '')).lower()
            return any(word in state for word in terms)
        active = [item for item in items if in_state(item, 'inprogress', 'transferring')]
        speeds = [item.get('averageSpeed') for item in active]
        totals[direction] = sum(speeds) if all(isinstance(value, (int, float)) for value in speeds) else None
        results[direction] = (sum(in_state(item, 'errored', 'failed', 'rejected', 'timedout') for item in items),
                              [details(direction, str(item.get('filename', '')).replace('\\', '/').rsplit('/', 1)[-1],
                                       pct(item.get('percentComplete'))) for item in active[:5]])
        key = 'down' if direction == 'Download' else 'up'
        values = {key: len(active)}
        queue_key = 'queued' if direction == 'Download' else 'queued_uploads'
        values[queue_key] = sum(in_state(item, 'queued') for item in items)
        return values
    def transfers(direction):
        # slskd returns every transfer in the direction, including completed history, and offers no
        # count-only endpoint, so large queues need a bigger allowance than the default.
        return r.get(f'{root}/transfers/{direction}', limit=LIST_LIMIT, timeout=15)

    r.source(('down', 'queued', 'failed', 'down_rate', 'rates', 'transfers'), lambda: transfers('downloads'),
             lambda users: summarize(users, 'Download'), large=True)
    r.source(('up', 'queued_uploads', 'failed', 'up_rate', 'rates', 'transfers'), lambda: transfers('uploads'),
             lambda users: summarize(users, 'Upload'), large=True)
    if totals:
        r.values.update(torrent_rates(totals.get('Download'), totals.get('Upload'), units))
    if len(results) == 2:
        r.values['failed'] = sum(count for count, _ in results.values())
    if results:
        r.values['transfers'] = [row for _, rows in results.values() for row in rows][:5]


def qbittorrent(config, r):
    base = '/api/v2'
    url = r.client.url
    headers = {'Referer': f'{url.scheme}://{url.netloc}/'}
    r.headers = headers
    if config.get('username') or config.get('password'):
        body = urlencode({'username': config.get('username', ''), 'password': config.get('password', '')})
        result = r.get(base + '/auth/login', method='POST', body=body, raw=True,
                       headers=headers | {'Content-Type': 'application/x-www-form-urlencoded'})
        if result.strip() not in (b'', b'Ok.'):
            raise ValueError('qBittorrent login failed. Check the WebUI username and password.')

    category = config.get('category', '')
    units = config.get('rate_unit')
    rate_fields = ('down_rate', 'up_rate', 'rates')
    def summary(data):
        return torrent_rates(data.get('dl_info_speed'), data.get('up_info_speed'), units) | {
            'received': size(data.get('dl_info_data')), 'sent': size(data.get('up_info_data'))}
    r.source((*rate_fields, 'received', 'sent'), lambda: r.get(base + '/transfer/info'), summary, probe=True)
    def torrents(items):
        def count(*states):
            return sum(item.get('state') in states for item in items)
        active = [item for item in items if item.get('state') in ('downloading', 'forcedDL', 'metaDL', 'forcedMetaDL',
                                                                 'uploading', 'forcedUP')]
        result = {'down': count('downloading', 'forcedDL', 'metaDL', 'forcedMetaDL'),
                  'seeding': count('uploading', 'forcedUP', 'stalledUP'),
                  'stalled': count('stalledDL', 'stalledUP'), 'errors': count('error', 'missingFiles'),
                  'paused': count('pausedDL', 'pausedUP', 'stoppedDL', 'stoppedUP'),
                  'torrents': [details(item.get('name'), pct(item.get('progress'), 100),
                                       duration(eta) if (eta := item.get('eta')) is not None and eta < 8640000 else None)
                               for item in active[:5]]}
        if category and not r.ids.isdisjoint(rate_fields):
            totals = []
            for key in ('dlspeed', 'upspeed'):
                values = [item.get(key) for item in items]
                totals.append(sum(values) if all(isinstance(value, (int, float)) for value in values) else None)
            result.update(torrent_rates(*totals, units))
        return result
    keys = ['down', 'seeding', 'stalled', 'errors', 'paused', 'torrents']
    if category:
        keys.extend(rate_fields)
        for field in rate_fields:
            r.values.pop(field, None)
    live = None

    def disk_space(data):
        nonlocal live
        # A full sync also supplies torrent states. Only retain the small summaries.
        if data.get('full_update') and isinstance(data.get('torrents'), dict) and not r.ids.isdisjoint(keys):
            items = [item for item in data['torrents'].values() if not category or item.get('category') == category]
            if all('state' in item for item in items):
                live = torrents(items)
        return {'space': size(data['server_state'].get('free_space_on_disk'))}

    r.source(('space',), lambda: r.get(query(base + '/sync/maindata', rid=0), limit=LIST_LIMIT),
             disk_space, inventory=True, large=True)
    if live is not None:
        r.values.update(live)
    else:
        r.source(keys, lambda: r.get(query(base + '/torrents/info', category=category), limit=LIST_LIMIT, timeout=15),
                 torrents, large=True)


def deluge(config, r):
    r.headers = {'Content-Type': 'application/json'}

    def rpc(method, params):
        response = r.get('/json', method='POST', body=json.dumps({'id': 1, 'method': method, 'params': params}))
        if response.get('error'):
            raise ValueError('Deluge returned an RPC error.')
        return response['result']

    if not rpc('auth.login', [config.get('password', '')]):
        raise ValueError('Deluge WebUI login failed.')

    def results(data):
        connected = data['connected']
        if not connected:
            return {'connection': 'Disconnected'}
        items = list(data['torrents'].values())
        stats = data.get('stats') or {}
        states = [item.get('state') for item in items]
        return torrent_rates(stats.get('download_rate'), stats.get('upload_rate'), config.get('rate_unit')) | {
                'connection': 'Connected', 'space': size(stats.get('free_space')),
                'peers': stats.get('num_connections'), 'down': states.count('Downloading'), 'seeding': states.count('Seeding'),
                'queued': states.count('Queued'), 'paused': states.count('Paused'), 'errors': states.count('Error'),
                'torrents': [details(item.get('name'), pct(item.get('progress')), duration(item.get('eta')))
                             for item in items if item.get('state') in ('Downloading', 'Seeding')][:5]}
    keys = ['state', 'name', 'progress', 'eta'] if 'torrents' in r.ids else ['state']
    r.source(r.ids, lambda: rpc('web.update_ui', [keys, {}]), results, probe=True)


def sabnzbd(config, r):
    r.headers = {}

    def get(mode, **params):
        data = r.get(query('/api', mode=mode, output='json', apikey=config['key'], **params))
        if data.get('error') or mode not in data:
            raise ValueError('SABnzbd did not return monitoring data. Verify the API key in Config → General.')
        return data[mode]

    def number(value):
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if math.isfinite(parsed) and parsed >= 0 else None

    def count(value):
        parsed = number(value)
        return int(parsed) if parsed is not None else None

    def free(queue, disk):
        amount = number(queue.get(disk))
        return size(amount * 1024**3) if amount is not None else queue.get(disk + '_norm')

    def queue_status(queue):
        speed = number(queue.get('kbpersec'))
        return {'status': 'Paused' if queue.get('paused') is True else queue.get('status'),
                'queued': count(queue.get('noofslots_total', queue.get('noofslots'))),
                'down_rate': rate(speed * 1024) if speed is not None else None,
                'remaining': queue.get('sizeleft'), 'eta': queue.get('timeleft'),
                'warnings': count(queue.get('have_warnings')),
                'temporary_space': free(queue, 'diskspace1'), 'complete_space': free(queue, 'diskspace2'),
                'queue': [details(item.get('filename'), item.get('status'), pct(number(item.get('percentage'))), item.get('timeleft'))
                          for item in queue.get('slots', [])][:5] if 'slots' in queue else None}

    r.source(('status', 'queued', 'down_rate', 'remaining', 'eta', 'warnings', 'temporary_space', 'complete_space', 'queue'),
             lambda: get('queue', limit=5 if 'queue' in r.ids else 1), queue_status, probe=True)
    r.source(('failed',), lambda: get('history', failed_only=1, limit=1),
             lambda data: {'failed': count(data.get('noofslots'))})
    r.source(('postprocessing', 'today', 'history'), lambda: get('history', limit=5 if 'history' in r.ids else 1),
             lambda data: {'postprocessing': count(data.get('ppslots')), 'today': data.get('day_size'),
                           'history': [details(item.get('name'), item.get('status'), item.get('fail_message'))
                                       for item in data.get('slots', [])][:5] if 'slots' in data else None})


def jellyfin(config, r):
    r.headers = {'Authorization': f'MediaBrowser Token="{config["key"]}"'}

    def sessions(data):
        active = [item for item in data if item.get('NowPlayingItem')]
        def row(session):
            item = session['NowPlayingItem']
            state = session.get('PlayState') or {}
            runtime, position = item.get('RunTimeTicks'), state.get('PositionTicks')
            title = details(item.get('SeriesName'), item.get('Name'))
            return details(title, pct(position / runtime, 100) if runtime and position is not None else None,
                           state.get('PlayMethod'), 'Paused' if state.get('IsPaused') else None,
                           session.get('UserName') if config.get('viewer_details') else None,
                           session.get('DeviceName') if config.get('viewer_details') else None)
        paused = sum(bool((item.get('PlayState') or {}).get('IsPaused')) for item in active)
        return {'playing': len(active) - paused, 'paused': paused,
                'transcodes': sum(bool(item.get('TranscodingInfo')) and not (item.get('PlayState') or {}).get('IsPaused') for item in active),
                'now': [row(item) for item in active[:5]]}
    r.source(('playing', 'paused', 'transcodes', 'now'), lambda: r.get('/Sessions'), sessions, probe=True)
    r.source(('libraries',), lambda: r.get('/Items/Counts'),
             lambda data: {'libraries': [details(label, data[key]) for key, label in
                                         [('MovieCount', 'Movies'), ('SeriesCount', 'Series'), ('EpisodeCount', 'Episodes'),
                                          ('SongCount', 'Songs'), ('AlbumCount', 'Albums')] if key in data]})
    r.source(('recent',), lambda: r.get(query('/Items', Recursive='true', IncludeItemTypes='Movie,Episode',
                                              SortBy='DateCreated', SortOrder='Descending', Limit=5)),
             lambda data: {'recent': [details(item.get('SeriesName'), item.get('Name')) for item in data['Items']]})


def plex(config, r):
    r.headers = {'X-Plex-Token': config['key'], 'Accept': 'application/xml'}

    def get(path):
        return ElementTree.fromstring(r.get(path, raw=True))

    def sessions(root):
        items = [(item, item.find('Player'), item.find('Session'), item.find('TranscodeSession')) for item in root]
        active = [(item, player, session, transcode) for item, player, session, transcode in items
                  if player is not None and player.get('state') == 'playing']
        def row(item, player, session, transcode):
            decision = 'Direct Play'
            if transcode is not None:
                decisions = [transcode.get('videoDecision'), transcode.get('audioDecision')]
                if 'transcode' in decisions:
                    decision = 'Transcode'
                elif 'copy' in decisions:
                    decision = 'Direct Stream'
            # Coerce each attribute on its own so one odd session value cannot blank
            # every Plex metric on the card.
            progress = None
            try:
                position, length = float(item.get('viewOffset') or 0), float(item.get('duration') or 0)
                progress = pct(position / length, 100) if length > 0 else None
            except (TypeError, ValueError):
                pass
            user = item.find('User')
            return details(item.get('grandparentTitle'), item.get('title'), progress,
                           decision, player.get('state') if player is not None else None,
                           user.get('title') if config.get('viewer_details') and user is not None else None,
                           player.get('title') if config.get('viewer_details') and player is not None else None)
        return {'playing': len(active), 'paused': sum(player is not None and player.get('state') == 'paused' for _, player, _, _ in items),
                'transcodes': sum(transcode is not None and 'transcode' in (transcode.get('videoDecision'), transcode.get('audioDecision'))
                                  for _, _, _, transcode in active),
                'local': sum(session is not None and session.get('location') == 'lan' for _, _, session, _ in active),
                'remote': sum(session is not None and session.get('location') == 'wan' for _, _, session, _ in active),
                'now': [row(*item) for item in active[:5]]}
    r.source(('playing', 'paused', 'transcodes', 'now', 'local', 'remote'), lambda: get('/status/sessions'), sessions, probe=True)

    def libraries():
        roots = get('/library/sections').findall('Directory')
        output = []
        for section in roots[:12]:
            try:
                listing = get(f"/library/sections/{segment(section.get('key'))}/all?X-Plex-Container-Start=0&X-Plex-Container-Size=0")
                count = listing.get('totalSize')
            except (ValueError, OSError, ElementTree.ParseError, http.client.HTTPException):
                count = None
            output.append(details(section.get('title'), count if count is not None else 'Unavailable'))
        return output
    r.source(('libraries',), libraries, lambda rows: {'libraries': rows}, inventory=True)
    r.source(('recent',), lambda: get('/library/recentlyAdded?X-Plex-Container-Start=0&X-Plex-Container-Size=5'),
             lambda root: {'recent': [details(item.get('grandparentTitle'), item.get('title')) for item in list(root)[:5]]})


def seerr(config, r):
    r.headers = {'X-Api-Key': config['key']}
    root = '/api/v1'

    # Each status is a separate take=1 count query, so one failing filter or an
    # older Seerr build without it cannot blank the whole card.
    def status_count(ident, filter_name):
        r.source((ident,), lambda: r.get(query(root + '/request', filter=filter_name, take=1)),
                 lambda data: {ident: data['pageInfo']['results']})
    status_count('pending', 'pending')
    status_count('approved', 'approved')
    status_count('available', 'available')
    status_count('failed', 'failed')
    status_count('total', 'all')
    r.source(('issues',), lambda: r.get(query(root + '/issue', filter='open', take=1)),
             lambda data: {'issues': data['pageInfo']['results']})

    def recent(data):
        rows = []
        for item in data['results'][:5]:
            kind = {'movie': 'Movie', 'tv': 'Series'}.get(item.get('type'), item.get('type'))
            rows.append(details(kind, (item.get('requestedBy') or {}).get('displayName')))
        return {'recent': rows}
    r.source(('recent',), lambda: r.get(query(root + '/request', take=5, sort='added', sortDirection='desc')), recent)


def audiobookshelf(config, r):
    r.headers = {'Authorization': f"Bearer {config['key']}"}
    libraries = []

    def summarize_libraries(items):
        nonlocal libraries
        libraries = items
        r.options = {'libraries': [{'id': item['id'], 'name': item.get('name', item['id'])} for item in libraries]}
        return {'libraries': [item.get('name') for item in libraries]}
    r.source(('libraries',), lambda: r.get('/api/libraries')['libraries'], summarize_libraries, probe=True)
    chosen = config.get('library_id')
    library = next((item for item in libraries if item['id'] == chosen), None) if chosen else next(iter(libraries), None)
    if library:
        path = '/api/libraries/' + segment(library['id'])
        r.source(('items', 'duration', 'storage', 'authors'), lambda: r.get(path + '/stats'), lambda data: {
            'items': data.get('totalItems'), 'duration': duration(data.get('totalDuration')),
            'storage': size(data.get('totalSize')), 'authors': data.get('totalAuthors')})
        r.source(('recent',), lambda: r.get(query(path + '/items', sort='addedAt', desc=1, limit=5)),
                 lambda data: {'recent': [item.get('media', {}).get('metadata', {}).get('title', 'Untitled') for item in data['results']]})

        def in_progress(data):
            shelves, user = data
            shelf = next((item for item in shelves if item.get('id') == 'continue-listening'), {})
            progress_by_item = {(entry.get('libraryItemId'), entry.get('episodeId')): entry
                                for entry in user.get('mediaProgress', [])}
            def row(item):
                media = item.get('media') or {}
                episode = item.get('recentEpisode') or {}
                progress = progress_by_item.get((item.get('id'), episode.get('id')), {})
                return details((media.get('metadata') or {}).get('title'), episode.get('title'), pct(progress.get('progress'), 100))
            return {'progress': [row(item) for item in shelf.get('entities', [])[:5]]}
        def listening_shelf():
            shelves = r.get(query(path + '/personalized', limit=5))
            try:
                user = r.get('/api/me')
            except (ValueError, OSError, http.client.HTTPException):
                user = {}
            return shelves, user
        r.source(('progress',), listening_shelf, in_progress)
    r.source(('today', 'all_time'), lambda: r.get('/api/me/listening-stats'),
             lambda data: {'today': duration(data.get('today')), 'all_time': duration(data.get('totalTime'))})


def immich(config, r):
    def stats(data):
        rows = [details(item.get('userName') or item.get('userId'), size(item.get('usage')),
                        ('quota ' + size(quota)) if (quota := item.get('quotaSizeInBytes')) else None)
                for item in data.get('usageByUser', [])[:12]]
        return {'photos': data.get('photos'), 'videos': data.get('videos'), 'storage': size(data.get('usage')),
                'users': rows if 'usageByUser' in data else None}
    r.source(('photos', 'videos', 'storage', 'users'), lambda: r.get('/api/server/statistics'), stats, probe=True)
    r.source(('free',), lambda: r.get('/api/server/storage'),
             lambda data: {'free': size(data.get('diskAvailableRaw'))})

    def jobs(data):
        queues = data if isinstance(data, list) else [{'name': name, **value} for name, value in data.items()]
        rows, failed = [], []
        for queue in queues:
            counts = queue.get('statistics') or queue.get('jobCounts') or queue.get('counts') or {}
            status = queue.get('queueStatus') or {}
            if isinstance(counts.get('failed'), int):
                failed.append(counts['failed'])
            rows.append(details(queue.get('name') or queue.get('id'),
                                f"{counts['active']} active" if 'active' in counts else None,
                                f"{counts['waiting']} queued" if 'waiting' in counts else None,
                                f"{counts['failed']} failed" if 'failed' in counts else None,
                                'Paused' if status.get('isPaused') or queue.get('isPaused') else None))
        return {'failed': sum(failed) if len(failed) == len(queues) else None, 'jobs': rows[:16]}
    def load_queues():
        try:
            return r.get('/api/queues')
        except ValueError:
            return r.get('/api/jobs')
    r.source(('failed', 'jobs'), load_queues, jobs)


def unifi(config, r):
    root = '/proxy/network/integration/v1'
    site_id = config.get('site_id')
    if not site_id:
        sites = r.get(root + '/sites')['data']
        if len(sites) != 1:
            raise ValueError('Choose a UniFi site ID when the console reports multiple sites.')
        site_id = sites[0]['id']
    site = f'{root}/sites/{segment(site_id)}'
    device_id = config.get('device_id')

    def devices():
        output = []
        while True:
            page = r.get(query(site + '/devices', offset=len(output), limit=100))
            batch = page['data']
            output.extend(batch)
            if len(output) >= page.get('totalCount', len(output)) or not batch:
                return output
            if len(output) >= 3000:
                raise ValueError('Device inventory exceeds the supported size.')

    stats_fields = ('sample', 'uptime', 'cpu', 'memory')
    needs_gateway = not r.ids.isdisjoint(stats_fields)
    if (needs_gateway and not device_id) or not r.ids.isdisjoint(('offline', 'updates')):
        def summarize_devices(items):
            nonlocal device_id
            if not device_id:
                matches = [item for item in items if 'gateway' in [str(feature).lower() for feature in item.get('features', [])]
                           or str(item.get('model', '')).upper().startswith(('UDM', 'UCG', 'UXG'))]
                if len(matches) == 1:
                    device_id = matches[0]['id']
            return {'offline': sum(item.get('state') in ('OFFLINE', 'CONNECTION_INTERRUPTED', 'ISOLATED') for item in items),
                    'updates': sum(item.get('firmwareUpdatable') is True for item in items)}
        r.source(('offline', 'updates'), devices, summarize_devices, probe=True)

    if device_id:
        def stats(data):
            heartbeat = data.get('lastHeartbeatAt')
            age = None
            if isinstance(heartbeat, str) and heartbeat:
                try:
                    stamp = datetime.fromisoformat(heartbeat.replace('Z', '+00:00'))
                    age = max(0, int((datetime.now(timezone.utc) - stamp).total_seconds()))
                except (ValueError, TypeError, AttributeError):
                    pass
            return {'sample': f'{age}s old' if age is not None else None, 'uptime': duration(data.get('uptimeSec')),
                    'cpu': pct(data.get('cpuUtilizationPct')), 'memory': pct(data.get('memoryUtilizationPct'))}
        r.source(stats_fields, lambda: r.get(f'{site}/devices/{segment(device_id)}/statistics/latest'), stats)
    r.source(('clients',), lambda: r.get(query(site + '/clients', limit=1)),
             lambda data: {'clients': data['totalCount']})
    if not r.successes:
        r.source((), lambda: r.get(site + '/devices?limit=1'), lambda _: {}, probe=True)

    def health():
        slug = segment(config.get('legacy_site') or 'default')
        legacy = '/proxy/network/api/s/' + slug + '/stat/health'
        if config.get('local_username'):
            # A local, view-only controller account can read classic Network health.
            client = Client(config)
            try:
                cookie, expires = r.runtime.get('unifi_session', ('', 0))
                if cookie and expires > monotonic():
                    client.cookie = cookie
                    try:
                        return client.request(legacy)
                    except ServiceError as error:
                        if error.status not in (401, 403):
                            raise
                        r.runtime.pop('unifi_session', None)
                        client.cookie = ''
                client.request('/api/auth/login', method='POST', raw=True, headers={'Content-Type': 'application/json'},
                               body=json.dumps({'username': config['local_username'], 'password': config.get('local_password', '')}))
                result = client.request(legacy)
                r.runtime['unifi_session'] = (client.cookie, monotonic() + 900)
                return result
            finally:
                client.close()
        return r.get(legacy)

    def wan_health(data):
        wan = next((item for item in data['data'] if item.get('subsystem') == 'wan'), {})
        latency = wan.get('latency')
        if isinstance(latency, (int, float)):
            text = f'{latency:g} ms'
        else:
            # Newer Network releases moved link quality into per-uplink uptime statistics.
            measured = [(name, entry['latency_average']) for name, entry in (wan.get('uptime_stats') or {}).items()
                        if isinstance(entry, dict) and isinstance(entry.get('latency_average'), (int, float))]
            text = f'{measured[0][1]:g} ms' if len(measured) == 1 else details(*(f'{name} {value:g} ms' for name, value in measured)) or None
        return {'down_rate': rate(wan.get('rx_bytes-r')), 'up_rate': rate(wan.get('tx_bytes-r')),
                'latency': text, 'failover': wan.get('failover_state') or wan.get('failover_status')}
    r.source(('down_rate', 'up_rate', 'latency', 'failover'), health, wan_health)

    def wan_activity():
        # Packet loss only exists in the console's aggregated dashboard data on current releases.
        slug = segment(config.get('legacy_site') or 'default')
        try:
            return r.get(f'/proxy/network/v2/api/site/{slug}/aggregated-dashboard?historySeconds=3600&widgets=wan_activity')
        except ServiceError as error:
            if error.status == 404:
                raise ValueError('This console does not serve WAN packet loss through its dashboard endpoint.') from None
            raise

    def activity_summary(data):
        groups = (data.get('wan_activity') or {}).get('activity_by_network_group') or {}
        rows = []
        for group in groups.values():
            history = [entry['avg_packet_loss_pct'] for entry in group.get('history', [])
                       if isinstance(entry, dict) and isinstance(entry.get('avg_packet_loss_pct'), (int, float))]
            if history:
                rows.append(pct(history[-1]))
        return {'loss': details(*rows) or None}
    r.source(('loss',), wan_activity, activity_summary)


def _sensor_number(value, minimum, maximum):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) \
        and minimum <= value <= maximum else None


def _sensor_age(timestamp):
    """Age of a Protect event timestamp as 'Xm ago', or None when it cannot be parsed."""
    if not isinstance(timestamp, str) or not timestamp:
        return None
    try:
        stamp = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    except ValueError:
        return None
    age = max(0, int((datetime.now(timezone.utc) - stamp).total_seconds()))
    if age < 60:
        return f'{age}s ago'
    if age < 3600:
        return f'{age // 60}m ago'
    return f'{duration(age)} ago'


def _is_environmental(item):
    # USL-Environmental sensors report temperature, humidity and ambient light.
    # Other Protect sensor types (door, motion, ...) do not, so capability
    # flags — or, on older responses, the stats block — identify them.
    flags = item.get('featureFlags') or {}
    if flags:
        return all(key in flags for key in ('temperature', 'humidity', 'light'))
    stats = item.get('stats') or {}
    return all(key in stats for key in ('temperature', 'humidity', 'light'))


def _sensor_battery(item):
    # Prefer the current wirelessConnectionState; batteryStatus is deprecated.
    for source in (item.get('wirelessConnectionState') or {}, item):
        battery = source.get('batteryStatus') or {}
        if isinstance(battery, dict):
            percentage = _sensor_number(battery.get('percentage'), 0, 100)
            if percentage is not None or battery.get('isLow') is True:
                return percentage, battery.get('isLow') is True
    return None, False


def unifi_protect_sensors(config, r):
    # Readings default to shown (as in 2.6.8); a saved False hides that reading.
    def shown(field):
        return config.get(field, True) is not False

    def summarize(items):
        if not isinstance(items, list):
            raise ValueError('UniFi Protect did not return a sensor list. Check the console base URL and API key.')
        candidates = [(item, str(item.get('name') or item.get('type') or item.get('mac') or item.get('id') or 'Sensor'))
                      for item in items if isinstance(item, dict) and _is_environmental(item)]
        if not candidates:
            raise ValueError(f'No USL environmental sensors found. Protect reported {len(items)} sensor(s); '
                             'adopt a USL-Environmental through a SuperLink gateway in UniFi Protect.')
        wanted = {part.strip().lower() for part in str(config.get('sensor_names') or '').split(',') if part.strip()}
        if wanted:
            candidates = [(item, name) for item, name in candidates if name.lower() in wanted]
            if not candidates:
                raise ValueError(f"No sensors matched '{config.get('sensor_names')}'. "
                                 'Check the sensor names in UniFi Protect, or leave the filter blank to show all.')
        rows, leaks, low = [], [], []
        for item, name in sorted(candidates, key=lambda pair: pair[1].lower()):
            stats = item.get('stats') or {}
            parts = [name]
            temperature = _sensor_number((stats.get('temperature') or {}).get('value'), -50, 130)
            if temperature is not None and shown('show_temperature'):
                # Protect reports Celsius; display as configured (°F by default).
                parts.append(f'{temperature * 9 / 5 + 32:.1f}°F' if config.get('temp_unit') != '°C'
                             else f'{temperature:.1f}°C')
            if shown('show_humidity'):
                humidity = _sensor_number((stats.get('humidity') or {}).get('value'), 0, 100)
                if humidity is not None:
                    parts.append(f'{humidity:g}% RH')
            if shown('show_light'):
                light = _sensor_number((stats.get('light') or {}).get('value'), 0, 1_000_000)
                if light is not None:
                    parts.append(f'{light:g} lux')
            percentage, is_low = _sensor_battery(item)
            if is_low:
                low.append(name)
            if shown('show_battery'):
                if percentage is not None:
                    parts.append(f'{percentage:g}% battery' + (' (low)' if is_low else ''))
                elif is_low:
                    parts.append('Battery low')
            state = item.get('state')
            if shown('show_state') and state and state != 'CONNECTED':
                parts.append(str(state).replace('_', ' ').title())
            for field, label in (('leakDetectedAt', 'Internal leak'), ('externalLeakDetectedAt', 'External leak')):
                if item.get(field):
                    age = _sensor_age(item[field])
                    text = f'{label} reported' + (f' {age}' if age else '')
                    leaks.append(details(name, text))
                    parts.append(text)
            rows.append(details(*parts))
        return {'count': len(candidates), 'sensors': rows, 'leaks': leaks, 'battery': low}

    r.source(('count', 'sensors', 'leaks', 'battery'),
             lambda: r.get('/proxy/protect/integration/v1/sensors'), summarize, probe=True)


class EmporiaReader(Reader):
    """Reads the Emporia cloud with account sign-in tokens instead of a service URL."""

    def __init__(self, config):
        super().__init__(dict(config, url='https://' + emporia.API_HOST, allow_self_signed=False))
        self.credentials = (config.get('email', ''), config.get('password', ''))

    def get(self, path, params=None, *, legacy=False):
        return emporia.request(path, params, email=self.credentials[0], password=self.credentials[1], legacy=legacy,
                               client=self.client)


def emporia_device(r, device_type, serial, label):
    devices = r.get('/v1/customers/devices').get('devices', [])
    matches = [item for item in devices if item.get('device_type') == device_type]
    if serial:
        chosen = next((item for item in matches if item.get('device_id') == serial), None)
        if chosen is None:
            raise ValueError(f'No Emporia {label} with serial {serial} on this account.')
        return chosen
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f'{len(matches)} Emporia {label}s found. Enter a device serial to choose one.')


def emporia_usage(r, gid):
    # Usage endpoints report kilowatt-hours accumulated over the requested scale; on the
    # one-second scale, watts equal usage * 3,600,000. The legacy endpoint names its
    # channels directly and goes first; the modern V1 endpoint carries only channel ids,
    # so a fallback joins display names from the channels endpoint.
    instant = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    try:
        return r.get('/AppAPI', {'apiMethod': 'getDeviceListUsages', 'deviceGids': str(gid), 'instant': instant,
                                 'scale': '1S', 'energyUnit': 'KilowattHours'}, legacy=True)
    except (OSError, ValueError, http.client.HTTPException):
        data = r.get('/v1/customers/devices/usages', {'device_gids': str(gid), 'instant': instant,
                                                      'scale': 'SECOND', 'energy_unit': 'KILOWATT_HOURS'})
    try:
        channels = r.get('/v1/customers/devices/channels')
    except (OSError, ValueError, http.client.HTTPException):
        return data
    names = {}
    for item in channels if isinstance(channels, list) else []:
        if str(item.get('device_gid')) != str(gid):
            continue
        for channel in item.get('channels', []):
            names[str(channel.get('channel_id'))] = str(channel.get('display_name') or '')
    for group in data.get('device_usages', []):
        if str(group.get('device_gid')) != str(gid):
            continue
        for entry in group.get('channel_usages', []):
            name = names.get(str(entry.get('channel_id')))
            if name and not (entry.get('name') or entry.get('display_name')):
                entry['name'] = name
    return data


def emporia_channels(data, gid):
    # Accepts both the V1 (device_usages/channel_usages) and legacy (deviceListUsages) shapes.
    usages = data.get('device_usages')
    if usages is None:
        usages = data.get('deviceListUsages', {}).get('devices', [])
    for item in usages:
        if str(item.get('device_gid', item.get('deviceGid'))) == str(gid):
            return item.get('channel_usages') or item.get('channelUsages') or []
    return []


def emporia_channel_name(entry):
    return str(entry.get('name') or entry.get('display_name') or '')


def emporia_is_mains(entry):
    # Matches the combined Mains channel and its split-phase legs (Mains_A/B/C), which
    # would otherwise duplicate whole-home power inside the circuit list.
    channel_id = str(entry.get('channel_id') or entry.get('channelId') or '')
    return channel_id.lower().startswith('mains') or emporia_channel_name(entry).lower() in ('main', 'mains')


def emporia_power(entry):
    # Kilowatt-hours accumulated over the one-second scale, converted to watts.
    usage = entry.get('usage')
    return usage * 3_600_000 if isinstance(usage, (int, float)) else None


def mains_power(channels):
    legs = {}
    named_total = None
    for entry in channels:
        channel = str(entry.get('channel_id') or entry.get('channelId') or '').lower()
        power = emporia_power(entry)
        if power is None or not math.isfinite(power):
            continue
        if channel in ('mains_a', 'mains_b', 'mains_c'):
            legs[channel] = power
        elif channel == 'mains':
            return power
        elif not channel.startswith('mains') and emporia_is_mains(entry):
            named_total = power
    if named_total is not None:
        return named_total
    if 'mains_a' in legs and 'mains_b' in legs:
        return sum(legs.values())
    return None


def emporia_vue(config, r):
    device = emporia_device(r, 'MONITOR', config.get('device_id'), 'Vue monitor')
    gid, serial = device['device_gid'], device['device_id']
    # Record the serial alongside the samples so the history viewer can tell two
    # Vue monitors apart and filter the chart to a single device.
    r.raw['device'] = serial

    def connection(data):
        monitor = next((item for item in data.get('monitors', []) if item.get('device_id') == serial), None)
        if monitor is None:
            return {'connection': 'Not reported'}
        return {'connection': 'Online' if monitor.get('connected') is True else 'Offline'}
    r.source(('connection',), lambda: r.get('/v1/customers/devices/status'), connection)

    def usage_summary(data):
        channels = emporia_channels(data, gid)
        rows = []
        for index, entry in enumerate(channels):
            if emporia_is_mains(entry):
                continue
            raw_power = emporia_power(entry)
            power = watts(raw_power)
            if not power:
                continue
            name = emporia_channel_name(entry) or f"Circuit {entry.get('channel_num', entry.get('channelNum'))}"
            rows.append((raw_power, details(name, power)))
            channel = next((entry[field] for field in ('channel_id', 'channelId', 'channel_num', 'channelNum')
                            if entry.get(field) not in (None, '')), None)
            if channel is not None:
                key = 'branch:' + str(channel)
                r.raw.setdefault('labels', {})[key] = name
            else:
                key = 'circuit:' + name
                if key in r.raw:
                    key += f' ({index + 1})'
            r.raw[key] = round(raw_power, 1)
        total = mains_power(channels)
        if total is not None:
            r.raw['power'] = round(total, 1)
        return {'power': watts(total), 'circuits': [label for _, label in sorted(rows, reverse=True)]}
    r.source(('power', 'circuits'), lambda: emporia_usage(r, gid), usage_summary)


def emporia_evse(config, r):
    device = emporia_device(r, 'EV_CHARGER', config.get('device_id'), 'EV charger')
    gid, serial = device['device_gid'], device['device_id']
    # Record the serial alongside the samples so the history viewer can tell two
    # chargers apart and filter the chart to a single device.
    r.raw['device'] = serial

    def status(data):
        charger = next((item for item in data.get('evses', []) if item.get('device_id') == serial), None)
        if charger is None:
            return {'status': 'Not reported'}
        if charger.get('connected') is not True:
            return {'status': 'Offline'}
        limit, maximum = charger.get('charging_rate'), charger.get('max_charging_rate')
        valid_limit = isinstance(limit, (int, float)) and not isinstance(limit, bool) and math.isfinite(limit)
        if valid_limit:
            r.raw['rate'] = float(limit)
        amps = f'{limit:g} A' if valid_limit else None
        ceiling = f' of {maximum:g} A max' if isinstance(maximum, (int, float)) and amps else ''
        return {'status': str(charger.get('charger_status') or '').replace('_', ' ').title() or None,
                'rate': details(amps + ceiling) if amps else None}
    r.source(('status', 'rate'), lambda: r.get('/v1/customers/devices/status'), status)

    def session(data):
        if data.get('session_active') is not True:
            return {'session': 'No active session'}
        delivered, minutes = data.get('energy_delivered'), data.get('active_charging_minutes')
        cost = data.get('cost')
        parts = [f'{delivered:,.1f} kWh' if isinstance(delivered, (int, float)) else None,
                 duration(minutes * 60) if isinstance(minutes, (int, float)) else None,
                 f'${cost:,.2f}' if isinstance(cost, (int, float)) else None]
        return {'session': details(*parts) or 'Session active'}
    r.source(('session',), lambda: r.get('/v1/customers/evse/control', {'device_id': serial}), session)

    def power_summary(data):
        channels = emporia_channels(data, gid)
        total = mains_power(channels)
        if total is not None:
            r.raw['power'] = round(total, 1)
        return {'power': watts(total)}
    r.source(('power',), lambda: emporia_usage(r, gid), power_summary)


def ups(config):
    data = apcups(config['url'])
    on_battery = 'ONBATT' in data['STATUS']
    elapsed = data.get('TONBATT')
    return {
        'power': data['STATUS'], 'battery': data.get('BCHARGE'), 'runtime': data.get('TIMELEFT'), 'load': data.get('LOADPCT'),
        'voltage': data.get('LINEV'), 'on_battery': elapsed if on_battery else '0s',
        'last_transfer': data.get('LASTXFER'), 'transfers': data.get('NUMXFERS'),
        'self_test': details(data.get('SELFTEST'), data.get('LASTSTEST')) or None,
    }


def unraid_samples():
    """Read the host collector files once; return (system fields, system age, GPU fields, GPU age)."""
    directory = Path(os.getenv('LABLOOM_HOST_STATS', '/host-stats'))

    def fresh_sample(name):
        try:
            with (directory / name).open() as stream:
                age = max(0, int(time() - os.fstat(stream.fileno()).st_mtime))
                if age > 10:
                    return [], None
                parts, total = [], 0
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 1_048_576:
                        return [], None
                    parts.append(chunk)
                age = max(0, int(time() - os.fstat(stream.fileno()).st_mtime))
                if age > 10:
                    return [], None
                return ''.join(parts).split(), age
        except (OSError, UnicodeDecodeError):
            pass
        return [], None

    system, system_age = fresh_sample('system')
    gpu, gpu_age = fresh_sample('gpu')
    return system, system_age, gpu, gpu_age


def unraid_numeric():
    """Return numeric originals for the dashboard banner graphs, mirroring every plottable
    Unraid Host card metric: CPU percent, RAM used and available in GiB, and each Intel
    iGPU engine's percent (video, render, copy, enhance) when the collector reports it.
    The host's total memory rides along under 'ram_total' (GiB) so the banner can scale
    the GiB graphs in absolute units."""
    system, _, gpu, _ = unraid_samples()
    values = {}
    try:
        total_ticks, idle_ticks, total_memory, available_memory = map(int, system)
        if total_ticks > 0 and 0 <= idle_ticks <= total_ticks:
            values['cpu'] = round((1 - idle_ticks / total_ticks) * 100, 1)
        if total_memory > 0 and 0 <= available_memory <= total_memory:
            values['ram'] = round((total_memory - available_memory) / 1_048_576, 2)
            values['ram_available'] = round(available_memory / 1_048_576, 2)
            values['ram_total'] = round(total_memory / 1_048_576, 2)
    except ValueError:
        pass
    for field in gpu:
        engine, _, raw_value = field.partition('=')
        if engine in ('video', 'render', 'copy', 'enhance'):
            try:
                number = float(raw_value)
                if 0 <= number <= 100:
                    values[engine] = round(number, 1)
            except ValueError:
                continue
    return values


def unraid_host():
    values = {}

    system, system_age, gpu, gpu_age = unraid_samples()
    try:
        total_ticks, idle_ticks, total_memory, available_memory = map(int, system)
        if total_ticks > 0 and 0 <= idle_ticks <= total_ticks:
            values['cpu'] = pct(1 - idle_ticks / total_ticks, 100)
        if total_memory > 0 and 0 <= available_memory <= total_memory:
            used = total_memory - available_memory
            values.update(ram=details(size(used * 1024), pct(used / total_memory, 100)),
                          ram_available=size(available_memory * 1024), ram_total=size(total_memory * 1024))
        values['system_age'] = f'{system_age}s old'
    except ValueError:
        pass

    gpu_values = {}
    for field in gpu:
        engine, _, raw_value = field.partition('=')
        if engine in ('video', 'render', 'copy', 'enhance'):
            try:
                number = float(raw_value)
                if 0 <= number <= 100:
                    gpu_values[engine] = pct(number)
            except ValueError:
                continue
    if gpu_values:
        values.update(gpu_values, gpu_age=f'{gpu_age}s old')
    if not values:
        raise ValueError('Waiting for fresh Unraid host stats. Start the host collector and verify the /host-stats mount.')
    return values


class EcoVacsReader:
    """Reads the EcoVacs cloud through the persistent session in ecovacs.py.

    Unlike the HTTP readers there is no per-poll connection to open or close:
    status refreshes reuse the account's single MQTT session.
    """

    def __init__(self, config):
        self.config = config
        self.ids = set(selected(config))
        self.values = {}
        self.raw = {}
        self.options = {}
        self.notes = {}

    def collect(self):
        email, password, device_id, country = ecovacs.for_record(self.config)
        state = ecovacs.status(email, password, device_id, country)
        info = ecovacs.device_info(email, password, device_id, country)
        rooms = ecovacs.cached_rooms(email, password, device_id, country)
        if isinstance(state.get('battery'), (int, float)):
            self.raw['battery'] = state['battery']

        def text(value):
            return value.replace('_', ' ').title() if isinstance(value, str) and value else None

        def numeric(value):
            return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        def clean_summary(key):
            entry = state.get(key)
            if not isinstance(entry, dict):
                return None
            return details(
                sqft(entry.get('area')),
                duration(numeric(entry.get('time'))),
                entry.get('type') if isinstance(entry.get('type'), str) else None) or None

        def total_summary():
            entry = state.get('totals')
            if not isinstance(entry, dict):
                return None
            return details(
                f"{entry['cleanings']} cleanings" if entry.get('cleanings') is not None else None,
                sqft(entry.get('area')),
                duration(numeric(entry.get('time')))) or None

        lifespan = [(name, percent) for name, percent in (state.get('lifespan') or {}).items()
                    if isinstance(name, str) and isinstance(percent, (int, float))]
        self.values = {
            'state': text(state.get('state')),
            'battery': f"{state['battery']}%" if numeric(state.get('battery')) is not None else None,
            'station': text(state.get('station')),
            'suction': text(state.get('suction')),
            'work_mode': text(state.get('work_mode')),
            'water': str(numeric(state.get('water'))) if numeric(state.get('water')) is not None else None,
            'last_clean': clean_summary('last_clean'),
            'totals': total_summary(),
            'lifespan': [f'{name.replace("_", " ").title()} {percent}%' for name, percent in
                         sorted(lifespan, key=lambda item: item[1])[:6]] or None,
            'error': state.get('error') if isinstance(state.get('error'), str) and state.get('error') else 'None',
            'rooms': [f"{room['name']} ({room['id']})" for room in rooms
                      if isinstance(room, dict) and 'name' in room and 'id' in room] or None,
        }
        self.options = {'rooms': rooms, 'device_name': info.get('name', ''),
                        'device_class': info.get('class', ''),
                        'current_suction': state.get('suction') if isinstance(state.get('suction'), str) else '',
                        'current_work_mode': state.get('work_mode') if isinstance(state.get('work_mode'), str) else ''}


READERS = {'radarr': arr, 'sonarr': arr, 'lidarr': arr, 'slskd': slskd, 'qbittorrent': qbittorrent, 'deluge': deluge, 'sabnzbd': sabnzbd,
           'jellyfin': jellyfin, 'plex': plex, 'seerr': seerr, 'audiobookshelf': audiobookshelf, 'immich': immich, 'unifi': unifi,
           'unifi_protect_sensors': unifi_protect_sensors,
           'emporia_vue': emporia_vue, 'emporia_evse': emporia_evse}


def collect_metrics(config, raw=None, runtime=None):
    """Return (values by label, options, reasons for unavailable fields).

    Pass a dict as `raw` to also receive numeric originals per metric id for history logging."""
    kind = config['kind']
    ids = selected(config)
    options = {}
    reasons = {}
    if kind == 'apcups':
        values = ups(config)
    elif kind == 'unraid':
        values = unraid_host()
    elif kind in ECOVACS:
        reader = EcoVacsReader(config)
        reader.collect()
        values = reader.values
        if raw is not None:
            raw.update(reader.raw)
        options = reader.options
        reasons = reader.notes
    else:
        reader = EmporiaReader(config) if kind in EMPORIA else Reader(config)
        if runtime is not None:
            reader.runtime = runtime
        if raw is not None and kind in EMPORIA:
            reader.ids.add('power')
        try:
            READERS[kind](config, reader)
        except (ValueError, OSError, http.client.HTTPException):
            if not reader.successes:
                raise
        finally:
            reader.client.close()
        if not reader.successes and reader.failures:
            raise reader.failures[0]
        values = reader.values
        if raw is not None:
            raw.update(reader.raw)
        options = getattr(reader, 'options', {})
        reasons = reader.notes
    result = {field['label']: values.get(field['id']) for field in METRICS[kind] if field['id'] in ids}
    notes = {field['label']: reasons.get(field['id'], 'The service did not supply this value.')
             for field in METRICS[kind] if field['id'] in ids and result[field['label']] is None}
    return result, options, notes
