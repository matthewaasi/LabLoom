"""Regression coverage for credentials, polling isolation and history integrity."""
from datetime import datetime, timezone
import json
import os
from queue import Queue
import unittest
from unittest.mock import patch, Mock

import adapters
import emporia
import history
import metrics
import server


class CredentialTests(unittest.TestCase):
    def test_secret_reuse_requires_same_destination(self):
        original = server.clean(dict(kind='unifi', url='https://gateway/app', key='key123',
                                     local_username='reader', local_password='private'))
        for url in ('http://gateway/app', 'https://other/app', 'https://gateway:444/app', 'https://gateway/b'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                server.clean(dict(kind='unifi', url=url, key='replacement'), original)
        with self.assertRaises(ValueError):
            server.clean(dict(kind='unifi', url=original['url'], allow_self_signed=True), original)
        self.assertEqual(server.clean(dict(kind='unifi', url=original['url']), original)['key'], 'key123')

    def test_card_and_notes_redact_credentials(self):
        record = server.clean(dict(kind='emporia_vue', email='user@example.com', password='private'))
        self.assertNotIn('email', server.service_view(record))
        with patch.object(server, 'collect_metrics', side_effect=ValueError('invalid header private')):
            self.assertNotIn('private', json.dumps(server.snapshot(record)))
        with patch.object(server, 'collect_metrics', return_value=({}, {}, {'Power': 'bad private'})):
            self.assertNotIn('private', json.dumps(server.snapshot(record)))
        with self.assertRaises(ValueError):
            server.clean(dict(kind='plex', url='http://media', key='private\nheader'))

    def test_failed_password_change_keeps_previous_session(self):
        with patch.dict(emporia.TOKENS, {}, clear=True), patch.object(emporia, '_cognito') as login:
            login.side_effect = [{'IdToken': 'good'}, emporia.EmporiaError('denied')]
            good = emporia.tokens('a', 'good')
            with self.assertRaises(emporia.EmporiaError):
                emporia.tokens('a', 'wrong')
            self.assertIs(emporia.tokens('a', 'good'), good)
            self.assertEqual(login.call_count, 2)


class CollectionTests(unittest.TestCase):
    def test_scheduler_has_no_database_dependency(self):
        with patch.object(server, 'STATE', {'services': []}), patch.object(history, 'prune') as prune:
            server.schedule()
            prune.assert_not_called()

    def test_in_flight_edit_cannot_publish_or_enqueue(self):
        original = {'kind': 'emporia_vue', 'id': 'one'}
        services = [original]

        def finish(record, raw, runtime):
            services[0] = record.copy()
            raw.update(power=20)
            return {'status': 'online'}

        with patch.object(server, 'STATE', {'services': services}), patch.object(server, 'CACHE', {}), \
                patch.object(server, 'POLL_STATE', {}), patch.object(server, 'WRITES', Queue()), \
                patch.object(history, 'enabled', return_value=True), patch.object(server, 'snapshot', finish):
            server.collect(original)
            self.assertEqual(server.CACHE, {})
            self.assertTrue(server.WRITES.empty())

    def test_hidden_power_still_records_duplicate_labels_and_combined_mains(self):
        responses = [{'devices': [{'device_type': 'MONITOR', 'device_id': 'dev', 'device_gid': 1}]},
                     {'monitors': []}, {'device_usages': [{'device_gid': 1, 'channel_usages': [
                         {'channel_id': 'Mains_A', 'usage': .0001}, {'channel_id': 'Mains', 'usage': .0004},
                         {'channel_id': '1', 'name': 'Office', 'usage': .0001},
                         {'channel_id': '2', 'name': 'Office', 'usage': .0002}]}]}]
        raw = {}
        with patch.object(emporia, 'request', side_effect=responses):
            display, _, _ = metrics.collect_metrics(dict(kind='emporia_vue', url='', metrics=['connection']), raw)
        self.assertEqual(list(display), ['Monitor connection'])
        self.assertEqual(raw, {'device': 'dev', 'power': 1440, 'branch:1': 360, 'branch:2': 720,
                               'labels': {'branch:1': 'Office', 'branch:2': 'Office'}})

    def test_poll_reuses_summary_but_refreshes_live_data(self):
        config = dict(kind='qbittorrent', url='http://host', metrics=['down', 'space'])
        runtime = {}
        replies = [{}, {'full_update': True, 'server_state': {'free_space_on_disk': 512},
                        'torrents': {'a': {'state': 'downloading'}}}, {}, []]
        with patch.object(adapters.Client, 'request', side_effect=replies) as get:
            first = metrics.collect_metrics(config, runtime=runtime)[0]
            second = metrics.collect_metrics(config, runtime=runtime)[0]
        self.assertEqual(first['Active downloads'], 1)
        self.assertEqual(second['Active downloads'], 0)
        self.assertEqual(get.call_count, 4)

    def test_client_reuses_socket_and_closes_on_error(self):
        response = Mock(status=200)
        response.getheader.return_value = None
        response.read.return_value = b'{}'
        with patch('adapters.http.client.HTTPConnection') as factory, patch('adapters.ssl.create_default_context') as tls:
            client = adapters.Client({'url': 'http://host'})
            factory.return_value.getresponse.side_effect = [response, response, Mock(status=401)]
            client.request('/one')
            client.request('/two')
            with self.assertRaises(adapters.ServiceError):
                client.request('/three')
            factory.assert_called_once()
            tls.assert_not_called()
            factory.return_value.close.assert_called_once()


class DatabaseTests(unittest.TestCase):
    def test_escaped_dsn(self):
        with patch.dict(os.environ, {'LABLOOM_PG_URL': 'postgresql://a%40b:x%40y+%25@db/test%2Fone'}):
            data = history.settings()
        self.assertEqual((data['user'], data['password'], data['database']), ('a@b', 'x@y+%', 'test/one'))

    def test_retry_after_lost_ack_keeps_capture_identity(self):
        captured = datetime.now(timezone.utc)
        first, second = Mock(), Mock()
        first.run.side_effect = ConnectionResetError()
        with patch.object(history, 'CONNECTION', first), patch.object(history, 'READY', True), \
                patch.object(history, '_driver') as driver, patch.dict(os.environ, {'LABLOOM_PG_HOST': 'db'}):
            driver.return_value.Connection.return_value = second
            history.record('one', 'emporia_vue', {'power': 5}, captured)
        self.assertEqual(first.run.call_args, second.run.call_args)
        self.assertEqual(second.run.call_args.kwargs['captured'], captured)
        self.assertIn('ON CONFLICT', second.run.call_args.args[0])

    def test_device_fallback_and_finished_day_cache(self):
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 2, tzinfo=timezone.utc)
        history.completed_window.cache_clear()
        self.addCleanup(history.completed_window.cache_clear)
        rows = [('branch:1', start, 1, 'Office'), ('branch:2', start, 2, 'Office')]
        with patch.object(history, 'settings', return_value={}), patch.object(history, '_run', side_effect=[[['B']], rows]) as run:
            for _ in range(2):
                data = history.emporia_series('emporia_vue', 'DAYS', start, end, device='A')
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[1]['device'], 'B')
            self.assertEqual(data['device_id'], 'B')
            self.assertEqual(len({entry['name'] for entry in data['series']}), 2)
