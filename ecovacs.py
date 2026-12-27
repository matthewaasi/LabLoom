"""EcoVacs cloud access for the DEEBOT T90 Pro Omni (firmware 1.10x).

EcoVacs has no public REST API for this model, so LabLoom talks to the
Ecovacs cloud through the community ``deebot-client`` library (REST login +
a persistent MQTT session), the same transport Home Assistant's Ecovacs
integration uses. There is no public API-key program: the integration signs
in with the account email and password, exactly like Emporia.

Session hygiene is a hard rule, not a nicety: opening many short-lived
deebot-client sessions in quick succession can knock the robot offline on
the Ecovacs cloud (recovery needs a power-cycle). This module therefore
keeps ONE persistent session per account, shared by every EcoVacs card on
that account, and only reuses it for status refreshes and commands.

Cleaning on firmware 1.10x does not use the library's V1 ``clean``
command (the robot answers ``20003 rcp not support``). Controls go through
``clean_V2`` custom commands, verified on firmware 1.103.0 for both T90
Pro Omni hardware classes (twunby and k2iwaq):

* full clean: ``clean_V2`` ``{"act": "start", "content": {"type": "auto"}}``
* pause / resume: ``clean_V2`` ``{"act": "pause"}`` / ``{"act": "resume"}``
* stop: ``clean_V2`` ``{"act": "stop_and_return"}`` — plain ``stop`` is
  ignored on twunby, while ``stop_and_return`` stops and docks on both
* rooms: ``clean_V2`` ``freeClean`` with one ``1,<room id>`` element per
  room, joined by ``;`` (``"1,2;1,1"``). The leading ``1`` is the element
  type (room), not a pass count, so suction, work mode, water and clean
  count are set globally first and then the room clean is dispatched.

This module has not been verified against a live robot. The payload
builders are pure and unit-tested; the session layer is exercised only
with mocks in tests.
"""
import asyncio
import hashlib
import html
import hmac
import inspect
import time
import re
import secrets
from threading import Lock, Thread

SUCTIONS = ('quiet', 'normal', 'max', 'max_plus')
WORK_MODES = ('vacuum_and_mop', 'vacuum', 'mop', 'mop_after_vacuum')
STATION_ACTIONS = ('empty', 'wash_mop', 'dry_mop')
# stationAction type values, confirmed from firmware 1.103.0 captures.
STATION_TYPES = {'empty': 1, 'dry_mop': 2, 'wash_mop': 4}
DEFAULT_COUNTRY = 'US'
REFRESH_TIMEOUT = 30


class EcoVacsError(ValueError):
    """An EcoVacs sign-in, session, or command failure safe to show on a card."""


class VerificationRequired(EcoVacsError):
    """The stable device ID still needs a one-time email-code verification."""

    verification_required = True


def stable_device_id(email, country=DEFAULT_COUNTRY):
    """Deterministic client device ID for an account.

    Ecovacs trusts a device ID after a one-time email verification, so the
    ID must be identical on every connect. A random ID (as generated from
    the current time) would re-trigger verification on every session.
    """
    return hashlib.md5(f'labloom:{country.upper()}:{email.strip().lower()}'.encode()).hexdigest()


def _area_ids(area_ids):
    ids = []
    for area_id in area_ids or []:
        text = str(area_id).strip()
        if not text:
            continue
        if not re.fullmatch(r'[0-9]+', text):
            raise EcoVacsError(f'Room id {area_id!r} must be a numeric room id.')
        if text not in ids:
            ids.append(text)
    if not ids:
        raise EcoVacsError('Choose at least one room.')
    return ids


def build_free_clean(area_ids):
    """Build a firmware 1.10x freeClean value: ``1,<room id>`` per room."""
    return ';'.join(f'1,{room_id}' for room_id in _area_ids(area_ids))


def clean_v2_payload(action, content=None):
    """Return the (command name, args) for a clean_V2 custom command."""
    if action == 'start' and content is None:
        content = {'type': 'auto'}
    if action == 'stop_and_return':
        return 'clean_V2', {'act': 'stop_and_return'}
    return 'clean_V2', {'act': action, 'content': content if content is not None else {}}


def rooms_payload(area_ids):
    return 'clean_V2', {'act': 'start', 'content': {'type': 'freeClean', 'value': build_free_clean(area_ids)}}


def qc_payload(qcid):
    text = str(qcid).strip()
    if not re.fullmatch(r'[0-9]+', text):
        raise EcoVacsError('Scenario ID must be numeric.')
    return 'clean_V2', {'act': 'start', 'content': {'type': 'qcClean', 'value': text}}


def check_response(response, what):
    """Raise EcoVacsError when a custom command returned a non-zero code."""
    if isinstance(response, dict):
        code = response.get('code')
        if code not in (None, 0, '0'):
            raise EcoVacsError(f'{what} failed (code {code}: {response.get("msg") or "rejected by the robot"}).')
        inner = response.get('data')
        if isinstance(inner, dict) and 'code' in inner and inner['code'] not in (0, '0'):
            raise EcoVacsError(f'{what} failed (code {inner["code"]}: {inner.get("msg") or "rejected by the robot"}).')
    return response


# Sessions are keyed by (email, password fingerprint) so two cards on the
# same account share one MQTT connection. The fingerprint is only a cache
# key within the process; passwords themselves are never stored here.
SESSIONS = {}
LOCK = Lock()
CACHE_KEY = secrets.token_bytes(32)


