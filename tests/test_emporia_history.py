"""Emporia history viewer data tests with mocked cloud responses."""
import unittest
from unittest.mock import patch

import emporia
import emporia_history

DEVICES = {'devices': [
    {'device_type': 'MONITOR', 'device_id': 'VUE2SERIAL', 'device_gid': 111, 'display_name': 'Main panel'},
    {'device_type': 'EV_CHARGER', 'device_id': 'EVSE0001', 'device_gid': 222, 'display_name': 'Garage'},
]}


class HistoryTests(unittest.TestCase):
    def test_vue_history_queries_queryable_circuits_and_normalizes_points(self):
        channels = [{'device_gid': 111, 'channels': [
            {'channel_id': 'Mains', 'display_name': 'Main'},
            {'channel_id': 'Mains_A', 'display_name': 'Leg A'},
            {'channel_id': 'Branch_1', 'display_name': 'Kitchen'},
            {'channel_id': 'Nested', 'parent_channel_id': 'Branch_1'},
        ]}]
        usage = {'energy_resolution': 'HOURS', 'success': [
            {'device_id': 'VUE2SERIAL', 'circuit_id': 'Leg A', 'circuit_name': 'Leg A',
             'usages': [{'interval': {'start': '2026-12-04T00:00:00Z', 'end': '2026-12-04T01:00:00Z'},
                         'energy_kwhs': 0.5, 'partial': False}]},
            {'device_id': 'VUE2SERIAL', 'circuit_id': 'Kitchen', 'circuit_name': 'Kitchen',
             'usages': [{'interval': {'start': '2026-12-04T00:00:00Z', 'end': '2026-12-04T01:00:00Z'},
                         'energy_kwhs': 0.25, 'partial': True}]},
        ], 'error': []}
        seen = {}

        def respond(path, params=None, **_kwargs):
            seen[path] = params
            return {'/v1/customers/devices': DEVICES,
                    '/v1/customers/devices/channels': channels,
                    '/v1/devices/energy-monitors/circuits/usages/energy': usage}[path]

        with patch('emporia.request', side_effect=respond):
            payload = emporia_history.history([{'email': 'vue-history@example.com', 'password': 'secret'}],
                                              'emporia_vue', '', 'HOURS', '2026-12-04T00:00:00Z', '2026-12-04T01:00:00Z')
        self.assertEqual([device['device_id'] for device in payload['devices']], ['VUE2SERIAL'])
        self.assertNotIn('_record', payload['devices'][0])
        # The combined Mains channel and nested channels are not queryable.
        self.assertEqual(seen['/v1/devices/energy-monitors/circuits/usages/energy']['circuit_ids'], 'Mains_A,Branch_1')
        self.assertEqual(len(payload['series']), 2)
        self.assertEqual({series['name'] for series in payload['series']}, {'Leg A', 'Kitchen'})
        point = payload['series'][0]['points'][0]
        self.assertEqual(point['start'], '2026-12-04T00:00:00Z')
        self.assertIn(point['kwh'], (0.5, 0.25))

    def test_evse_history_skips_circuits(self):
        usage = {'energy_resolution': 'DAYS', 'success': [
            {'device_id': 'EVSE0001',
             'usages': [{'interval': {'start': '2026-12-04T00:00:00Z', 'end': '2026-12-05T00:00:00Z'},
                         'energy_kwhs': 12.5, 'partial': False}]},
        ], 'error': []}
        seen = {}

        def respond(path, params=None, **_kwargs):
            seen[path] = params
            return {'/v1/customers/devices': DEVICES, '/v1/devices/evses/usages/energy': usage}[path]

        with patch('emporia.request', side_effect=respond):
            payload = emporia_history.history([{'email': 'evse-history@example.com', 'password': 'secret'}],
                                              'emporia_evse', '', 'DAYS', '2026-12-04T00:00:00Z', '2026-12-05T00:00:00Z')
        self.assertNotIn('circuit_ids', seen['/v1/devices/evses/usages/energy'])
        self.assertEqual(len(payload['series']), 1)
        self.assertEqual(payload['series'][0]['name'], 'Charging')
        self.assertEqual(payload['series'][0]['points'][0]['kwh'], 12.5)

    def test_history_surfaces_cloud_errors(self):
        with patch('emporia.request', side_effect=emporia.EmporiaError('Emporia rejected the account email or password.')):
            with self.assertRaisesRegex(emporia_history.EmporiaHistoryError, 'rejected'):
                emporia_history.history([{'email': 'bad@example.com', 'password': 'secret'}],
                                        'emporia_vue', '', 'HOURS', 'start', 'end')
        with self.assertRaises(emporia_history.EmporiaHistoryError):
            emporia_history.history([{'email': 'x@example.com', 'password': 'secret'}], 'not_a_kind', '', 'HOURS', 's', 'e')
        with self.assertRaises(emporia_history.EmporiaHistoryError):
            emporia_history.history([{'email': 'x@example.com', 'password': 'secret'}], 'emporia_vue', '', 'NOPE', 's', 'e')