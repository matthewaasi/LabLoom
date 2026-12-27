"""Real deebot-client tests for the outlineVer "2" map fix.

Skipped when deebot-client is not installed (local Python 3.12 cannot
install 18.x, which needs >= 3.14). In CI and the Docker image the
package is present, so these run against the actual library.
"""
import importlib.util
import unittest

import ecovacs

REAL = importlib.util.find_spec('deebot_client') is not None


@unittest.skipUnless(REAL, 'deebot-client not installed')
class RealOutlineFixTests(unittest.TestCase):
    def setUp(self):
        ecovacs._MAP_OUTLINE_PATCHED = False

    def _handle(self, cls, version):
        from deebot_client.message import HandlingState

        class Bus:
            def __init__(self):
                self.events = []

            def notify(self, event):
                self.events.append(event)

        bus = Bus()
        result = cls._handle_body_data_dict(bus, {'mid': '123', 'info': 'INFO', 'outlineVer': version})
        return result, bus, HandlingState

    def test_unpatched_handler_rejects_2_then_patch_accepts_it(self):
        from deebot_client.messages.json.map import OnMapInfoV2

        # Fresh interpreter state in CI: the installed library is unpatched.
        # If a previous test already applied the fix, re-assert only the
        # patched behaviour below.
        result, bus, state = self._handle(OnMapInfoV2, '2')
        if result.state is state.SUCCESS:
            self.assertEqual(len(bus.events), 1)
            return
        self.assertIsNot(result.state, state.SUCCESS)
        self.assertEqual(bus.events, [])

        self.assertTrue(ecovacs.apply_map_outline_fix())
        result, bus, state = self._handle(OnMapInfoV2, '2')
        self.assertEqual(result.state, state.SUCCESS)
        self.assertEqual([(event.map_id, event.info) for event in bus.events], [('123', 'INFO')])

    def test_patch_preserves_0_1_3_behaviour(self):
        from deebot_client.messages.json.map import OnMapInfoV2

        self.assertTrue(ecovacs.apply_map_outline_fix())
        # "0" is success but publishes no event (non-active map, upstream
        # behaviour); "3"/"5" are unsupported and publish no event either.
        for version, expect_event, expect_success in (('0', False, True), ('1', True, True),
                                                      ('2', True, True), ('3', False, False), ('5', False, False)):
            result, bus, state = self._handle(OnMapInfoV2, version)
            if expect_success:
                self.assertEqual(result.state, state.SUCCESS, version)
            else:
                self.assertNotEqual(result.state, state.SUCCESS, version)
            self.assertEqual(len(bus.events), 1 if expect_event else 0, version)

    def test_getMapInfoV2_command_inherits_the_fix(self):
        from deebot_client.commands.json.map import GetMapInfoV2

        self.assertTrue(ecovacs.apply_map_outline_fix())
        result, bus, state = self._handle(GetMapInfoV2, '2')
        self.assertEqual(result.state, state.SUCCESS)
        self.assertEqual(len(bus.events), 1)

    def test_imports_applies_the_fix(self):
        ecovacs._MAP_OUTLINE_PATCHED = False
        ecovacs._imports()
        self.assertTrue(ecovacs._MAP_OUTLINE_PATCHED)


if __name__ == '__main__':
    unittest.main()