def _cache_key(email, password):
    return (email.lower(), hmac.digest(CACHE_KEY, password.encode(), hashlib.sha256).hex())


_MAP_OUTLINE_PATCHED = False


def apply_map_outline_fix():
    """Accept ``outlineVer "2"`` in OnMapInfoV2 (upstream PR #1870, unmerged).

    Released deebot-client only accepts ``"1"``, so a T90 Pro Omni on
    firmware 1.10x never publishes MapInfoEvent and the map stays empty.
    This applies the upstream fix at runtime, exactly as written in the PR:
    ``"0"`` is still skipped, ``"1"`` and ``"2"`` notify, everything else
    is still analysed. It is a no-op once the installed library already
    accepts ``"2"``, and returns False when deebot-client is unavailable.
    """
    global _MAP_OUTLINE_PATCHED
    if _MAP_OUTLINE_PATCHED:
        return True
    try:
        from deebot_client.events.map import MapInfoEvent
        from deebot_client.message import HandlingResult
        from deebot_client.messages.json.map import OnMapInfoV2
    except ImportError:
        return False
    try:
        source = inspect.getsource(OnMapInfoV2._handle_body_data_dict)
    except Exception:
        source = ''
    if '("1", "2")' in source or "('1', '2')" in source:
        _MAP_OUTLINE_PATCHED = True
        return True

    @classmethod
    def _handle_body_data_dict(cls, event_bus, data):
        if data.get('outlineVer') == '0':
            # Skip it as it will be sent for non-active maps
            return HandlingResult.success()
        if data.get('outlineVer') not in ('1', '2'):
            # Unsupported version
            return HandlingResult.analyse()
        event_bus.notify(MapInfoEvent(map_id=data['mid'], info=data['info']))
        return HandlingResult.success()

    OnMapInfoV2._handle_body_data_dict = _handle_body_data_dict
    _MAP_OUTLINE_PATCHED = True
    return True


def _imports():
    """Import deebot-client lazily so LabLoom runs without it until EcoVacs is used."""
    try:
        import aiohttp
        from deebot_client.api_client import ApiClient
        from deebot_client.authentication import Authenticator, create_rest_config
        from deebot_client.device import Device
        from deebot_client.mqtt_client import MqttClient, create_mqtt_config
        from deebot_client.util import md5
    except ImportError as error:
        raise EcoVacsError(
            'EcoVacs support needs the deebot-client package. Rebuild the LabLoom image '
            'with the updated requirements.txt, then try again.') from error
    apply_map_outline_fix()
    return aiohttp, ApiClient, Authenticator, create_rest_config, Device, MqttClient, create_mqtt_config, md5


def _strip_svg_style(svg):
    """Drop the <style> block deebot-client embeds in its SVG.

    LabLoom's CSP has no 'unsafe-inline', so browsers refuse that inline
    style and every path falls back to default black fill. The classes it
    defines (.r0-.r5 room fills, .o outline, .v/.m walls, ...) are restyled
    in static/style.css under #ecovacs-map instead.
    """
    if not svg:
        return svg
    return re.sub(r'<style[^>]*>.*?</style>', '', svg, flags=re.DOTALL)


def _replace_map_markers(svg):
    """Swap deebot-client's built-in robot/charger glyphs for the supplied PNGs.

    The generated map places positions with ``<use href="#d" x=".." y=".."/>``
    (robot) and ``<use href="#c" .../>`` (charger), referencing ``<g id="d">``
    / ``<g id="c">`` definitions. Replacing only those definitions keeps the
    library's positions (and rotation/clamping) intact; each ``<image>`` is
    centred on the ``<use>`` point. Maps without those definitions are
    returned unchanged.
    """
    if not svg or '</svg>' not in svg:
        return svg
    markers = {
        'd': '<g id="d"><image href="/icons/ecovacs.png" x="-14" y="-14" '
             'width="28" height="28"/></g>',
        'c': '<g id="c"><image href="/icons/ecovacs-dock.png" x="-11" y="-19.4" '
             'width="22" height="38.8"/></g>',
    }
    for marker_id, replacement in markers.items():
        svg = re.sub(rf'<g[^>]*\bid="{marker_id}"[^>]*>.*?</g>', lambda _m: replacement,
                     svg, count=1, flags=re.DOTALL)
    return svg


def _map_rotation_degrees(device_map):
    """Clockwise rotation deebot-client applied, 0 when it cannot be read."""
    rotation = getattr(getattr(device_map, '_map_data', None), '_rotation', None)
    if rotation is None:
        return 0
    degrees = {'DEG_0': 0, 'DEG_90': 90, 'DEG_180': 180, 'DEG_270': 270}.get(getattr(rotation, 'name', ''))
    if degrees is None:
        try:
            degrees = int(rotation) % 360
        except (TypeError, ValueError):
            degrees = 0
    return degrees if degrees in (0, 90, 180, 270) else 0


