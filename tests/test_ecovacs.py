"""EcoVacs T90 Pro Omni tests with mocked deebot-client and cloud session."""
import asyncio
import sys
import types
import unittest
from unittest.mock import patch

import ecovacs
from metrics import collect_metrics
from server import clean


def fake_deebot_modules():
    """Stub deebot_client enough for _Session._control to run offline."""
    modules = {}

    def module(name):
        mod = types.ModuleType(name)
        modules[name] = mod
        sys.modules[name] = mod
        return mod

    class FakeCommand:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class CustomCommand(FakeCommand):
        pass

    class Charge(FakeCommand):
        pass

    class SetFanSpeed(FakeCommand):
        pass

    class SetWorkMode(FakeCommand):
        pass

    class SetWaterInfo(FakeCommand):
        pass

    class SetCleanCount(FakeCommand):
        pass

    from enum import Enum

    class Level(Enum):
        QUIET = 'quiet'
        NORMAL = 'normal'
        MAX = 'max'
        MAX_PLUS = 'max_plus'

    class Mode(Enum):
        VACUUM_AND_MOP = 'vacuum_and_mop'
        VACUUM = 'vacuum'
        MOP = 'mop'
        MOP_AFTER_VACUUM = 'mop_after_vacuum'

    for name in ('deebot_client', 'deebot_client.commands', 'deebot_client.commands.json',
                 'deebot_client.commands.json.custom', 'deebot_client.commands.json.charge',
                 'deebot_client.commands.json.clean_count', 'deebot_client.commands.json.fan_speed',
                 'deebot_client.commands.json.water_info', 'deebot_client.commands.json.work_mode',
                 'deebot_client.events'):
        module(name)
    sys.modules['deebot_client.commands.json.custom'].CustomCommand = CustomCommand
    sys.modules['deebot_client.commands.json.charge'].Charge = Charge
    sys.modules['deebot_client.commands.json.clean_count'].SetCleanCount = SetCleanCount
    sys.modules['deebot_client.commands.json.fan_speed'].SetFanSpeed = SetFanSpeed
    sys.modules['deebot_client.commands.json.water_info'].SetWaterInfo = SetWaterInfo
    sys.modules['deebot_client.commands.json.work_mode'].SetWorkMode = SetWorkMode
    sys.modules['deebot_client.events'].FanSpeedLevel = Level
    sys.modules['deebot_client.events'].WorkMode = Mode
    return modules


class FakeDevice:
    def __init__(self):
        self.sent = []

    async def execute_command(self, command):
        self.sent.append(command)
        return {'code': 0, 'msg': 'ok'}


def run_control(device, action, params=None):
    session = object.__new__(ecovacs._Session)
    session._device = device
    return asyncio.run(session._control(action, params or {}))


class PayloadTests(unittest.TestCase):
    def test_free_clean_uses_one_room_element_per_room_in_order(self):
        self.assertEqual(ecovacs.build_free_clean(['6', '11', '8']), '1,6;1,11;1,8')

    def test_free_clean_dedupes_and_rejects_bad_ids(self):
        self.assertEqual(ecovacs.build_free_clean([6, '6', 3]), '1,6;1,3')
        with self.assertRaises(ecovacs.EcoVacsError):
            ecovacs.build_free_clean(['3 3'])
        with self.assertRaises(ecovacs.EcoVacsError):
            ecovacs.build_free_clean([])

    def test_clean_v2_payloads_for_firmware_110x(self):
        self.assertEqual(ecovacs.clean_v2_payload('start'),
                         ('clean_V2', {'act': 'start', 'content': {'type': 'auto'}}))
        self.assertEqual(ecovacs.clean_v2_payload('pause'),
                         ('clean_V2', {'act': 'pause', 'content': {}}))
        self.assertEqual(ecovacs.clean_v2_payload('stop_and_return'),
                         ('clean_V2', {'act': 'stop_and_return'}))
        self.assertEqual(ecovacs.rooms_payload(['2', '1']),
                         ('clean_V2', {'act': 'start', 'content': {'type': 'freeClean', 'value': '1,2;1,1'}}))
        self.assertEqual(ecovacs.qc_payload('5510'),
                         ('clean_V2', {'act': 'start', 'content': {'type': 'qcClean', 'value': '5510'}}))
        with self.assertRaises(ecovacs.EcoVacsError):
            ecovacs.qc_payload('abc')

    def test_check_response_accepts_ok_and_rejects_robot_codes(self):
        self.assertEqual(ecovacs.check_response({'code': 0}, 'clean'), {'code': 0})
        with self.assertRaises(ecovacs.EcoVacsError):
            ecovacs.check_response({'code': 20003, 'msg': 'rcp not support'}, 'clean')


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(lambda: [sys.modules.pop(name, None) for name in fake_deebot_modules()])
        fake_deebot_modules()

    def test_stop_uses_stop_and_return(self):
        device = FakeDevice()
        self.assertIn('dock', run_control(device, 'stop'))
        self.assertEqual(device.sent[0].args, ('clean_V2', {'act': 'stop_and_return'}))

    def test_clean_rooms_sets_global_settings_before_dispatch(self):
        device = FakeDevice()
        run_control(device, 'clean_rooms',
                    {'rooms': ['6', '8'], 'suction': 'quiet', 'work_mode': 'mop_after_vacuum',
                     'water': 20, 'passes': 2})
        self.assertEqual([type(command).__name__ for command in device.sent],
                         ['SetFanSpeed', 'SetWorkMode', 'SetWaterInfo', 'SetCleanCount', 'CustomCommand'])
        self.assertEqual(device.sent[-1].args,
                         ('clean_V2', {'act': 'start', 'content': {'type': 'freeClean', 'value': '1,6;1,8'}}))

    def test_start_applies_optional_settings_before_dispatch(self):
        device = FakeDevice()
        run_control(device, 'start', {'suction': 'max', 'work_mode': 'vacuum', 'water': 30, 'passes': 2})
        self.assertEqual([type(command).__name__ for command in device.sent],
                         ['SetFanSpeed', 'SetWorkMode', 'SetWaterInfo', 'SetCleanCount', 'CustomCommand'])
        self.assertEqual(device.sent[-1].args,
                         ('clean_V2', {'act': 'start', 'content': {'type': 'auto'}}))
        run_control(device, 'start')  # no settings: dispatch only
        self.assertEqual(device.sent[-1].args,
                         ('clean_V2', {'act': 'start', 'content': {'type': 'auto'}}))

    def test_clean_rooms_validates_before_sending_anything(self):
        device = FakeDevice()
        with self.assertRaises(ecovacs.EcoVacsError):
            run_control(device, 'clean_rooms', {'rooms': ['6'], 'suction': 'loud'})
        self.assertEqual(device.sent, [])

    def test_station_action_uses_verified_type_values(self):
        device = FakeDevice()
        run_control(device, 'station', {'station': 'wash_mop'})
        self.assertEqual(device.sent[0].args, ('stationAction', {'act': 1, 'type': 4}))


