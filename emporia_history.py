"""Historical energy usage for the Emporia history viewer.

The live cards read instantaneous usage; this module queries the documented
V1 usage endpoints that accept a time window and a resolution (MINUTES ...
YEARS), which is what powers the Emporia app's day/week/month/year views.
The same Cognito account sign-in used by the cards authenticates these calls.
"""
from time import time

import emporia

RESOLUTIONS = ('MINUTES', 'FIFTEEN_MINUTES', 'HOURS', 'DAYS', 'WEEKS', 'MONTHS', 'YEARS')
KINDS = {'emporia_vue': 'MONITOR', 'emporia_evse': 'EV_CHARGER'}
MONITOR_ENDPOINT = '/v1/devices/energy-monitors/circuits/usages/energy'
CHARGER_ENDPOINT = '/v1/devices/evses/usages/energy'

CHANNEL_CACHE = {}  # email -> (expires_at, [circuit ids]); circuit lists change rarely
CHANNEL_TTL = 3600


class EmporiaHistoryError(ValueError):
    """A displayable history-fetch failure, like EmporiaError for the cards."""


def device_list(email, password, device_type):
    """Return [{device_id, name}] for the requested Emporia hardware type on the account."""
    data = emporia.request('/v1/customers/devices', email=email, password=password)
    devices = data.get('devices', []) if isinstance(data, dict) else []
    found = []
    for item in devices:
        if item.get('device_type') != device_type:
            continue
        serial = str(item.get('device_id') or item.get('device_gid') or '')
        name = str(item.get('display_name') or item.get('device_name') or item.get('name') or serial)
        found.append({'device_id': serial, 'name': name or serial})
    return found


def queryable_circuits(email, password):
    """Top-level circuit IDs a Vue monitor accepts in usage queries.

    The cloud rejects the combined Mains channel, so the queryable set is the
    mains legs plus branch circuits: top-level channels other than Mains and
    Balance. Results are cached per account because the panel layout is stable.
    """
    with emporia.LOCK:
        cached = CHANNEL_CACHE.get(email)
        if cached and cached[0] > time():
            return cached[1]
    channels = emporia.request('/v1/customers/devices/channels', email=email, password=password)
    ids = []
    for item in channels if isinstance(channels, list) else []:
        for channel in item.get('channels', []):
            channel_id = str(channel.get('channel_id') or '')
            if not channel_id or channel.get('parent_channel_id'):
                continue
            if channel_id.lower() in ('mains', 'balance'):
                continue
            ids.append(channel_id)
    with emporia.LOCK:
        CHANNEL_CACHE[email] = (time() + CHANNEL_TTL, ids)
    return ids


def _points(entry):
    points = []
    for point in entry.get('usages', []):
        interval = point.get('interval') or {}
        usage = point.get('energy_kwhs')
        points.append({'start': str(interval.get('start') or ''), 'end': str(interval.get('end') or ''),
                       'kwh': usage if isinstance(usage, (int, float)) else None,
                       'partial': point.get('partial') is True})
    return points


def _usage(email, password, device_type, device_id, resolution, start, end):
    """Fetch one window of energy history and normalize it to circuit series."""
    params = {'device_ids': device_id, 'start': start, 'end': end, 'energy_resolution': resolution}
    if device_type == 'MONITOR':
        circuit_ids = queryable_circuits(email, password)
        if not circuit_ids:
            raise EmporiaHistoryError('Emporia reports no queryable circuits for this monitor.')
        params['circuit_ids'] = ','.join(circuit_ids)
        data = emporia.request(MONITOR_ENDPOINT, params, email=email, password=password)
        entries = data.get('success', []) if isinstance(data, dict) else []
        series = []
        for entry in entries:
            circuit_id = str(entry.get('circuit_id') or '')
            series.append({'device_id': str(entry.get('device_id') or device_id),
                           'circuit_id': circuit_id,
                           'name': str(entry.get('circuit_name') or circuit_id) or circuit_id,
                           'points': _points(entry)})
        return series
    data = emporia.request(CHARGER_ENDPOINT, params, email=email, password=password)
    entries = data.get('success', []) if isinstance(data, dict) else []
    return [{'device_id': str(entry.get('device_id') or device_id), 'circuit_id': '', 'name': 'Charging',
             'points': _points(entry)} for entry in entries]


def history(services, kind, device_id, resolution, start, end):
    """Return the viewer payload for saved Emporia integrations of one kind.

    `services` are the matching STATE records (email/password). Devices are
    listed across every account so the viewer can offer a selector; without an
    explicit device_id the first device found is used, matching the cards.
    """
    if kind not in KINDS:
        raise EmporiaHistoryError('Choose an Emporia Vue or Emporia EV Charger integration first.')
    if resolution not in RESOLUTIONS:
        raise EmporiaHistoryError('Unknown history resolution.')
    if not services:
        raise EmporiaHistoryError('Add an Emporia Vue or Emporia EV Charger integration to view history.')
    device_type = KINDS[kind]
    devices, errors, series = [], [], []
    seen = set()
    for record in services:
        try:
            for device in device_list(record.get('email', ''), record.get('password', ''), device_type):
                if device['device_id'] not in seen:
                    seen.add(device['device_id'])
                    device['_record'] = record  # the owning account; removed before the response
                    devices.append(device)
        except ValueError as error:
            errors.append(str(error))
    chosen = [device for device in devices if device['device_id'] == device_id] if device_id else devices[:1]
    if device_id and not chosen:
        errors.append(f'No Emporia device with serial {device_id} on the configured accounts.')
    for device in chosen:
        record = device.pop('_record')
        try:
            series.extend(_usage(record.get('email', ''), record.get('password', ''), device_type,
                                 device['device_id'], resolution, start, end))
        except ValueError as error:
            errors.append(str(error))
    if not series:
        raise EmporiaHistoryError(errors[0] if errors else 'Emporia returned no usage history for this window.')
    return {'resolution': resolution, 'devices': devices, 'series': series}