def _room_label_point(coordinates, degrees=0):
    """Centroid of a room polygon in SVG units, using deebot-client's transform."""
    points = []
    for spec in str(coordinates or '').split(';'):
        parts = spec.split(',')
        if len(parts) != 2:
            continue
        try:
            points.append((float(parts[0]), float(parts[1])))
        except ValueError:
            continue
    if not points:
        return None
    # Area centroid (shoelace), not the vertex average: room polygons carry
    # many points along one wall, which would drag a vertex average off-centre.
    signed_area = 0.0
    cx = cy = 0.0
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        cross = x1 * y2 - x2 * y1
        signed_area += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if signed_area:
        x, y = cx / (3 * signed_area), cy / (3 * signed_area)
    else:
        x = sum(p[0] for p in points) / len(points)
        y = sum(p[1] for p in points) / len(points)
    if degrees == 90:
        return (y / 50, x / 50)
    if degrees == 180:
        return (-x / 50, y / 50)
    if degrees == 270:
        return (-y / 50, -x / 50)
    return (x / 50, -y / 50)


def _add_room_labels(svg, rooms, degrees=0):
    """Inject a <text> label at each room polygon's centroid."""
    if not svg or '</svg>' not in svg:
        return svg
    labels = []
    for room in rooms or []:
        point = _room_label_point(room.get('coordinates', ''), degrees)
        if point and room.get('name'):
            labels.append(
                f'<g class="ecovacs-room-label" transform="translate({point[0]:.1f} {point[1]:.1f})">'
                f'<rect x="-16" y="-5" width="9" height="10" rx="1.5"/>'
                f'<text x="-4" y="0">{html.escape(str(room["name"]))}</text></g>')
    if not labels:
        return svg
    cut = svg.rfind('</svg>')
    return svg[:cut] + ''.join(labels) + svg[cut:]