class ServerCleanTests(unittest.TestCase):
    def test_ecovacs_requires_credentials_and_blanks_url(self):
        record = clean({'kind': 'ecovacs', 'email': 'you@example.com', 'password': 'secret'})
        self.assertEqual(record['url'], '')
        with self.assertRaises(ValueError):
            clean({'kind': 'ecovacs', 'email': 'you@example.com'})

    def test_ecovacs_country_must_be_two_letters_and_device_names_may_have_spaces(self):
        record = clean({'kind': 'ecovacs', 'email': 'you@example.com', 'password': 'secret',
                        'country': 'us', 'device_id': 'My T90'})
        self.assertEqual(record['country'], 'US')
        with self.assertRaises(ValueError):
            clean({'kind': 'ecovacs', 'email': 'you@example.com', 'password': 'secret', 'country': 'USA'})


class ReaderTests(unittest.TestCase):
    def test_collect_metrics_maps_cached_event_state(self):
        state = {'state': 'CLEANING', 'battery': 87, 'station': 'IDLE', 'suction': 'quiet',
                 'work_mode': 'vacuum', 'water': 30,
                 'last_clean': {'area': 42, 'time': 1200, 'type': 'auto'},
                 'totals': {'area': 1000, 'time': 3600, 'cleanings': 12},
                 'lifespan': {'filter': 82.0, 'brush': 54.0}, 'error': None}
        config = {'kind': 'ecovacs', 'email': 'you@example.com', 'password': 'secret', 'country': 'US',
                  'metrics': ['state', 'battery', 'station', 'suction', 'work_mode', 'water',
                              'last_clean', 'totals', 'lifespan', 'error', 'rooms']}
        with patch('ecovacs.status', return_value=state), \
             patch('ecovacs.device_info', return_value={'name': 'T90', 'class': 'twunby'}), \
             patch('ecovacs.cached_rooms', return_value=[{'id': 6, 'name': 'Kitchen'}]):
            values, options, _ = collect_metrics(config)
        self.assertEqual(values['Robot state'], 'Cleaning')
        self.assertEqual(values['Station'], 'Idle')
        self.assertEqual(values['Suction'], 'Quiet')
        self.assertEqual(values['Work mode'], 'Vacuum')
        self.assertEqual(values['Last clean'], '452 sq ft · 20m · Auto')
        self.assertEqual(values['Battery'], '87%')
        self.assertEqual(options['rooms'], [{'id': 6, 'name': 'Kitchen'}])
        self.assertEqual(values['Component lifespan'], ['Brush 54.0%', 'Filter 82.0%'])


