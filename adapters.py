"""Read-only service integrations."""
import http.client
from functools import lru_cache
import json
import re
import socket
import ssl
import struct
from urllib.parse import urlsplit

CATALOG = {
    'radarr': ('Radarr', 'Downloads', ['key']),
    'sonarr': ('Sonarr', 'Downloads', ['key']),
    'lidarr': ('Lidarr', 'Downloads', ['key']),
    'sabnzbd': ('SABnzbd', 'Downloads', ['key']),
    'slskd': ('slskd', 'Downloads', ['key']),
    'qbittorrent': ('qBittorrent', 'Downloads', ['username', 'password']),
    'deluge': ('Deluge', 'Downloads', ['password']),
    'jellyfin': ('Jellyfin', 'Media', ['key']),
    'plex': ('Plex', 'Media', ['key']),
    'seerr': ('Seerr', 'Media', ['key']),
    'audiobookshelf': ('Audiobookshelf', 'Media', ['key']),
    'immich': ('Immich', 'Media', ['key']),
    'unifi': ('UniFi WAN', 'Infrastructure', ['key', 'site_id', 'device_id']),
    'apcups': ('APC UPS', 'Infrastructure', []),
    'emporia_vue': ('Emporia Vue', 'Infrastructure', ['email', 'password']),
    'emporia_evse': ('Emporia EV Charger', 'Infrastructure', ['email', 'password']),
    'unraid': ('Unraid Host', 'Infrastructure', []),
}


# Emporia integrations sign in with an account instead of a service address.
EMPORIA = ('emporia_vue', 'emporia_evse')


def traffic(value):
    return f'{float(value) * 8 / 1_000_000:,.2f} Mbps'


class ServiceError(ValueError):
    """An HTTP-level failure that keeps the response status for callers that branch on it."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@lru_cache(maxsize=2)
def tls_context(unverified):
    context = ssl.create_default_context()
    if unverified:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


class Client:
    def __init__(self, config):
        self.url = urlsplit(config['url'])
        self.cookie = ''
        self.unverified = bool(config.get('allow_self_signed'))
        self.connection = None

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def connect(self, timeout):
        if self.connection is None:
            if self.url.scheme == 'https':
                self.connection = http.client.HTTPSConnection(self.url.hostname, self.url.port, timeout=timeout,
                                                              context=tls_context(self.unverified))
            else:
                self.connection = http.client.HTTPConnection(self.url.hostname, self.url.port, timeout=timeout)
        self.connection.timeout = timeout
        if self.connection.sock is not None:
            self.connection.sock.settimeout(timeout)
        return self.connection

    def request(self, path, *, headers=None, body=None, method='GET', raw=False, status_only=False,
                limit=8_000_000, timeout=None):
        headers = dict(headers or {})
        if self.cookie:
            headers['Cookie'] = self.cookie
        wait = 5 if timeout is None else timeout
        target = self.url.path.rstrip('/') + path or '/'
        reused = self.connection is not None
        try:
            try:
                connection = self.connect(wait)
                connection.request(method, target, body, headers)
                response = connection.getresponse()
            except (ConnectionError, http.client.RemoteDisconnected):
                if not reused or method != 'GET':
                    raise
                self.close()
                connection = self.connect(wait)
                connection.request(method, target, body, headers)
                response = connection.getresponse()
            if status_only:
                self.close()
                return response.status
            if response.status in (401, 403):
                raise ServiceError(response.status, 'The service rejected the credentials or denied access.')
            if response.status >= 300:
                raise ServiceError(response.status, f'The service returned HTTP {response.status}. Check its base URL and API permissions.')
            cookie = response.getheader('Set-Cookie')
            if cookie:
                self.cookie = cookie.split(';', 1)[0]
            data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError('The service response exceeds the size limit.')
            return data if raw else json.loads(data)
        except (ValueError, OSError, http.client.HTTPException):
            self.close()
            raise


def apcups(url):
    address = urlsplit(url)
    with socket.create_connection((address.hostname, address.port or 3551), timeout=5) as connection:
        with connection.makefile('rb') as stream:
            connection.sendall(b'\x00\x06status')
            chunks = []
            for _ in range(100):
                size = struct.unpack('!H', stream.read(2))[0]
                if not size:
                    break
                chunks.append(stream.read(size))
    fields = dict(re.findall(r'^\s*(\w+)\s*:\s*(.*?)\s*$', b''.join(chunks).decode().replace('\r', '').replace('\x00', ''), re.M))
    if 'STATUS' not in fields:
        raise ValueError('apcupsd did not return a UPS status.')
    return fields