class _Session:
    """One persistent asyncio/deebot-client session for an account + device."""

    def __init__(self, email, password, device_id, country):
        self.email = email
        self.password = password
        self.device_id = (device_id or '').strip()
        self.country = country or DEFAULT_COUNTRY
        self.state = {}
        self.rooms = []
        self.device_name = ''
        self.device_class = ''
        self.connected = False
        self.loop = asyncio.new_event_loop()
        self.thread = Thread(target=self._run_loop, name='ecovacs-session', daemon=True)
        self.thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run(self, coro, timeout=REFRESH_TIMEOUT):
        try:
            future = asyncio.run_coroutine_threadsafe(coro, self.loop)
            return future.result(timeout)
        except EcoVacsError:
            raise
        except Exception as error:
            self.connected = False
            raise EcoVacsError(f'EcoVacs session failed: {type(error).__name__}. Try again shortly.') from error

    def _set(self, key, value):
        self.state[key] = value

    def _subscribe(self, device):
        from deebot_client.events import (AvailabilityEvent, BatteryEvent, CleanCountEvent,
                                          ErrorEvent, FanSpeedEvent, LifeSpanEvent, MapChangedEvent,
                                          RoomsEvent, StateEvent, StationEvent, StatsEvent,
                                          TotalStatsEvent, WorkModeEvent)
        from deebot_client.events.water_info import WaterCustomAmountEvent

        async def on_battery(event):
            self._set('battery', event.value)

        async def on_state(event):
            self._set('state', event.state.name)

        async def on_station(event):
            self._set('station', event.state.name)

        async def on_fan(event):
            self._set('suction', event.speed.name.lower())

        async def on_work_mode(event):
            self._set('work_mode', event.mode.name.lower())

        async def on_water(event):
            self._set('water', event.value)

        async def on_stats(event):
            self._set('last_clean', {'area': event.area, 'time': event.time, 'type': event.type})

        async def on_total(event):
            self._set('totals', {'area': event.area, 'time': event.time, 'cleanings': event.cleanings})

        async def on_lifespan(event):
            self._set('lifespan', {**self.state.get('lifespan', {}), event.type.value: round(float(event.percent), 1)})

        async def on_error(event):
            self._set('error', event.description or (f'Error {event.code}' if event.code else None))

        async def on_available(event):
            self._set('available', bool(event.available))

        async def on_count(event):
            self._set('clean_count', event.count)

        async def on_rooms(event):
            self.rooms = [{'id': room.id, 'name': room.name,
                           'coordinates': getattr(room, 'coordinates', '')} for room in event.rooms]
            self._set('map_id', event.map_id)

        # Subscribing to MapChangedEvent enables the map: deebot-client only
        # starts collecting map outline, positions, and trace on first
        # subscription, and get_svg_map() refuses to run before that.
        async def on_map_changed(event):
            self._set('map_updated', event.when.isoformat() if hasattr(event.when, 'isoformat') else str(event.when))

        device.events.subscribe(BatteryEvent, on_battery)
        device.events.subscribe(StateEvent, on_state)
        device.events.subscribe(StationEvent, on_station)
        device.events.subscribe(FanSpeedEvent, on_fan)
        device.events.subscribe(WorkModeEvent, on_work_mode)
        device.events.subscribe(WaterCustomAmountEvent, on_water)
        device.events.subscribe(StatsEvent, on_stats)
        device.events.subscribe(TotalStatsEvent, on_total)
        device.events.subscribe(LifeSpanEvent, on_lifespan)
        device.events.subscribe(ErrorEvent, on_error)
        device.events.subscribe(AvailabilityEvent, on_available)
        device.events.subscribe(CleanCountEvent, on_count)
        device.events.subscribe(RoomsEvent, on_rooms)
        device.events.subscribe(MapChangedEvent, on_map_changed)

    def _pick_device(self, devices):
        candidates = devices.mqtt or []
        if self.device_id:
            wanted = self.device_id.lower()
            for device in candidates:
                info = device.api
                if wanted in (str(info.get('did', '')).lower(), str(info.get('name', '')).lower(),
                              str(info.get('nick', '')).lower()):
                    return device
            names = ', '.join(str(d.api.get('name') or d.api.get('did')) for d in candidates) or 'none found'
            raise EcoVacsError(f'No EcoVacs device matching {self.device_id!r} on this account (found: {names}).')
        if len(candidates) == 1:
            return candidates[0]
        if devices.not_supported:
            classes = ', '.join(sorted({str(d.get('class')) for d in devices.not_supported}))
            raise EcoVacsError(
                f'This account has devices deebot-client does not recognise yet (classes: {classes}). '
                'The T90 Pro Omni needs a twunby or k2iwaq profile; check for a deebot-client update.')
        if not candidates:
            raise EcoVacsError('No supported EcoVacs vacuum found on this account.')
        names = ', '.join(str(d.api.get('name') or d.api.get('did')) for d in candidates)
        raise EcoVacsError(f'{len(candidates)} EcoVacs vacuums found ({names}). Enter a device name or ID to choose one.')

    async def _connect(self):
        aiohttp, ApiClient, Authenticator, create_rest_config, Device, MqttClient, create_mqtt_config, md5 = _imports()
        from deebot_client.exceptions import DeviceVerificationRequiredError
        device_id = stable_device_id(self.email, self.country)
        session = aiohttp.ClientSession()
        try:
            rest = create_rest_config(session, device_id=device_id, alpha_2_country=self.country)
            authenticator = Authenticator(rest, self.email, md5(self.password))
            _install_login2(authenticator, self.password)
            devices = await ApiClient(authenticator).get_devices()
            picked = self._pick_device(devices)
            self.device_name = picked.api.get('nick') or picked.api.get('name') or picked.api.get('did', '')
            self.device_class = str(picked.api.get('class', ''))
            device = Device(picked, authenticator)
            await device.initialize(MqttClient(create_mqtt_config(device_id=device_id, country=self.country), authenticator))
            self._device = device
            self._subscribe(device)
            self.connected = True
        except DeviceVerificationRequiredError as error:
            await session.close()
            raise VerificationRequired(
                'EcoVacs needs to verify this device once. Enter the code emailed '
                'to your account to finish sign-in.') from error
        except EcoVacsError:
            await session.close()
            raise
        except Exception as error:
            await session.close()
            raise EcoVacsError(f'EcoVacs sign-in failed ({type(error).__name__}). Check the account email and password.') from error

    def ensure_connected(self):
        if not self.connected:
            self.run(self._connect())
        return self

    async def _refresh(self):
        from deebot_client.commands.json.battery import GetBattery
        from deebot_client.commands.json.charge_state import GetChargeState
        from deebot_client.commands.json.error import GetError
        from deebot_client.commands.json.fan_speed import GetFanSpeed
        from deebot_client.commands.json.map import GetCachedMapInfo
        from deebot_client.commands.json.network import GetNetInfo
        from deebot_client.commands.json.stats import GetStats, GetTotalStats
        from deebot_client.commands.json.water_info import GetWaterInfo
        from deebot_client.commands.json.work_mode import GetWorkMode
        from deebot_client.commands.json.work_state import GetWorkState
        commands = [GetBattery(), GetWorkState(), GetChargeState(), GetFanSpeed(), GetWorkMode(),
                    GetWaterInfo(), GetStats(), GetTotalStats(), GetError(), GetNetInfo()]
        failures = 0
        for command in commands:
            try:
                await self._device.execute_command(command)
            except Exception:
                failures += 1
        if failures == len(commands):
            raise EcoVacsError('The robot did not answer status requests. It may be asleep or offline; try again shortly.')
        try:
            await self._device.execute_command(GetCachedMapInfo())
            for _ in range(15):
                if self.rooms:
                    break
                await asyncio.sleep(0.2)
        except Exception:
            pass  # rooms are a convenience; status still counts as a success

    def status(self):
        try:
            self.ensure_connected()
            self.run(self._refresh())
        except EcoVacsError:
            raise
        except Exception as error:
            raise EcoVacsError(f'Could not read EcoVacs status: {type(error).__name__}.') from error
        return dict(self.state)

    def rooms(self):
        try:
            self.ensure_connected()
            self.run(self._refresh())
        except EcoVacsError:
            raise
        except Exception as error:
            raise EcoVacsError(f'Could not read EcoVacs rooms: {type(error).__name__}.') from error
        return list(self.rooms)

    async def _map_svg(self):
        device_map = getattr(self._device, 'map', None)
        if device_map is None:
            raise EcoVacsError('This device has no map capability in deebot-client.')
        try:
            device_map.refresh()
            # Map data arrives over MQTT in response to refresh(); give the
            # outline, positions, and trace a moment to land before rendering,
            # stopping early once room data (for the labels) has arrived.
            for _ in range(10):
                if self.__dict__.get('rooms'):
                    break
                await asyncio.sleep(0.2)
            svg = _replace_map_markers(_strip_svg_style(device_map.get_svg_map()))
            # __dict__ lookup: self.rooms is also the method name, so getattr
            # would return the bound method on a session built without __init__.
            return _add_room_labels(svg, self.__dict__.get('rooms', []),
                                    _map_rotation_degrees(device_map))
        except Exception as error:
            raise EcoVacsError(f'Could not render the map: {type(error).__name__}.') from error

    def map_svg(self):
        """Return the floorplan SVG, or None when the robot returns no outline.

        Returning None is normal on firmware whose getMapInfo_V2 outlineVer
        the installed deebot-client does not accept; the page shows the room
        list instead of a broken map.
        """
        try:
            self.ensure_connected()
            return self.run(self._map_svg())
        except EcoVacsError:
            raise
        except Exception as error:
            raise EcoVacsError(f'Could not read the map: {type(error).__name__}.') from error

    async def _custom(self, name, args):
        from deebot_client.commands.json.custom import CustomCommand
        return check_response(await self._device.execute_command(CustomCommand(name, args)), name)

    async def _set_setting(self, command):
        await self._device.execute_command(command)

    async def _apply_clean_settings(self, params):
        """Validate every global clean setting first, then apply them in order.

        Shared by full cleans and room cleans (including scheduled runs) so a
        bad value never leaves the robot with a half-applied configuration.
        """
        from deebot_client.commands.json.clean_count import SetCleanCount
        from deebot_client.commands.json.fan_speed import SetFanSpeed
        from deebot_client.commands.json.water_info import SetWaterInfo
        from deebot_client.commands.json.work_mode import SetWorkMode
        from deebot_client.events import FanSpeedLevel, WorkMode

        suction = str(params.get('suction') or '')
        if suction and suction not in SUCTIONS:
            raise EcoVacsError(f'Suction must be one of: {", ".join(SUCTIONS)}.')
        work_mode = str(params.get('work_mode') or '')
        if work_mode and work_mode not in WORK_MODES:
            raise EcoVacsError(f'Work mode must be one of: {", ".join(WORK_MODES)}.')
        water = params.get('water')
        if water not in (None, ''):
            try:
                water = int(water)
            except (TypeError, ValueError):
                raise EcoVacsError('Water level must be a whole number from 0 to 50.') from None
            if not 0 <= water <= 50:
                raise EcoVacsError('Water level must be a whole number from 0 to 50.')
        passes = params.get('passes')
        if passes not in (None, ''):
            try:
                passes = int(passes)
            except (TypeError, ValueError):
                raise EcoVacsError('Passes must be a whole number from 1 to 3.') from None
            if not 1 <= passes <= 3:
                raise EcoVacsError('Passes must be a whole number from 1 to 3.')
        if suction:
            await self._set_setting(SetFanSpeed(FanSpeedLevel[suction.upper()]))
        if work_mode:
            await self._set_setting(SetWorkMode(WorkMode[work_mode.upper()]))
        if water not in (None, ''):
            await self._set_setting(SetWaterInfo(custom_amount=water))
        if passes not in (None, ''):
            await self._set_setting(SetCleanCount(passes))

    async def _control(self, action, params):
        from deebot_client.commands.json.charge import Charge
        from deebot_client.commands.json.fan_speed import SetFanSpeed
        from deebot_client.commands.json.water_info import SetWaterInfo
        from deebot_client.commands.json.work_mode import SetWorkMode
        from deebot_client.events import FanSpeedLevel, WorkMode

        if action == 'start':
            await self._apply_clean_settings(params)
            await self._custom(*clean_v2_payload('start'))
            return 'Full clean started.'
        if action == 'pause':
            await self._custom(*clean_v2_payload('pause'))
            return 'Cleaning paused.'
        if action == 'resume':
            await self._custom(*clean_v2_payload('resume'))
            return 'Cleaning resumed.'
        if action == 'stop':
            await self._custom(*clean_v2_payload('stop_and_return'))
            return 'Cleaning stopped and the robot is returning to dock.'
        if action == 'dock':
            await self._device.execute_command(Charge())
            return 'Returning to dock.'
        if action == 'set_suction':
            suction = str(params.get('suction') or '')
            if suction not in SUCTIONS:
                raise EcoVacsError(f'Suction must be one of: {", ".join(SUCTIONS)}.')
            await self._set_setting(SetFanSpeed(FanSpeedLevel[suction.upper()]))
            return f'Suction set to {suction}.'
        if action == 'set_work_mode':
            mode = str(params.get('work_mode') or '')
            if mode not in WORK_MODES:
                raise EcoVacsError(f'Work mode must be one of: {", ".join(WORK_MODES)}.')
            await self._set_setting(SetWorkMode(WorkMode[mode.upper()]))
            return f'Work mode set to {mode}.'
        if action == 'set_water':
            try:
                water = int(params.get('water'))
            except (TypeError, ValueError):
                raise EcoVacsError('Water level must be a whole number from 0 to 50.') from None
            if not 0 <= water <= 50:
                raise EcoVacsError('Water level must be a whole number from 0 to 50.')
            await self._set_setting(SetWaterInfo(custom_amount=water))
            return f'Water level set to {water}.'
        if action == 'station':
            kind = str(params.get('station') or '')
            if kind not in STATION_ACTIONS:
                raise EcoVacsError(f'Station action must be one of: {", ".join(STATION_ACTIONS)}.')
            await self._custom('stationAction', {'act': 1, 'type': STATION_TYPES[kind]})
            return {'empty': 'Emptying the dustbin.', 'wash_mop': 'Washing the mop.', 'dry_mop': 'Drying the mop.'}[kind]
        if action == 'scenario':
            await self._custom(*qc_payload(params.get('qcid')))
            return 'Saved app scenario started.'
        if action == 'clean_rooms':
            # Validate everything first, then set the global settings, and
            # only dispatch the room clean once those have all succeeded.
            await self._apply_clean_settings(params)
            await self._custom(*rooms_payload(params.get('rooms') or []))
            return 'Room clean started.'
        raise EcoVacsError(f'Unknown EcoVacs action {action!r}.')

    def control(self, action, params=None):
        try:
            self.ensure_connected()
            return self.run(self._control(action, params or {}))
        except EcoVacsError:
            raise
        except Exception as error:
            raise EcoVacsError(f'EcoVacs command failed: {type(error).__name__}.') from error

    async def _scenarios(self):
        from deebot_client.commands.json.custom import CustomCommand
        response = await self._device.execute_command(CustomCommand('getQuickCommand', {'type': '1,2'}))
        data = response.get('data') if isinstance(response, dict) else None
        entries = data.get('scenes') or data.get('quickCommands') or data.get('list') if isinstance(data, dict) else data
        if not isinstance(entries, list) or not entries:
            raise EcoVacsError('The robot did not return saved app scenarios. They may not be supported on this firmware.')
        scenarios = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            qcid = entry.get('qcid') or entry.get('id')
            if qcid is None:
                continue
            scenarios.append({'qcid': str(qcid), 'name': str(entry.get('name') or f'Scenario {qcid}')})
        if not scenarios:
            raise EcoVacsError('Saved app scenarios could not be understood. The format may have changed.')
        return scenarios

    def scenarios(self):
        try:
            self.ensure_connected()
            return self.run(self._scenarios())
        except EcoVacsError:
            raise
        except Exception as error:
            raise EcoVacsError(f'Could not read saved scenarios: {type(error).__name__}.') from error