class MapTests(unittest.TestCase):
    def _session_with_map(self, svg):
        class FakeMap:
            def __init__(self):
                self.refreshed = False

            def refresh(self):
                self.refreshed = True

            def get_svg_map(self):
                return svg

        session = object.__new__(ecovacs._Session)
        session._device = types.SimpleNamespace(map=FakeMap())
        return session

    def test_map_svg_refreshes_then_returns_svg(self):
        session = self._session_with_map('<svg/>')
        self.assertEqual(asyncio.run(session._map_svg()), '<svg/>')
        self.assertTrue(session._device.map.refreshed)

    def test_map_svg_none_is_a_valid_no_outline_result(self):
        session = self._session_with_map(None)
        self.assertIsNone(asyncio.run(session._map_svg()))

    def test_map_svg_strips_embedded_style_block(self):
        # The library's <style> is blocked by LabLoom's CSP; the page
        # restyles the same classes in style.css instead.
        session = self._session_with_map(
            '<svg><style>.r0{fill:#a2bce7}</style><path class="r0" d="M0 0"/></svg>')
        self.assertEqual(asyncio.run(session._map_svg()),
                         '<svg><path class="r0" d="M0 0"/></svg>')

    def test_strip_svg_style_preserves_style_free_and_empty(self):
        self.assertEqual(ecovacs._strip_svg_style('<svg/>'), '<svg/>')
        self.assertIsNone(ecovacs._strip_svg_style(None))
        self.assertEqual(ecovacs._strip_svg_style(''), '')

    def test_map_svg_adds_room_labels_at_polygon_centroids(self):
        session = self._session_with_map('<svg viewBox="0 0 100 100"></svg>')
        session.rooms = [{'id': 6, 'name': 'Kitchen', 'coordinates': '0,0;100,0;100,100;0,100'}]
        self.assertEqual(
            asyncio.run(session._map_svg()),
            '<svg viewBox="0 0 100 100">'
            '<g class="ecovacs-room-label" transform="translate(1.0 -1.0)">'
            '<rect x="-16" y="-5" width="9" height="10" rx="1.5"/>'
            '<text x="-4" y="0">Kitchen</text></g></svg>')

    def test_room_label_point_rotates_with_map(self):
        self.assertEqual(ecovacs._room_label_point('0,0;100,0;100,100;0,100', 90), (1.0, 1.0))
        self.assertEqual(ecovacs._room_label_point('0,0;100,0;100,100;0,100', 180), (-1.0, 1.0))
        self.assertEqual(ecovacs._room_label_point('0,0;100,0;100,100;0,100', 270), (-1.0, -1.0))
        self.assertIsNone(ecovacs._room_label_point(''))
        self.assertIsNone(ecovacs._room_label_point('not,a,polygon'))

    def test_room_label_point_ignores_vertex_density(self):
        # Extra points along the top edge must not drag the label off-centre.
        self.assertEqual(
            ecovacs._room_label_point('0,0;25,0;50,0;75,0;100,0;100,100;0,100'),
            (1.0, -1.0))

    def test_add_room_labels_escapes_names_and_skips_nameless(self):
        svg = ecovacs._add_room_labels(
            '<svg></svg>',
            [{'id': 1, 'name': 'Matt\'s <Office>', 'coordinates': '0,0;50,0;50,50;0,50'},
             {'id': 2, 'name': '', 'coordinates': '0,0;50,0;50,50;0,50'}])
        self.assertIn("Matt&#x27;s &lt;Office&gt;", svg)
        self.assertEqual(svg.count('<text '), 1)

    def test_map_svg_uses_supplied_icons_for_robot_and_charger(self):
        # deebot-client renders positions as <use> of the #d/#c definitions;
        # LabLoom swaps only the definitions, keeping the <use> positions.
        session = self._session_with_map(
            '<svg><defs>'
            '<g id="d"><circle r="5" fill="blue"/></g>'
            '<g id="c"><path d="M4-6.4C4-4.2 0 0 0 0"/></g>'
            '</defs><use href="#d" x="10" y="-20"/><use href="#c" x="-30" y="40"/></svg>')
        result = asyncio.run(session._map_svg())
        self.assertIn('<g id="d"><image href="/icons/ecovacs.png" x="-14" y="-14" '
                      'width="28" height="28"/></g>', result)
        self.assertIn('<g id="c"><image href="/icons/ecovacs-dock.png" x="-11" y="-19.4" '
                      'width="22" height="38.8"/></g>', result)
        self.assertIn('<use href="#d" x="10" y="-20"/>', result)
        self.assertIn('<use href="#c" x="-30" y="40"/>', result)
        self.assertNotIn('fill="blue"', result)

    def test_replace_map_markers_leaves_maps_without_markers_unchanged(self):
        self.assertEqual(ecovacs._replace_map_markers('<svg><path d="M0 0"/></svg>'),
                         '<svg><path d="M0 0"/></svg>')
        self.assertIsNone(ecovacs._replace_map_markers(None))
        self.assertEqual(ecovacs._replace_map_markers(''), '')

    def test_map_svg_without_map_capability_raises(self):
        session = object.__new__(ecovacs._Session)
        session._device = types.SimpleNamespace(map=None)
        with self.assertRaises(ecovacs.EcoVacsError):
            asyncio.run(session._map_svg())

    def test_page_combines_status_rooms_and_device(self):
        class FakeSession:
            rooms = [{'id': 6, 'name': 'Kitchen'}]
            device_name = 'T90'
            device_class = 'twunby'

            def status(self):
                return {'battery': 87, 'state': 'IDLE'}

        with patch('ecovacs._session', return_value=FakeSession()):
            result = ecovacs.page('you@example.com', 'secret')
        self.assertEqual(result['state']['battery'], 87)
        self.assertEqual(result['rooms'], [{'id': 6, 'name': 'Kitchen'}])
        self.assertEqual(result['device'], {'name': 'T90', 'class': 'twunby'})


