"""Validate polling preferences, persistence, and authenticated access."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import server


class Request(server.Handler):
    def __init__(self, path, authenticated):
        self.path = path
        self.is_authenticated = authenticated
        self.headers = {}
        self.command = 'GET'

    def authenticated(self):
        return self.is_authenticated

    def respond(self, status, payload, content_type='application/json', headers=None):
        return status, payload, content_type

    def respond_asset(self, asset):
        return 200, asset.body, asset.media


class SettingsTests(unittest.TestCase):
    def test_valid_intervals_and_reset(self):
        self.assertEqual(server.clean_poll_intervals({'slskd': 6, 'unifi': 4}), {'slskd': 6})
        for invalid in (None, {'plex': True}, {'plex': 1}, {'plex': 3601}, {'plex': 2.5}, {'unknown': 20}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                server.clean_poll_intervals(invalid)

        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'DATA', Path(directory)), patch.object(
            server, 'STATE', {'passwordless': True, 'services': [{'id': 'preserve'}]},
        ):
            request = Request('/api/settings', True)
            self.assertEqual(request.do_GET()[1]['defaults']['slskd'], 20)
            request.post('/api/settings', {'poll_intervals': {'slskd': 6}})
            disk = json.loads((Path(directory) / 'dashboard.json').read_text())
            self.assertEqual(disk['poll_intervals'], {'slskd': 6})
            self.assertEqual(disk['services'], [{'id': 'preserve'}])
            request.post('/api/settings', {'poll_intervals': {}})
            self.assertEqual(request.do_GET()[1]['poll_intervals'], {})

    def test_scheduler_uses_override_and_skips_retired_links(self):
        services = [{'id': 'slow', 'kind': 'slskd'}, {'id': 'fast', 'kind': 'unifi'}, {'id': 'link', 'kind': 'link'}]
        cache = {key: {'checked': 100} for key in ('slow', 'fast')}
        with patch.object(server, 'STATE', {'services': services, 'poll_intervals': {'slskd': 30, 'unifi': 5}}), patch.object(
            server, 'CACHE', cache,
        ), patch.object(server, 'CLIENT_SEEN', 101), patch.object(server.time, 'time', return_value=106), patch.object(
            server.WORKERS, 'submit') as submit:
            server.schedule()
            submit.assert_called_once_with(server.collect, services[1])
            self.assertNotIn('link', cache)

    def test_scheduler_pauses_non_emporia_when_no_client_is_open(self):
        services = [{'id': 'slow', 'kind': 'slskd'}, {'id': 'vue', 'kind': 'emporia_vue'},
                    {'id': 'evse', 'kind': 'emporia_evse'}]
        stale = {key: {'checked': 100} for key in ('slow', 'vue', 'evse')}
        with patch.object(server, 'STATE', {'services': services, 'poll_intervals': {}}), patch.object(
            server, 'CACHE', stale,
        ), patch.object(server, 'CLIENT_SEEN', 0.0), patch.object(server.time, 'time', return_value=1000), \
                patch.object(server.WORKERS, 'submit') as submit:
            server.schedule()
            polled = {call.args[1]['id'] for call in submit.call_args_list}
            self.assertEqual(polled, {'vue', 'evse'})  # Emporia samples 24/7; the rest wait for a client
        cache = {key: {'checked': 100} for key in ('slow', 'vue', 'evse')}
        with patch.object(server, 'STATE', {'services': services, 'poll_intervals': {}}), patch.object(
            server, 'CACHE', cache,
        ), patch.object(server, 'CLIENT_SEEN', 999), patch.object(server.time, 'time', return_value=1000), \
                patch.object(server.WORKERS, 'submit') as submit:
            server.schedule()
            polled = {call.args[1]['id'] for call in submit.call_args_list}
            self.assertEqual(polled, {'slow', 'vue', 'evse'})  # a recent dashboard poll resumes everything

    def test_collect_failure_clears_the_running_flag(self):
        # A worker exception must not wedge the integration out of future polling.
        cache = {'svc': {'checked': 1.0, 'running': True}}
        with patch.object(server, 'STATE', {'services': []}), patch.object(server, 'CACHE', cache), \
                patch.object(server.history, 'enabled', side_effect=ValueError('bad port')):
            server.collect({'id': 'svc', 'kind': 'unraid'})
        self.assertNotIn('running', cache['svc'])

    def test_settings_require_access_and_favicon_is_public(self):
        request = Request('/api/settings', False)
        self.assertEqual(request.do_GET()[0], 401)
        self.assertEqual(request.post('/api/settings', {'poll_intervals': {}})[0], 401)
        favicon = Request('/favicon.png', False)
        self.assertEqual(favicon.do_GET(), (200, server.LOGO.read_bytes(), 'image/png'))

    def test_version_is_public_and_matches_release(self):
        request = Request('/api/version', False)
        status, payload, content_type = request.do_GET()
        self.assertEqual(status, 200)
        self.assertEqual(content_type, 'application/json')
        self.assertEqual(payload, {'version': server.VERSION})
        self.assertEqual(server.VERSION, '2.6.8.1')

    def test_unraid_banner_setting_validates_and_persists(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'DATA', Path(directory)), patch.object(
            server, 'STATE', {'passwordless': True, 'services': []},
        ):
            request = Request('/api/settings', True)
            self.assertEqual(request.do_GET()[1]['unraid_banner'],
                             ['cpu', 'ram', 'ram_available', 'video', 'render', 'copy', 'enhance'])
            request.post('/api/settings', {'poll_intervals': {}, 'unraid_banner': ['video', 'cpu']})
            disk = json.loads((Path(directory) / 'dashboard.json').read_text())
            self.assertEqual(disk['unraid_banner'], ['video', 'cpu'])
            self.assertEqual(request.do_GET()[1]['unraid_banner'], ['video', 'cpu'])
            with self.assertRaises(ValueError):
                request.post('/api/settings', {'poll_intervals': {}, 'unraid_banner': ['nope']})