def _session(email, password, device_id='', country=DEFAULT_COUNTRY):
    key = _cache_key(email, password)
    with LOCK:
        session = SESSIONS.get(key)
        if session is None or session.device_id != (device_id or '').strip() or session.country != (country or DEFAULT_COUNTRY):
            session = _Session(email, password, device_id, country)
            SESSIONS[key] = session
        return session


def status(email, password, device_id='', country=DEFAULT_COUNTRY):
    """Return the cached event state for the account's EcoVacs vacuum."""
    return _session(email, password, device_id, country).status()


def device_info(email, password, device_id='', country=DEFAULT_COUNTRY):
    session = _session(email, password, device_id, country)
    session.ensure_connected()
    return {'name': session.device_name, 'class': session.device_class}


def rooms(email, password, device_id='', country=DEFAULT_COUNTRY):
    return _session(email, password, device_id, country).rooms()


def cached_rooms(email, password, device_id='', country=DEFAULT_COUNTRY):
    """Rooms from the last status refresh, without issuing new requests."""
    session = _session(email, password, device_id, country)
    session.ensure_connected()
    return list(session.rooms)


def scenarios(email, password, device_id='', country=DEFAULT_COUNTRY):
    return _session(email, password, device_id, country).scenarios()


def map_svg(email, password, device_id='', country=DEFAULT_COUNTRY):
    return _session(email, password, device_id, country).map_svg()