def make_outline_modules():
    """Stub the map message classes with the *unpatched* upstream behaviour."""
    from enum import Enum

    class HandlingState(Enum):
        SUCCESS = 1
        ANALYSE = 4

    class HandlingResult:
        def __init__(self, state):
            self.state = state

        @classmethod
        def success(cls):
            return cls(HandlingState.SUCCESS)

        @classmethod
        def analyse(cls):
            return cls(HandlingState.ANALYSE)

    class MapInfoEvent:
        def __init__(self, map_id, info):
            self.map_id = map_id
            self.info = info

    class OnMapInfoV2:
        @classmethod
        def _handle_body_data_dict(cls, event_bus, data):
            if data.get('outlineVer') == '0':
                return HandlingResult.success()
            if data.get('outlineVer') != '1':
                return HandlingResult.analyse()
            event_bus.notify(MapInfoEvent(map_id=data['mid'], info=data['info']))
            return HandlingResult.success()

    modules = {}
    for name in ('deebot_client', 'deebot_client.events', 'deebot_client.events.map',
                 'deebot_client.message', 'deebot_client.messages', 'deebot_client.messages.json',
                 'deebot_client.messages.json.map'):
        mod = types.ModuleType(name)
        modules[name] = mod
        sys.modules[name] = mod
    sys.modules['deebot_client.message'].HandlingResult = HandlingResult
    sys.modules['deebot_client.message'].HandlingState = HandlingState
    sys.modules['deebot_client.events.map'].MapInfoEvent = MapInfoEvent
    sys.modules['deebot_client.messages.json.map'].OnMapInfoV2 = OnMapInfoV2
    return OnMapInfoV2, HandlingState


class FakeBus:
    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)


class MapOutlineFixTests(unittest.TestCase):
    def setUp(self):
        self._saved = ecovacs._MAP_OUTLINE_PATCHED
        ecovacs._MAP_OUTLINE_PATCHED = False
        self.addCleanup(self._restore)

    def _restore(self):
        ecovacs._MAP_OUTLINE_PATCHED = self._saved
        for name in list(sys.modules):
            if name.startswith('deebot_client'):
                del sys.modules[name]

    def _handle(self, version):
        from deebot_client.messages.json.map import OnMapInfoV2
        bus = FakeBus()
        data = {'mid': '123', 'info': 'INFO', 'outlineVer': version}
        return OnMapInfoV2._handle_body_data_dict(bus, data), bus

    def test_unpatched_library_rejects_outline_ver_2(self):
        _, state = make_outline_modules()
        result, bus = self._handle('2')
        self.assertEqual(result.state, state.ANALYSE)
        self.assertEqual(bus.events, [])

    def test_patch_accepts_1_and_2_and_keeps_0_and_3_behaviour(self):
        _, state = make_outline_modules()
        self.assertTrue(ecovacs.apply_map_outline_fix())
        for version in ('1', '2'):
            result, bus = self._handle(version)
            self.assertEqual(result.state, state.SUCCESS)
            self.assertEqual([(event.map_id, event.info) for event in bus.events], [('123', 'INFO')])
        result, bus = self._handle('0')
        self.assertEqual(result.state, state.SUCCESS)
        self.assertEqual(bus.events, [])
        result, bus = self._handle('3')
        self.assertEqual(result.state, state.ANALYSE)
        self.assertEqual(bus.events, [])

    def test_patch_is_idempotent(self):
        make_outline_modules()
        self.assertTrue(ecovacs.apply_map_outline_fix())
        from deebot_client.messages.json.map import OnMapInfoV2
        first = OnMapInfoV2._handle_body_data_dict.__func__
        self.assertTrue(ecovacs.apply_map_outline_fix())
        self.assertIs(OnMapInfoV2._handle_body_data_dict.__func__, first)

    def test_patch_is_a_no_op_when_upstream_already_accepts_2(self):
        # A handler whose source already contains the ("1", "2") tuple must
        # not be replaced.
        class AlreadyFixed:
            @classmethod
            def _handle_body_data_dict(cls, event_bus, data):
                if data.get('outlineVer') not in ('1', '2'):
                    return None
                return None

        for name in ('deebot_client', 'deebot_client.events', 'deebot_client.events.map',
                     'deebot_client.message', 'deebot_client.messages', 'deebot_client.messages.json',
                     'deebot_client.messages.json.map'):
            sys.modules[name] = types.ModuleType(name)
        sys.modules['deebot_client.events.map'].MapInfoEvent = object
        sys.modules['deebot_client.message'].HandlingResult = object
        sys.modules['deebot_client.messages.json.map'].OnMapInfoV2 = AlreadyFixed
        self.assertTrue(ecovacs.apply_map_outline_fix())
        self.assertIs(sys.modules['deebot_client.messages.json.map'].OnMapInfoV2._handle_body_data_dict.__func__,
                      AlreadyFixed._handle_body_data_dict.__func__)


    def test_collect_metrics_survives_oddly_typed_state(self):
        # Robot payloads are not type-checked by deebot-client; a string
        # time or a None state must degrade to Unavailable, never crash
        # the snapshot into a generic "unexpected response".
        state = {'state': None, 'battery': '87', 'station': None,
                 'last_clean': {'area': '42', 'time': '1200', 'type': 3},
                 'totals': {'cleanings': 12, 'area': 1000, 'time': '3600'},
                 'lifespan': {'filter': '82', 'brush': 54.0}, 'error': None}
        config = {'kind': 'ecovacs', 'email': 'you@example.com', 'password': 'secret', 'country': 'US',
                  'metrics': ['state', 'battery', 'station', 'suction', 'work_mode', 'water',
                              'last_clean', 'totals', 'lifespan', 'error', 'rooms']}
        with patch('ecovacs.status', return_value=state), \
             patch('ecovacs.device_info', return_value={'name': 'T90', 'class': 'twunby'}), \
             patch('ecovacs.cached_rooms', return_value=[]):
            values, _, _ = collect_metrics(config)
        self.assertIsNone(values['Robot state'])
        self.assertIsNone(values['Battery'])
        self.assertEqual(values['Last clean'], '452 sq ft')
        self.assertEqual(values['Totals'], '12 cleanings · 10,764 sq ft')
        self.assertEqual(values['Component lifespan'], ['Brush 54.0%'])


