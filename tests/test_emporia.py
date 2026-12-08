"""Emporia cloud integration tests with mocked Cognito and API responses."""
import base64
import json
import unittest
from time import time
from unittest.mock import patch

import emporia
from metrics import collect_metrics
from server import clean, service_view

DEVICES = {'devices': [
    {'device_type': 'MONITOR', 'device_id': 'VUE2SERIAL', 'device_gid': 111},
    {'device_type': 'EV_CHARGER', 'device_id': 'EVSE0001', 'device_gid': 222},
]}


def respond_from(responses):
    def respond(path, params=None, **_kwargs):
        result = responses[path]
        if isinstance(result, Exception):
            raise result
        return result
    return respond


def collect(kind, responses, **settings):
    config = {'kind': kind, 'url': '', 'email': 'you@example.com', 'password': 'secret', **settings}
    with patch('emporia.request', side_effect=respond_from(responses)):
        values, options, _ = collect_metrics(config)
    return values, options


def id_token(expiry):
    payload = base64.urlsafe_b64encode(json.dumps({'exp': expiry}).encode()).rstrip(b'=').decode()
    return f'header.{payload}.signature'


class ReaderTests(unittest.TestCase):
    def test_vue_reports_power_circuits_and_connection(self):
        metrics, _ = collect('emporia_vue', {
            '/v1/customers/devices': DEVICES,
            '/v1/customers/devices/status': {'monitors': [{'device_id': 'VUE2SERIAL', 'connected': True}]},
            '/AppAPI': {'deviceListUsages': {'devices': [{'deviceGid': 111, 'channelUsages': [
                {'name': 'Main', 'usage': 0.0008},
                {'name': 'HVAC', 'usage': 0.0004},
                {'name': '', 'channelNum': 3, 'usage': 0.00002},
                {'name': 'Dryer', 'usage': None},
            ]}]}},
        })
        self.assertEqual(metrics['Whole-home power'], '2.88 kW')
        self.assertEqual(metrics['Circuit breakdown'], ['HVAC · 1.44 kW', 'Circuit 3 · 72 W'])
        self.assertEqual(metrics['Monitor connection'], 'Online')

    def test_vue_offline_monitor(self):
        metrics, _ = collect('emporia_vue', {
            '/v1/customers/devices': DEVICES,
            '/v1/customers/devices/status': {'monitors': [{'device_id': 'VUE2SERIAL', 'connected': False}]},
            '/v1/customers/devices/usages': emporia.EmporiaError('down'),
            '/AppAPI': ValueError('The request timed out before the service replied.'),
        })
        self.assertEqual(metrics['Monitor connection'], 'Offline')
        self.assertIsNone(metrics['Whole-home power'])

    def test_vue_falls_back_to_v1_and_joins_channel_names(self):
        metrics, _ = collect('emporia_vue', {
            '/v1/customers/devices': DEVICES,
            '/v1/customers/devices/status': {'monitors': [{'device_id': 'VUE2SERIAL', 'connected': True}]},
            '/AppAPI': emporia.EmporiaError('not served for this account'),
            '/v1/customers/devices/usages': {'device_usages': [{'device_gid': 111, 'channel_usages': [
                {'channel_id': 'Mains', 'usage': 0.0005},
                {'channel_id': 'Mains_A', 'usage': 0.0003},
                {'channel_id': 'Branch_1', 'usage': 0.00025},
            ]}]},
            '/v1/customers/devices/channels': [{'device_gid': 111, 'channels': [
                {'display_name': 'Main', 'channel_id': 'Mains'},
                {'display_name': 'Main_A', 'channel_id': 'Mains_A'},
                {'display_name': 'Kitchen', 'channel_id': 'Branch_1'},
            ]}],
        })
        self.assertEqual(metrics['Whole-home power'], '1.80 kW')
        # The split-phase leg must not duplicate whole-home power in the circuit list.
        self.assertEqual(metrics['Circuit breakdown'], ['Kitchen · 900 W'])

    def test_evse_reports_status_rate_session_and_power(self):
        metrics, _ = collect('emporia_evse', {
            '/v1/customers/devices': DEVICES,
            '/v1/customers/devices/status': {'evses': [{'device_id': 'EVSE0001', 'connected': True,
                                                        'charger_status': 'CHARGING', 'charging_rate': 32,
                                                        'max_charging_rate': 48}]},
            '/v1/customers/evse/control': {'session_active': True, 'energy_delivered': 12.5,
                                           'active_charging_minutes': 95, 'cost': 2.1},
            '/AppAPI': {'deviceListUsages': {'devices': [{'deviceGid': 222, 'channelUsages': [
                {'name': 'Main', 'usage': 0.00001}]}]}},
        })
        self.assertEqual(metrics['Charger status'], 'Charging')
        self.assertEqual(metrics['Charge rate'], '32 A of 48 A max')
        self.assertEqual(metrics['Current session'], '12.5 kWh · 1h 35m · $2.10')
        self.assertEqual(metrics['Charging power'], '36 W')

    def test_evse_idle_session(self):
        metrics, _ = collect('emporia_evse', {
            '/v1/customers/devices': DEVICES,
            '/v1/customers/devices/status': {'evses': [{'device_id': 'EVSE0001', 'connected': True,
                                                        'charger_status': 'READY'}]},
            '/v1/customers/evse/control': {'session_active': False},
            '/AppAPI': {'deviceListUsages': {'devices': []}},
        })
        self.assertEqual(metrics['Charger status'], 'Ready')
        self.assertEqual(metrics['Current session'], 'No active session')

    def test_ambiguous_device_requires_serial(self):
        devices = {'devices': DEVICES['devices'] + [{'device_type': 'MONITOR', 'device_id': 'VUE2B', 'device_gid': 333}]}
        with self.assertRaisesRegex(ValueError, 'serial'):
            collect('emporia_vue', {'/v1/customers/devices': devices})
        metrics, _ = collect('emporia_vue', {
            '/v1/customers/devices': devices,
            '/v1/customers/devices/status': {'monitors': [{'device_id': 'VUE2B', 'connected': True}]},
            '/AppAPI': {'deviceListUsages': {'devices': []}},
        }, device_id='VUE2B')
        self.assertEqual(metrics['Monitor connection'], 'Online')


