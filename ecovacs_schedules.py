"""LabLoom-managed EcoVacs schedules.

The robot/cloud schedule list from the ECOVACS Home app is not readable or
writable through ``deebot-client`` 18.x: the library ships no schedule
command (checked against the upstream command set and its history), and no
documented custom-command name exists for it. LabLoom therefore keeps its
own schedules in ``dashboard.json`` and fires them from the background
ticker, reusing the already-verified ``ecovacs.control`` actions. A schedule
created here runs even with no dashboard client open; a schedule created in
the ECOVACS Home app still runs on the robot, but LabLoom cannot list or
edit it.

Firing rules: a schedule fires once per occurrence (its local date + time in
its own timezone). The ticker runs every second, and an occurrence stays
due for a 15-minute catch-up window so a container restart shortly after
the scheduled time still fires it. An occurrence that predates the
schedule's creation never fires.
"""
import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import ecovacs

DAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
DAY_NAMES = {'mon': 'Mon', 'tue': 'Tue', 'wed': 'Wed', 'thu': 'Thu',
             'fri': 'Fri', 'sat': 'Sat', 'sun': 'Sun'}
ACTION_KINDS = ('full', 'rooms', 'scenario', 'dock', 'station')
CATCH_UP = timedelta(minutes=15)
MAX_SCHEDULES_PER_SERVICE = 50


def _parse_int(value, field, low, high):
    if isinstance(value, bool) or value in (None, ''):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f'{field} must be a whole number from {low} to {high}.') from None
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f'{field} must be a whole number from {low} to {high}.')
    if not low <= number <= high:
        raise ValueError(f'{field} must be a whole number from {low} to {high}.')
    return number


def _clean_settings(action):
    """Validate the optional global clean settings shared by full/room cleans."""
    settings = {}
    suction = str(action.get('suction') or '')
    if suction:
        if suction not in ecovacs.SUCTIONS:
            raise ValueError(f'Suction must be one of: {", ".join(ecovacs.SUCTIONS)}.')
        settings['suction'] = suction
    work_mode = str(action.get('work_mode') or '')
    if work_mode:
        if work_mode not in ecovacs.WORK_MODES:
            raise ValueError(f'Work mode must be one of: {", ".join(ecovacs.WORK_MODES)}.')
        settings['work_mode'] = work_mode
    water = _parse_int(action.get('water'), 'Water level', 0, 50)
    if water is not None:
        settings['water'] = water
    passes = _parse_int(action.get('passes'), 'Passes', 1, 3)
    if passes is not None:
        settings['passes'] = passes
    return settings


def _clean_action(action):
    if not isinstance(action, dict):
        raise ValueError('Choose what the schedule should do.')
    kind = action.get('kind')
    if kind not in ACTION_KINDS:
        raise ValueError('Choose what the schedule should do.')
    if kind in ('full', 'rooms'):
        cleaned = {'kind': kind, **_clean_settings(action)}
        if kind == 'rooms':
            try:
                cleaned['rooms'] = ecovacs._area_ids(action.get('rooms'))
            except ValueError as error:
                raise ValueError(str(error)) from None
        return cleaned
    if kind == 'scenario':
        qcid = str(action.get('qcid') or '').strip()
        if not re.fullmatch(r'[0-9]+', qcid):
            raise ValueError('Choose a saved app scenario for this schedule.')
        return {'kind': kind, 'qcid': qcid}
    if kind == 'dock':
        return {'kind': kind}
    station = str(action.get('station') or '')
    if station not in ecovacs.STATION_ACTIONS:
        raise ValueError(f'Station action must be one of: {", ".join(ecovacs.STATION_ACTIONS)}.')
    return {'kind': kind, 'station': station}