class SessionCacheTests(unittest.TestCase):
    def test_cache_key_is_stable_and_password_sensitive(self):
        # Regression: _cache_key must not raise NameError (hashlib was
        # accidentally dropped from ecovacs.py imports, which broke every
        # EcoVacs call before it reached the cloud).
        key = ecovacs._cache_key('You@Example.com', 'secret')
        self.assertEqual(key, ecovacs._cache_key('you@example.com', 'secret'))
        self.assertNotEqual(key, ecovacs._cache_key('you@example.com', 'other'))
        self.assertEqual(key[0], 'you@example.com')

    def test_session_is_reused_for_the_same_account(self):
        class FakeSession:
            def __init__(self, email, password, device_id, country):
                self.device_id = device_id
                self.country = country

        with patch('ecovacs._Session', FakeSession), patch.dict(ecovacs.SESSIONS, {}, clear=True):
            first = ecovacs._session('you@example.com', 'secret', '', 'US')
            second = ecovacs._session('you@example.com', 'secret', '', 'US')
            self.assertIs(first, second)
            self.assertEqual(len(ecovacs.SESSIONS), 1)


class DeviceVerificationTests(unittest.TestCase):
    def test_stable_device_id_is_deterministic_and_account_scoped(self):
        self.assertEqual(ecovacs.stable_device_id('You@Example.com', 'US'),
                         ecovacs.stable_device_id('you@example.com', 'us'))
        self.assertNotEqual(ecovacs.stable_device_id('you@example.com', 'US'),
                            ecovacs.stable_device_id('other@example.com', 'US'))
        self.assertNotEqual(ecovacs.stable_device_id('you@example.com', 'US'),
                            ecovacs.stable_device_id('you@example.com', 'DE'))

    def test_connect_surfaces_verification_required(self):
        class DeviceVerificationRequiredError(Exception):
            pass

        class FakeApiClient:
            def __init__(self, authenticator):
                pass

            async def get_devices(self):
                raise DeviceVerificationRequiredError('1013')

        class FakeSession:
            async def close(self):
                pass

        class FakeAuthenticator:
            def __init__(self, rest, email, password_hash):
                pass

        fake_imports = (types.SimpleNamespace(ClientSession=lambda: FakeSession()),
                        FakeApiClient, FakeAuthenticator, lambda *a, **k: object(),
                        object, object, object, lambda text: 'hash')
        exceptions_module = types.ModuleType('deebot_client.exceptions')
        exceptions_module.DeviceVerificationRequiredError = DeviceVerificationRequiredError
        session = object.__new__(ecovacs._Session)
        session.email, session.password, session.country = 'you@example.com', 'secret', 'US'
        with patch('ecovacs._imports', return_value=fake_imports), \
             patch.dict(sys.modules, {'deebot_client.exceptions': exceptions_module}):
            with self.assertRaises(ecovacs.VerificationRequired) as caught:
                asyncio.run(session._connect())
        self.assertTrue(caught.exception.verification_required)

    def test_request_and_verify_use_the_stable_device_id(self):
        seen = {}

        class DeviceVerificationRequiredError(Exception):
            pass

        class FakeAuthenticator:
            def __init__(self, rest, email, password_hash):
                seen['email'] = email

            async def authenticate(self):
                seen['authenticated'] = True
                raise DeviceVerificationRequiredError('1013')

            async def request_device_verification_code(self):
                seen['requested'] = True

            async def verify_device(self, code):
                seen['verified'] = code

        class FakeSession:
            async def close(self):
                pass

        def fake_create_rest_config(session, *, device_id, alpha_2_country):
            seen['device_id'] = device_id
            seen['country'] = alpha_2_country
            return object()

        fake_imports = (types.SimpleNamespace(ClientSession=lambda: FakeSession()),
                        object, FakeAuthenticator, fake_create_rest_config, object, object, object,
                        lambda text: 'hash')
        with patch('ecovacs._imports', return_value=fake_imports):
            ecovacs.request_verification('you@example.com', 'secret', 'US')
            ecovacs.verify_device('you@example.com', 'secret', ' 123456 ', 'US')
        self.assertEqual(seen['device_id'], ecovacs.stable_device_id('you@example.com', 'US'))
        self.assertTrue(seen['authenticated'])
        self.assertTrue(seen['requested'])
        self.assertEqual(seen['verified'], '123456')
        with self.assertRaises(ecovacs.EcoVacsError):
            ecovacs.verify_device('you@example.com', 'secret', ' ', 'US')