def page(email, password, device_id='', country=DEFAULT_COUNTRY):
    """Status + rooms + device info for the EcoVacs page (map is separate)."""
    session = _session(email, password, device_id, country)
    state = session.status()
    return {'state': state, 'rooms': list(session.rooms),
            'device': {'name': session.device_name, 'class': session.device_class}}


def control(email, password, device_id='', country=DEFAULT_COUNTRY, action='', params=None):
    return _session(email, password, device_id, country).control(action, params)


def for_record(record):
    """Resolve (email, password, device_id, country) from a saved service record."""
    return (record.get('email', ''), record.get('password', ''), record.get('device_id', ''),
            (record.get('country') or DEFAULT_COUNTRY).upper())


def _run_once(coro):
    """Run a one-shot coroutine on a throwaway event loop thread."""
    loop = asyncio.new_event_loop()

    def _runner():
        asyncio.set_event_loop(loop)
        loop.run_forever()

    thread = Thread(target=_runner, daemon=True)
    thread.start()
    try:
        return asyncio.run_coroutine_threadsafe(coro, loop).result(REFRESH_TIMEOUT)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)


# --- login2 risk-verification patch -------------------------------------
# Since late November 2026 the device-verification flow deebot-client 18.x
# implements no longer works: ``user/sendEmailVerifyCode`` with
# ``EMAIL_VERIFY_DEVICE`` answers failure code 0003 ("Parameter error") for
# every account, so no code is ever sent (home-assistant/core#194725,
# DeebotUniverse/client.py#2053). The current Ecovacs app logs in through
# ``v2/user/login2`` instead: an unknown device answers ``HIGH_RISK`` with a
# ``riskTicket``, the code is requested as ``EMAIL_LOGIN_RISK_CHECK`` (which
# answers a ``verifyId``), and checked with ``v2/user/loginByRiskVerify``.
# Until that flow ships in deebot-client (DeebotUniverse/client.py#2114),
# this patch installs it on one Authenticator instance at a time, reusing
# the library's own encryption, signing and response handling, exactly as
# Home Assistant's temporary login2 backport does. China keeps the library
# login: the app's login2 there was not looked at.
_LOGIN2_APP_VERSION = '3.16.1'
_LOGIN2_V2_PATH_FORMAT = ('/v2/private/{country}/{lang}/{deviceId}/{appCode}/{appVersion}'
                          '/{channel}/{deviceType}/{endpoint}')