def validate_schedule(data, existing=None):
    """Return a normalized schedule dict, or raise ValueError with a safe message.

    ``existing`` is the stored schedule being edited, if any; its id,
    creation time, and last-fire bookkeeping are preserved.
    """
    if not isinstance(data, dict):
        raise ValueError('Schedule data must be an object.')
    name = str(data.get('name') or '').strip()
    if not 1 <= len(name) <= 80:
        raise ValueError('Give the schedule a name of up to 80 characters.')
    days = data.get('days')
    if not isinstance(days, list) or not days:
        raise ValueError('Choose at least one day for the schedule.')
    cleaned_days = []
    for day in days:
        if day not in DAYS:
            raise ValueError('Choose valid schedule days.')
        if day not in cleaned_days:
            cleaned_days.append(day)
    cleaned_days.sort(key=DAYS.index)
    time_text = str(data.get('time') or '').strip()
    if not re.fullmatch(r'([01][0-9]|2[0-3]):[0-5][0-9]', time_text):
        raise ValueError('Schedule time must be a 24-hour time like 08:30.')
    zone_name = str(data.get('timezone') or 'UTC').strip() or 'UTC'
    try:
        ZoneInfo(zone_name)
    except Exception:
        raise ValueError('Choose a valid timezone.') from None
    service_id = str(data.get('service_id') or '').strip()
    if not service_id:
        raise ValueError('Choose an EcoVacs integration for the schedule.')
    schedule = {
        'id': (existing or {}).get('id') or secrets.token_hex(8),
        'service_id': service_id,
        'name': name,
        'enabled': bool(data.get('enabled', True)),
        'days': cleaned_days,
        'time': time_text,
        'timezone': zone_name,
        'action': _clean_action(data.get('action')),
        'created_at': (existing or {}).get('created_at') or datetime.now(timezone.utc).isoformat(),
        'last_fired': (existing or {}).get('last_fired'),
        'last_result': (existing or {}).get('last_result'),
        'last_error': (existing or {}).get('last_error'),
    }
    return schedule


def _zone(schedule):
    try:
        return ZoneInfo(schedule.get('timezone') or 'UTC')
    except Exception:
        return timezone.utc


def _occurrence_key(schedule, local):
    return f'{local.date().isoformat()}T{schedule["time"]}'


def due_occurrence(schedule, now):
    """Return the occurrence key (local date + time) due at ``now``, else None."""
    if not schedule.get('enabled'):
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(_zone(schedule))
    if DAYS[local.weekday()] not in schedule.get('days', []):
        return None
    hour, minute = (int(part) for part in schedule['time'].split(':'))
    occurrence = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local < occurrence or local >= occurrence + CATCH_UP:
        return None
    key = _occurrence_key(schedule, local)
    if schedule.get('last_fired') == key:
        return None
    created = schedule.get('created_at')
    if created:
        try:
            if occurrence.astimezone(timezone.utc) < datetime.fromisoformat(created):
                return None
        except ValueError:
            pass
    return key


def due_schedules(schedules, now):
    """Return [(schedule, occurrence_key)] for enabled schedules due at ``now``."""
    return [(schedule, key) for schedule in schedules or []
            if isinstance(schedule, dict) and (key := due_occurrence(schedule, now))]


def next_occurrence(schedule, now):
    """Return the next firing datetime in the schedule's timezone, or None."""
    if not schedule.get('enabled') or not schedule.get('days'):
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(_zone(schedule))
    hour, minute = (int(part) for part in schedule['time'].split(':'))
    for offset in range(8):
        day = local.date() + timedelta(days=offset)
        if DAYS[day.weekday()] not in schedule['days']:
            continue
        candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=_zone(schedule))
        if candidate > now:
            return candidate
    return None


def control_params_for_schedule(schedule):
    """Map a validated schedule action to an ``ecovacs.control`` call."""
    action = schedule['action']
    kind = action['kind']
    if kind == 'full':
        return 'start', {key: value for key, value in action.items() if key != 'kind'}
    if kind == 'rooms':
        return 'clean_rooms', {key: value for key, value in action.items() if key != 'kind'}
    if kind == 'scenario':
        return 'scenario', {'qcid': action['qcid']}
    if kind == 'dock':
        return 'dock', {}
    return 'station', {'station': action['station']}