class VerificationRetryTests(unittest.TestCase):
    def test_dns_errors_are_retried_until_success(self):
        class ClientConnectorDNSError(OSError):
            pass

        attempts = []

        def flaky(coro):
            attempts.append(1)
            coro.close()
            if len(attempts) < 3:
                raise ClientConnectorDNSError('name resolution failed')
            return None

        with patch('ecovacs._run_once', side_effect=flaky), patch('ecovacs.time.sleep'):
            ecovacs.request_verification('you@example.com', 'secret', 'US')
        self.assertEqual(len(attempts), 3)

    def test_each_retry_gets_a_fresh_coroutine(self):
        class ClientConnectorDNSError(OSError):
            pass

        seen = []

        def flaky(coro):
            seen.append(coro)
            coro.close()
            if len(seen) < 3:
                raise ClientConnectorDNSError('dns')

        with patch('ecovacs._run_once', side_effect=flaky), patch('ecovacs.time.sleep'):
            ecovacs.request_verification('you@example.com', 'secret', 'US')
        self.assertEqual(len(seen), 3)
        self.assertEqual(len({id(coro) for coro in seen}), 3)

    def test_dns_errors_eventually_report_network_not_credentials(self):
        class ClientConnectorDNSError(OSError):
            pass

        def dns_down(coro):
            coro.close()
            raise ClientConnectorDNSError('dns')

        with patch('ecovacs._run_once', side_effect=dns_down), patch('ecovacs.time.sleep'):
            with self.assertRaises(ecovacs.EcoVacsError) as caught:
                ecovacs.request_verification('you@example.com', 'secret', 'US')
        self.assertIn('network/DNS', str(caught.exception))

    def test_ecovacs_rejections_are_not_retried(self):
        class AuthenticationError(Exception):
            pass

        attempts = []

        def rejected(coro):
            attempts.append(1)
            coro.close()
            raise AuthenticationError('failure code 0003')

        with patch('ecovacs._run_once', side_effect=rejected):
            with self.assertRaises(ecovacs.EcoVacsError) as caught:
                ecovacs.request_verification('you@example.com', 'secret', 'US')
        self.assertEqual(len(attempts), 1)
        self.assertIn('could not complete', str(caught.exception))

    def test_invalid_code_is_not_retried(self):
        class InvalidVerificationCodeError(Exception):
            pass

        attempts = []

        def bad_code(coro):
            attempts.append(1)
            coro.close()
            raise InvalidVerificationCodeError('1012')

        with patch('ecovacs._run_once', side_effect=bad_code):
            with self.assertRaises(ecovacs.EcoVacsError) as caught:
                ecovacs.verify_device('you@example.com', 'secret', '000000', 'US')
        self.assertEqual(len(attempts), 1)
        self.assertIn('not accepted', str(caught.exception))


    def test_blank_country_defaults_to_us(self):
        # Regression: a saved blank country used to build the host
        # "gl--api.ecovacs.com" (no country segment), surfacing as a
        # ClientConnectorDNSError on every verification request.
        seen = {}

        class DeviceVerificationRequiredError(Exception):
            pass

        class FakeAuthenticator:
            def __init__(self, rest, email, password_hash):
                pass

            async def authenticate(self):
                raise DeviceVerificationRequiredError('1013')

            async def request_device_verification_code(self):
                pass

        class FakeSession:
            async def close(self):
                pass

        def fake_create_rest_config(session, *, device_id, alpha_2_country):
            seen['country'] = alpha_2_country
            seen['device_id'] = device_id
            return object()

        fake_imports = (types.SimpleNamespace(ClientSession=lambda: FakeSession()),
                        object, FakeAuthenticator, fake_create_rest_config, object, object, object,
                        lambda text: 'hash')
        with patch('ecovacs._imports', return_value=fake_imports):
            ecovacs.request_verification('you@example.com', 'secret', '')
        self.assertEqual(seen['country'], 'US')
        self.assertEqual(seen['device_id'], ecovacs.stable_device_id('you@example.com', 'US'))