# Signed with the same client key/secret the library uses for private APIs.
_LOGIN2_CLIENT_KEY = '1520391301804'
_LOGIN2_CLIENT_SECRET = '6c319b2a5cd3e66e39159c2e28f2fce9'
_LOGIN2_PREFIX = '_AuthClient__'
_LOGIN2_REQUIRED = (f'{_LOGIN2_PREFIX}encrypt_account', f'{_LOGIN2_PREFIX}sign',
                    f'{_LOGIN2_PREFIX}request_metadata', f'{_LOGIN2_PREFIX}do_auth_response',
                    f'{_LOGIN2_PREFIX}expect_dict', f'{_LOGIN2_PREFIX}call_private_api',
                    f'{_LOGIN2_PREFIX}complete_login', 'login',
                    'request_device_verification_code', 'verify_device')


def _install_login2(authenticator, password):
    """Switch one Authenticator to the app's login2 risk-verification flow.

    Returns the shared risk state (``{'ticket': ..., 'verify_id': ...}``)
    the patched methods fill in, or None when the patch does not apply
    (no ``_auth_client`` to patch, or a China account). Raises EcoVacsError
    when the installed deebot-client lacks the internals the patch needs.
    """
    client = getattr(authenticator, '_auth_client', None)
    if client is None:
        return None
    try:
        from deebot_client.authentication import _AuthClient
        from deebot_client.const import COUNTRY_CHINA
        from deebot_client.exceptions import (AuthenticationError,
                                              DeviceVerificationRequiredError,
                                              InvalidAuthenticationError)
        from urllib.parse import urljoin
    except ImportError:
        return None
    if getattr(getattr(client, '_config', None), 'country', None) == COUNTRY_CHINA:
        return None
    missing = [name for name in _LOGIN2_REQUIRED if not hasattr(_AuthClient, name)]
    if missing:
        raise EcoVacsError(
            'The installed deebot-client does not support EcoVacs device '
            f'verification (missing: {", ".join(missing)}). Update LabLoom and try again.')

    def private(name):
        return getattr(client, f'{_LOGIN2_PREFIX}{name}')

    library_request_code = client.request_device_verification_code
    library_verify_device = client.verify_device
    state = {'ticket': None, 'verify_id': None}

    async def call_v2(endpoint, params):
        meta = {**client._meta, 'appVersion': _LOGIN2_APP_VERSION}
        url = urljoin(client._config.login_url,
                      _LOGIN2_V2_PATH_FORMAT.format(endpoint=endpoint, **meta))
        signed = private('sign')({**params, **private('request_metadata')()}, meta,
                                 _LOGIN2_CLIENT_KEY, _LOGIN2_CLIENT_SECRET)
        return await private('do_auth_response')(url, signed)

    async def encrypt(value):
        return await private('encrypt_account')(value)

    async def login():
        response = await call_v2('user/login2', {
            'encryptAccount': await encrypt(client._account_id),
            'encryptPwd': await encrypt(password),
        })
        data = private('expect_dict')(response, 'Invalid login2 response')
        result = data.get('loginResult')
        if result == 'HIGH_RISK':
            if not isinstance(ticket := data.get('riskTicket'), str):
                raise AuthenticationError('EcoVacs requires verification but sent no risk ticket.')
            state['ticket'] = ticket
            state['verify_id'] = None
            raise DeviceVerificationRequiredError(f"Login verification required ({data.get('loginRiskScene')})")
        if result != 'SUCCESS':
            raise InvalidAuthenticationError(f'Login rejected ({result})')
        return await private('complete_login')(data, 'Invalid login2 response')

    async def request_device_verification_code():
        if state['ticket'] is None:
            await library_request_code()
            return
        response = await private('call_private_api')('user/sendEmailVerifyCode', {
            'encryptEmail': await encrypt(client._account_id),
            'verifyType': 'EMAIL_LOGIN_RISK_CHECK',
            'supportChar': 'N',
            'isForce': 'N',
        })
        if isinstance(response, dict) and isinstance(verify_id := response.get('verifyId'), str):
            state['verify_id'] = verify_id
            return
        raise AuthenticationError('Invalid risk verification response')

    async def verify_device(verification_code):
        ticket, verify_id = state['ticket'], state['verify_id']
        if ticket is None or verify_id is None:
            return await library_verify_device(verification_code)
        response = await call_v2('user/loginByRiskVerify', {
            'riskTicket': ticket,
            'encryptEmail': await encrypt(client._account_id),
            'verifyId': verify_id,
            'verifyCode': verification_code.strip(),
        })
        credentials = await private('complete_login')(response, 'Invalid loginByRiskVerify response')
        state['ticket'] = state['verify_id'] = None
        return credentials

    client.login = login
    client.request_device_verification_code = request_device_verification_code
    client.verify_device = verify_device
    return state