class ConfigTests(unittest.TestCase):
    def test_account_credentials_replace_service_url(self):
        record = clean({'kind': 'emporia_vue', 'email': 'you@example.com', 'password': 'secret'})
        self.assertEqual(record['url'], '')
        with self.assertRaises(ValueError):
            clean({'kind': 'emporia_evse', 'email': 'you@example.com'})
        updated = clean({'kind': 'emporia_vue'}, record)
        self.assertEqual(updated['password'], 'secret')
        self.assertNotIn('password', service_view(updated))


class FakeReply:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    def getheader(self, _name):
        return None

    def read(self, _limit):
        return self.body


class CloudTests(unittest.TestCase):
    def setUp(self):
        emporia.TOKENS.clear()

    def test_tokens_are_cached_refreshed_and_replaced_on_failure(self):
        flows = []

        def cognito(body):
            flows.append(body['AuthFlow'])
            if body['AuthFlow'] == 'REFRESH_TOKEN_AUTH' and len(flows) == 3:
                raise emporia.EmporiaError('expired')
            return {'IdToken': id_token(time() + 3600), 'ExpiresIn': 3600, 'RefreshToken': 'refresh-1'}

        with patch('emporia._cognito', side_effect=cognito):
            emporia.tokens('you@example.com', 'secret')
            emporia.tokens('you@example.com', 'secret')
            self.assertEqual(flows, ['USER_PASSWORD_AUTH'])
            emporia.TOKENS['you@example.com']['expiry'] = time() + 60  # inside the refresh skew
            entry = emporia.tokens('you@example.com', 'secret')
            self.assertEqual(flows, ['USER_PASSWORD_AUTH', 'REFRESH_TOKEN_AUTH'])
            self.assertEqual(entry['refresh_token'], 'refresh-1')
            emporia.TOKENS['you@example.com']['expiry'] = time() + 60
            emporia.tokens('you@example.com', 'secret')
            self.assertEqual(flows, ['USER_PASSWORD_AUTH', 'REFRESH_TOKEN_AUTH', 'REFRESH_TOKEN_AUTH', 'USER_PASSWORD_AUTH'])

    def test_request_retries_once_after_token_rejection(self):
        with patch('emporia._cognito', return_value={'IdToken': id_token(time() + 3600), 'ExpiresIn': 3600}) as sign_in, \
             patch('emporia.http.client.HTTPSConnection') as connection:
            connection.return_value.getresponse.side_effect = [FakeReply(401, b'{}'), FakeReply(200, b'{"ok": true}')]
            result = emporia.request('/v1/customers/devices', email='you@example.com', password='secret')
        self.assertEqual(result, {'ok': True})
        self.assertEqual(sign_in.call_count, 2)

    def test_bad_credentials_surface_a_clear_message(self):
        with patch('emporia._cognito', side_effect=emporia.EmporiaError('Emporia rejected the account email or password.')):
            with self.assertRaisesRegex(ValueError, 'rejected'):
                emporia.request('/v1/customers/devices', email='you@example.com', password='wrong')


if __name__ == '__main__':
    unittest.main()