class Login2PatchTests(unittest.TestCase):
    """The login2 risk-verification patch on a fake _AuthClient."""

    def setUp(self):
        from unittest.mock import AsyncMock, Mock

        class AuthenticationError(Exception):
            pass

        class DeviceVerificationRequiredError(Exception):
            pass

        class InvalidAuthenticationError(Exception):
            pass

        class _AuthClient:
            def _AuthClient__encrypt_account(self, value):
                pass

            def _AuthClient__sign(self, *args):
                pass

            def _AuthClient__request_metadata(self):
                pass

            def _AuthClient__do_auth_response(self, *args):
                pass

            def _AuthClient__expect_dict(self, *args):
                pass

            def _AuthClient__call_private_api(self, *args):
                pass

            def _AuthClient__complete_login(self, *args):
                pass

            async def login(self):
                pass

            async def request_device_verification_code(self):
                pass

            async def verify_device(self, code):
                pass

        auth_module = types.ModuleType('deebot_client.authentication')
        auth_module._AuthClient = _AuthClient
        const_module = types.ModuleType('deebot_client.const')
        const_module.COUNTRY_CHINA = 'CN'
        exceptions_module = types.ModuleType('deebot_client.exceptions')
        exceptions_module.AuthenticationError = AuthenticationError
        exceptions_module.DeviceVerificationRequiredError = DeviceVerificationRequiredError
        exceptions_module.InvalidAuthenticationError = InvalidAuthenticationError
        self.modules = {'deebot_client.authentication': auth_module,
                        'deebot_client.const': const_module,
                        'deebot_client.exceptions': exceptions_module}
        self.client = types.SimpleNamespace(
            _account_id='you@example.com',
            _config=types.SimpleNamespace(country='us', login_url='https://example.test/'),
            _meta={'country': 'us', 'lang': 'EN', 'deviceId': 'device-id',
                   'appCode': 'global_e', 'appVersion': '3.14.0',
                   'channel': 'google_play', 'deviceType': '1'})
        self.client._AuthClient__encrypt_account = AsyncMock(
            side_effect=lambda value: f'encrypted:{value}')
        self.client._AuthClient__sign = Mock(side_effect=lambda params, *_: params)
        self.client._AuthClient__request_metadata = Mock(return_value={'timestamp': '1'})
        self.client._AuthClient__do_auth_response = AsyncMock()
        self.client._AuthClient__expect_dict = Mock(side_effect=lambda response, _: response)
        self.client._AuthClient__call_private_api = AsyncMock()
        self.client._AuthClient__complete_login = AsyncMock(return_value='credentials')
        self.original_login = self.client.login = AsyncMock(return_value='old')
        self.original_request = self.client.request_device_verification_code = AsyncMock()
        self.original_verify = self.client.verify_device = AsyncMock(return_value='old')

    def install(self):
        with patch.dict(sys.modules, self.modules):
            return ecovacs._install_login2(types.SimpleNamespace(_auth_client=self.client), 'secret')

    def test_high_risk_then_request_then_verify(self):
        self.client._AuthClient__do_auth_response.side_effect = [
            {'loginResult': 'HIGH_RISK', 'riskTicket': 'ticket', 'loginRiskScene': 'NEW_DEVICE'},
            {'uid': 'user', 'accessToken': 'token'}]
        self.client._AuthClient__call_private_api.return_value = {'verifyId': 'verify-id'}
        state = self.install()
        with self.assertRaises(self.modules['deebot_client.exceptions'].DeviceVerificationRequiredError):
            asyncio.run(self.client.login())
        self.assertEqual(state['ticket'], 'ticket')
        asyncio.run(self.client.request_device_verification_code())
        self.client._AuthClient__call_private_api.assert_awaited_once_with(
            'user/sendEmailVerifyCode',
            {'encryptEmail': 'encrypted:you@example.com', 'verifyType': 'EMAIL_LOGIN_RISK_CHECK',
             'supportChar': 'N', 'isForce': 'N'})
        self.assertEqual(state['verify_id'], 'verify-id')
        result = asyncio.run(self.client.verify_device(' 123456 '))
        self.assertEqual(result, 'credentials')
        last_call = self.client._AuthClient__do_auth_response.await_args_list[-1]
        self.assertIn('loginByRiskVerify', last_call.args[0])
        self.assertEqual(last_call.args[1]['verifyCode'], '123456')
        self.assertEqual(last_call.args[1]['riskTicket'], 'ticket')
        self.assertEqual(last_call.args[1]['verifyId'], 'verify-id')
        self.assertIsNone(state['ticket'])

    def test_login2_success(self):
        self.client._AuthClient__do_auth_response.return_value = {
            'loginResult': 'SUCCESS', 'uid': 'user', 'accessToken': 'token'}
        self.install()
        self.assertEqual(asyncio.run(self.client.login()), 'credentials')
        self.client._AuthClient__complete_login.assert_awaited_once()

    def test_login2_rejected(self):
        self.client._AuthClient__do_auth_response.return_value = {'loginResult': 'FAIL'}
        self.install()
        with self.assertRaises(self.modules['deebot_client.exceptions'].InvalidAuthenticationError):
            asyncio.run(self.client.login())

    def test_missing_verify_id_is_an_error(self):
        self.client._AuthClient__do_auth_response.return_value = {
            'loginResult': 'HIGH_RISK', 'riskTicket': 'ticket'}
        self.client._AuthClient__call_private_api.return_value = {}
        self.install()
        with self.assertRaises(self.modules['deebot_client.exceptions'].DeviceVerificationRequiredError):
            asyncio.run(self.client.login())
        with self.assertRaises(self.modules['deebot_client.exceptions'].AuthenticationError):
            asyncio.run(self.client.request_device_verification_code())

    def test_without_ticket_the_library_flow_is_kept(self):
        self.install()
        asyncio.run(self.client.request_device_verification_code())
        asyncio.run(self.client.verify_device('1234'))
        self.original_request.assert_awaited_once()
        self.original_verify.assert_awaited_once_with('1234')

    def test_not_installed_for_china(self):
        self.client._config.country = 'CN'
        self.assertIsNone(self.install())
        self.assertIs(self.client.login, self.original_login)


