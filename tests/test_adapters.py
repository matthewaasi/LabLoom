"""Client tests against a real HTTP server (fake responses hid a getheaders bug)."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from adapters import Client


class _Handler(BaseHTTPRequestHandler):
    seen_cookies = []

    def do_GET(self):
        type(self).seen_cookies.append(self.headers.get('Cookie', ''))
        body = json.dumps({'ok': True}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Set-Cookie', 'session=abc; Path=/')
        self.send_header('Set-Cookie', 'other=def; Path=/')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(('127.0.0.1', 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        _Handler.seen_cookies = []

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_request_returns_json_and_stores_all_cookies(self):
        client = Client({'url': self.url, 'key': 'x'})
        try:
            self.assertEqual(client.request('/ping', timeout=10), {'ok': True})
            self.assertEqual(client.cookie, 'session=abc; other=def')
            self.assertEqual(client.request('/ping', timeout=10), {'ok': True})
            self.assertEqual(_Handler.seen_cookies[-1], 'session=abc; other=def')
        finally:
            client.close()


if __name__ == '__main__':
    unittest.main()
