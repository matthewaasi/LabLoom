"""End-to-end checks of the real HTTP layer: keep-alive, gzip, ETags, and the auth gate.

These run the actual server on an ephemeral port so the v2.0 transport behavior
(persistent connections, compressed bodies, conditional requests) is verified the
way a browser or Docker health check sees it, not through a mocked handler.
"""
import gzip
import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temp = tempfile.TemporaryDirectory()
        cls._patches = [patch.object(server, 'DATA', Path(cls._temp.name)),
                        patch.dict(os.environ, {'LABLOOM_PG_HOST': '', 'LABLOOM_PG_URL': '',
                                                'LABLOOM_HOST_STATS': cls._temp.name})]
        for patcher in cls._patches:
            patcher.start()
        cls._state = server.STATE
        server.STATE.clear()
        server.STATE.update({'password': None, 'passwordless': False, 'services': [], 'poll_intervals': {}})
        server.SESSIONS.clear()
        server.CACHE.clear()
        server.ATTEMPTS.clear()
        cls.httpd = server.Server(('127.0.0.1', 0), server.Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.httpd.server_address[1]
        for _ in range(100):  # wait for the listener to accept connections
            try:
                with socket.create_connection(('127.0.0.1', cls.port), timeout=1):
                    break
            except OSError:
                time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        server.STATE = cls._state
        for patcher in reversed(cls._patches):
            patcher.stop()
        cls._temp.cleanup()

    def connection(self):
        return http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)

    def request(self, method, path, body=None, headers=None, connection=None):
        conn = connection or self.connection()
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, payload, {'Content-Type': 'application/json'} | (headers or {}))
        response = conn.getresponse()
        data = response.read()
        return response, data, conn

    def exchange(self, request_text):
        """Send one raw request block over a fresh socket and collect the response bytes."""
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as sock:
            sock.settimeout(2)
            sock.sendall(request_text)
            chunks = []
            try:
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            except (socket.timeout, ConnectionError):
                pass
        return b''.join(chunks)

    def test_public_endpoints_and_auth_gate(self):
        # The gate must hold no matter what order earlier tests left STATE in.
        with patch.dict(server.STATE, {'passwordless': False}):
            response, data, conn = self.request('GET', '/healthz')
            self.assertEqual((response.status, json.loads(data)), (200, {'ok': True}))
            conn.close()
            response, data, conn = self.request('GET', '/api/version')
            self.assertEqual((response.status, json.loads(data)), (200, {'version': server.VERSION}))
            conn.close()
            for path in ('/api/dashboard', '/api/config', '/api/settings', '/api/history', '/api/emporia/live'):
                response, _, conn = self.request('GET', path)
                self.assertEqual(response.status, 401, path)
                conn.close()

    def test_setup_passwordless_then_dashboard_and_config(self):
        with patch.dict(server.STATE, {'passwordless': False, 'password': None}):
            conn = self.connection()
            response, _, _ = self.request('POST', '/api/setup', {'passwordless': True}, connection=conn)
            self.assertEqual(response.status, 200)
            response, data, _ = self.request('GET', '/api/dashboard', connection=conn)
            payload = json.loads(data)
            self.assertEqual(response.status, 200)
            self.assertIn('services', payload)
            # The static configuration no longer rides along on every two-second poll.
            self.assertNotIn('catalog', payload)
            self.assertNotIn('metrics', payload)
            self.assertNotIn('options', payload)
            response, data, _ = self.request('GET', '/api/config', connection=conn)
            config = json.loads(data)
            self.assertEqual(response.status, 200)
            self.assertIn('radarr', config['catalog'])
            self.assertIn('jellyfin', config['metrics'])
            self.assertIn('qbittorrent', config['options'])
            conn.close()

    def test_static_assets_serve_with_etag_gzip_and_304(self):
        conn = self.connection()
        response, raw, _ = self.request('GET', '/app.js', connection=conn)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader('Content-Type'), 'text/javascript')
        etag = response.getheader('ETag')
        self.assertTrue(etag and etag.startswith('"'))
        conn.close()
        # Conditional request: the browser cache revalidates with a 304 and no body.
        conn = self.connection()
        response, data, _ = self.request('GET', '/app.js', headers={'If-None-Match': etag}, connection=conn)
        self.assertEqual((response.status, data), (304, b''))
        conn.close()
        # Compressed transfer decompresses to the identical document and is smaller.
        conn = self.connection()
        response, compressed, _ = self.request('GET', '/app.js', headers={'Accept-Encoding': 'gzip'}, connection=conn)
        self.assertEqual(response.getheader('Content-Encoding'), 'gzip')
        self.assertEqual(response.getheader('Vary'), 'Accept-Encoding')
        self.assertEqual(gzip.decompress(compressed), raw)
        self.assertLess(len(compressed), len(raw) // 2)
        conn.close()
        # A client that rejects gzip still gets the plain document.
        conn = self.connection()
        response, plain, _ = self.request('GET', '/app.js', headers={'Accept-Encoding': 'identity'}, connection=conn)
        self.assertEqual(response.getheader('Content-Encoding'), None)
        self.assertEqual(plain, raw)
        conn.close()

    def test_keep_alive_reuses_one_connection(self):
        # The second request asks to close, so the server's FIN proves both were
        # served over the single socket instead of two fresh connections.
        blob = self.exchange(b'GET /healthz HTTP/1.1\r\nHost: labloom\r\n\r\n'
                             b'GET /healthz HTTP/1.1\r\nHost: labloom\r\nConnection: close\r\n\r\n')
        self.assertEqual(blob.count(b' 200 OK'), 2)

    def test_head_request_has_headers_but_no_body(self):
        conn = self.connection()
        conn.request('HEAD', '/healthz')
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(int(response.getheader('Content-Length')), len(b'{"ok": true}'))
        self.assertEqual(response.read(), b'')
        conn.close()

    def test_rejected_post_keeps_connection_healthy(self):
        conn = self.connection()
        # Wrong content type: the server must answer 415 without desynchronizing the connection.
        conn.request('POST', '/api/settings', b'{}', {'Content-Type': 'text/plain'})
        response = conn.getresponse()
        self.assertEqual(response.status, 415)
        response.read()
        # The same connection still serves a well-formed request afterwards.
        conn.request('GET', '/api/version')
        again = conn.getresponse()
        self.assertEqual(again.status, 200)
        again.read()
        conn.close()

    def test_oversized_body_is_rejected(self):
        # A declared length beyond the API limit is refused; the client learns via EOF.
        blob = self.exchange(b'POST /api/settings HTTP/1.1\r\nHost: labloom\r\n'
                             b'Content-Type: application/json\r\nContent-Length: 40000\r\n\r\n')
        self.assertIn(b' 400 ', blob)

    def test_save_move_delete_round_trip(self):
        server.STATE['services'] = []  # start from a clean slate regardless of test order
        conn = self.connection()
        self.request('POST', '/api/setup', {'passwordless': True}, connection=conn)
        self.request('POST', '/api/save', {'kind': 'unraid', 'name': 'Host'}, connection=conn)
        self.request('POST', '/api/save', {'kind': 'radarr', 'name': 'Movies', 'key': 'x',
                                           'url': 'http://127.0.0.1:1'}, connection=conn)
        response, data, _ = self.request('GET', '/api/dashboard', connection=conn)
        services = json.loads(data)['services']
        self.assertEqual([item['name'] for item in services], ['Host', 'Movies'])
        first = services[0]['id']
        self.request('POST', '/api/move', {'id': first, 'direction': 'down'}, connection=conn)
        response, data, _ = self.request('GET', '/api/dashboard', connection=conn)
        self.assertEqual([item['name'] for item in json.loads(data)['services']], ['Movies', 'Host'])
        self.request('POST', '/api/delete', {'id': first}, connection=conn)
        response, data, _ = self.request('GET', '/api/dashboard', connection=conn)
        self.assertEqual([item['name'] for item in json.loads(data)['services']], ['Movies'])
        # Secrets never leave the server, even for authenticated callers.
        self.assertNotIn('key', json.loads(data)['services'][0])
        conn.close()

    def test_test_and_save_cannot_forward_a_stored_key(self):
        old = server.clean(dict(kind='radarr', url='https://original.invalid', key='original-key'))
        with patch.dict(server.STATE, {'passwordless': True, 'services': [old]}), patch.object(server, 'snapshot') as read:
            for action in ('test', 'save'):
                response, data, conn = self.request('POST', '/api/' + action, {
                    'kind': 'radarr', 'id': old['id'], 'url': 'http://different.invalid'})
                conn.close()
                self.assertEqual(response.status, 400)
                self.assertNotIn(b'original-key', data)
            read.assert_not_called()
            self.assertIs(server.STATE['services'][0], old)

    def test_dashboard_does_not_wait_for_database_or_read_unconfigured_host(self):
        with patch.dict(server.STATE, {'passwordless': True, 'services': []}), \
                patch.object(server.history, 'enabled', return_value=True), patch.object(server, 'unraid_numeric') as metrics:
            with server.history.LOCK:
                conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)
                response, data, _ = self.request('GET', '/api/dashboard', connection=conn)
                conn.close()
            metrics.assert_not_called()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(data)['unraid_graphs'], {})

    def test_move_visible_sibling_across_interleaved_sections(self):
        cards = [server.clean(dict(kind='unraid', group=group, name=name))
                 for group, name in [('A', 'one'), ('B', 'two'), ('A', 'three')]]
        with patch.dict(server.STATE, {'passwordless': True, 'services': cards}):
            response, _, conn = self.request('POST', '/api/move', {
                'id': cards[2]['id'], 'direction': 'up', 'adjacent_id': cards[0]['id']})
            conn.close()
            self.assertEqual(response.status, 200)
            self.assertEqual([s['name'] for s in server.STATE['services']], ['three', 'two', 'one'])

    def test_ticker_survives_schedule_raising(self):
        stop = threading.Event()
        calls = []

        def flaky_schedule():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('boom')
            stop.set()

        with patch.object(server, 'schedule', side_effect=flaky_schedule):
            thread = threading.Thread(target=server.ticker, args=(stop,), daemon=True)
            thread.start()
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(len(calls), 2)  # kept ticking after the first failure

    def test_loaded_state_must_be_a_dict_with_typed_keys(self):
        for bad in ([], 'state', 42, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                server.validate_loaded_state(bad)
        with self.assertRaises(ValueError):
            server.validate_loaded_state({'services': 'nope'})
        with self.assertRaises(ValueError):
            server.validate_loaded_state({'poll_intervals': []})
        with self.assertRaises(ValueError):
            server.validate_loaded_state({'password': 'secret'})
        good = server.validate_loaded_state({'services': [], 'poll_intervals': {}, 'password': None, 'passwordless': 1})
        self.assertIs(good['passwordless'], True)

    def test_chunked_post_closes_connection(self):
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as sock:
            sock.settimeout(3)
            sock.sendall(b'POST /api/settings HTTP/1.1\r\nHost: labloom\r\n'
                         b'Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n')
            data = b''
            closed = False
            try:
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        closed = True
                        break
                    data += chunk
            except (socket.timeout, ConnectionError):
                pass
        self.assertIn(b' 400 ', data)
        self.assertTrue(closed, 'chunked POST must close the connection')

    def test_if_none_match_star_weak_and_list_return_304(self):
        conn = self.connection()
        response, _, _ = self.request('GET', '/app.js', connection=conn)
        etag = response.getheader('ETag')
        conn.close()
        for header in ('*', 'W/' + etag, '"stale", ' + etag):
            conn = self.connection()
            response, data, _ = self.request('GET', '/app.js', headers={'If-None-Match': header}, connection=conn)
            conn.close()
            self.assertEqual((response.status, data), (304, b''), header)

    def test_gzip_q_zero_variants_are_rejected(self):
        for header in ('gzip;q=0.0', 'gzip;q=0.00', 'gzip;q=0'):
            conn = self.connection()
            response, plain, _ = self.request('GET', '/app.js', headers={'Accept-Encoding': header}, connection=conn)
            conn.close()
            self.assertIsNone(response.getheader('Content-Encoding'), header)
            self.assertTrue(plain.startswith(b'<!') or plain.startswith(b'const ') or b'function' in plain[:200], header)

    def test_polling_settings_and_history_endpoints_still_work(self):
        conn = self.connection()
        self.request('POST', '/api/setup', {'passwordless': True}, connection=conn)
        response, _, _ = self.request('POST', '/api/settings', {'poll_intervals': {'unraid': 3}}, connection=conn)
        self.assertEqual(response.status, 200)
        response, data, _ = self.request('GET', '/api/settings', connection=conn)
        self.assertEqual(json.loads(data)['poll_intervals'], {'unraid': 3})
        response, _, conn = self.request('GET', '/api/history?id=missing', connection=conn)
        self.assertEqual(response.status, 404)
        response, data, _ = self.request('GET', '/api/emporia/history?kind=nope&start=x&end=y', connection=conn)
        self.assertEqual(response.status, 200)  # errors surface in the payload, like before
        self.assertIn('error', json.loads(data))
        response, data, _ = self.request('GET', '/api/emporia/live?kind=emporia_vue&minutes=abc', connection=conn)
        self.assertEqual(response.status, 200)  # history is unconfigured here; the reason rides the payload
        self.assertIn('error', json.loads(data))
        conn.close()


class SaveAndCleanTests(unittest.TestCase):
    def test_save_is_atomic_and_restricted(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = dict(server.STATE)
            try:
                with patch.object(server, 'DATA', Path(directory)):
                    server.save({'poll_intervals': {'unraid': 3}})
                target = Path(directory) / 'dashboard.json'
                self.assertEqual(json.loads(target.read_text())['poll_intervals'], {'unraid': 3})
                if os.name != 'nt':  # Windows chmod does not enforce Unix permission bits
                    self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(Path(directory).glob('.dashboard-*')), [])
            finally:
                server.STATE.clear()
                server.STATE.update(previous)

    def test_clean_blocks_metadata_literal_ips_but_allows_lan(self):
        for url in ('http://169.254.169.254/latest', 'http://[fd00:ec2::254]/'):
            with self.assertRaises(ValueError, msg=url):
                server.clean(dict(kind='radarr', url=url, key='x'))
        for url in ('http://192.168.1.10:7878', 'http://127.0.0.1:7878'):
            self.assertEqual(server.clean(dict(kind='radarr', url=url, key='x'))['url'], url)


if __name__ == '__main__':
    unittest.main()