class PendingVerificationTests(unittest.TestCase):
    def setUp(self):
        patch.dict(ecovacs.PENDING_VERIFICATIONS, {}, clear=True).start()
        self.addCleanup(patch.stopall)

    def _authenticator_for(self, authenticator, state):
        class FakeSession:
            async def close(self):
                pass

        from unittest.mock import AsyncMock
        return AsyncMock(return_value=(FakeSession(), authenticator, state))

    def test_request_stores_pending_risk_state(self):
        class DeviceVerificationRequiredError(Exception):
            pass

        state = {'ticket': None, 'verify_id': None}

        class FakeAuthenticator:
            async def authenticate(self):
                raise DeviceVerificationRequiredError('HIGH_RISK')

            async def request_device_verification_code(self):
                state['ticket'] = 'ticket'
                state['verify_id'] = 'verify-id'

        with patch('ecovacs._authenticator_for', self._authenticator_for(FakeAuthenticator(), state)):
            asyncio.run(ecovacs._request_verification_async('you@example.com', 'secret', 'US'))
        pending = ecovacs._get_pending(ecovacs._pending_key('you@example.com', 'secret', 'US'))
        self.assertEqual(pending, {'ticket': 'ticket', 'verify_id': 'verify-id'})

    def test_verify_uses_pending_state_and_clears_it(self):
        seen = {}
        state = {'ticket': None, 'verify_id': None}

        class FakeAuthenticator:
            async def authenticate(self):
                seen['authenticated'] = True

            async def verify_device(self, code):
                seen['code'] = code
                seen['state'] = dict(state)

        ecovacs._store_pending(ecovacs._pending_key('you@example.com', 'secret', 'US'),
                               {'ticket': 'ticket', 'verify_id': 'verify-id'})
        with patch('ecovacs._authenticator_for', self._authenticator_for(FakeAuthenticator(), state)):
            asyncio.run(ecovacs._verify_device_async('you@example.com', 'secret', '123456', 'US'))
        self.assertNotIn('authenticated', seen)
        self.assertEqual(seen['code'], '123456')
        self.assertEqual(seen['state'], {'ticket': 'ticket', 'verify_id': 'verify-id'})
        self.assertIsNone(ecovacs._get_pending(ecovacs._pending_key('you@example.com', 'secret', 'US')))

    def test_verify_without_pending_asks_for_a_code_first(self):
        class DeviceVerificationRequiredError(Exception):
            pass

        class FakeAuthenticator:
            async def authenticate(self):
                raise DeviceVerificationRequiredError('HIGH_RISK')

        with patch('ecovacs._authenticator_for',
                   self._authenticator_for(FakeAuthenticator(), {'ticket': None, 'verify_id': None})):
            with self.assertRaises(ecovacs.EcoVacsError) as caught:
                asyncio.run(ecovacs._verify_device_async('you@example.com', 'secret', '123456', 'US'))
        self.assertIn('Request a verification code first', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