def _is_verification_required(error):
    # Matched by name: deebot-client is imported lazily and fakes in tests
    # raise a stand-in class with the same name.
    return type(error).__name__ == 'DeviceVerificationRequiredError'


# Risk-check state from a successful "Email me a code" request, so the
# later "Verify code" click (a separate request with a fresh authenticator
# and event loop) can finish the same login2 risk check instead of
# re-running it. Keyed by (password fingerprint, country); values are
# (state, timestamp). Pending state is never written to disk.
PENDING_VERIFICATIONS = {}
PENDING_VERIFICATION_TTL = 900


def _pending_key(email, password, country):
    return (_cache_key(email, password), _normalize_country(country))


def _store_pending(key, state):
    with LOCK:
        PENDING_VERIFICATIONS[key] = (dict(state), time.time())


def _get_pending(key):
    with LOCK:
        entry = PENDING_VERIFICATIONS.get(key)
        if entry is None:
            return None
        state, when = entry
        if time.time() - when > PENDING_VERIFICATION_TTL:
            PENDING_VERIFICATIONS.pop(key, None)
            return None
        return dict(state)


def _clear_pending(key):
    with LOCK:
        PENDING_VERIFICATIONS.pop(key, None)


async def _authenticator_for(email, password, country):
    aiohttp, _, Authenticator, create_rest_config, _, _, _, md5 = _imports()
    session = aiohttp.ClientSession()
    try:
        rest = create_rest_config(session, device_id=stable_device_id(email, country),
                                  alpha_2_country=country)
        authenticator = Authenticator(rest, email, md5(password))
        state = _install_login2(authenticator, password)
        return session, authenticator, state
    except Exception:
        await session.close()
        raise


async def _request_verification_async(email, password, country):
    session, authenticator, state = await _authenticator_for(email, password, country)
    try:
        try:
            await authenticator.authenticate()
        except Exception as error:
            if not _is_verification_required(error):
                raise
            # HIGH_RISK (or a legacy 1013): the risk ticket is now held by
            # this authenticator, so the code request uses the same one.
        else:
            # Login succeeded without a code: the device is already trusted.
            return
        await authenticator.request_device_verification_code()
        if state is not None and state.get('verify_id'):
            _store_pending(_pending_key(email, password, country), state)
    finally:
        await session.close()


async def _verify_device_async(email, password, code, country):
    key = _pending_key(email, password, country)
    pending = _get_pending(key)
    session, authenticator, state = await _authenticator_for(email, password, country)
    try:
        if pending and state is not None:
            # Finish the risk check started by "Email me a code".
            state['ticket'] = pending.get('ticket')
            state['verify_id'] = pending.get('verify_id')
            await authenticator.verify_device(code)
            _clear_pending(key)
            return
        if state is None:
            # Legacy / China flow: the library's own verifyDevice path.
            await authenticator.verify_device(code)
            return
        # No pending risk check (restart, expiry, or an older request):
        # a fresh login decides whether a code is needed at all.
        try:
            await authenticator.authenticate()
        except Exception as error:
            if _is_verification_required(error):
                raise EcoVacsError(
                    'Request a verification code first, then enter the code '
                    'from the newest email.') from error
            raise
        _clear_pending(key)
    finally:
        await session.close()


def _run_verification(make_coro, what):
    """Run a verification coroutine, retrying transient network failures.

    DNS and connection errors are common against the Ecovacs login host
    from containers; a rejected code, by contrast, must not be retried.
    ``make_coro`` must build a fresh coroutine per attempt: a coroutine
    cannot be awaited twice, so reusing one turns a retried DNS failure
    into a RuntimeError.
    """
    last_error = None
    for attempt in range(4):
        try:
            _run_once(make_coro())
            return
        except EcoVacsError:
            raise
        except Exception as error:
            if type(error).__name__ == 'InvalidVerificationCodeError':
                raise EcoVacsError('The verification code was not accepted. '
                                   'Check the code and try again.') from error
            if not isinstance(error, OSError):
                # A rejection from Ecovacs itself (bad credentials, bad
                # parameters): retrying cannot help.
                raise EcoVacsError(f'EcoVacs could not complete {what} ({type(error).__name__}). '
                                   'Check the account email and password and try again.') from error
            last_error = error
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise EcoVacsError(f'Could not reach EcoVacs while {what} ({type(last_error).__name__}: {last_error}). '
                       'Check the container network/DNS and try again.') from last_error


def _normalize_country(country):
    # A blank country must never reach create_rest_config: an empty value
    # builds the host "gl--api.ecovacs.com", which cannot resolve.
    return (country or '').strip().upper() or DEFAULT_COUNTRY


def request_verification(email, password, country=DEFAULT_COUNTRY):
    """Email a one-time code for the stable device ID (no session is kept)."""
    if not email or not password:
        raise EcoVacsError('Enter the EcoVacs account email and password first.')
    _run_verification(lambda: _request_verification_async(email, password, _normalize_country(country)),
                      'requesting a verification code')


def verify_device(email, password, code, country=DEFAULT_COUNTRY):
    """Complete the one-time device verification with the emailed code."""
    if not (code or '').strip():
        raise EcoVacsError('Enter the verification code from your email.')
    if not email or not password:
        raise EcoVacsError('Enter the EcoVacs account email and password first.')
    _run_verification(lambda: _verify_device_async(email, password, code.strip(), _normalize_country(country)),
                      'verifying the device')
