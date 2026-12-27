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
    'unifi_protect_sensors': ('UniFi Protect Sensors', 'Infrastructure', ['key']),
    'apcups': ('APC UPS', 'Infrastructure', []),
    'emporia_vue': ('Emporia Vue', 'Infrastructure', ['email', 'password']),
    'emporia_evse': ('Emporia EV Charger', 'Infrastructure', ['email', 'password']),
    'ecovacs': ('EcoVacs T90 Pro Omni', 'Infrastructure', ['email', 'password']),
    'unraid': ('Unraid Host', 'Infrastructure', []),
}


# Emporia integrations sign in with an account instead of a service address.
EMPORIA = ('emporia_vue', 'emporia_evse')
# EcoVacs likewise signs in to a cloud account and keeps a persistent MQTT
# session; it is handled by ecovacs.py rather than a service URL.
ECOVACS = ('ecovacs',)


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
        try:
            self.url = urlsplit(config['url'])
        except ValueError:
            raise ValueError('Service URL is invalid.') from None
        if self.url.scheme not in ('http', 'https'):
            raise ValueError('Service URL must use http or https.')
        try:
            port = self.url.port
        except ValueError:
            raise ValueError('Service URL contains an invalid port.') from None
        if port is not None and not 1 <= port <= 65535:
            raise ValueError('Service URL port must be between 1 and 65535.')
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
            except (ConnectionError, http.client.HTTPException):
                # A stale reused connection may fail before a usable response
                # arrives. Retry it once (HTTPException covers BadStatusLine
                # and IncompleteRead) only for idempotent GETs.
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
            # http.client.HTTPResponse.getheaders() takes no argument and returns
            # (name, value) pairs for every header; filter for Set-Cookie.
            try:
                header_pairs = response.getheaders()
            except Exception:
                header_pairs = None
            if isinstance(header_pairs, (list, tuple)):
                cookies = [value for name, value in header_pairs
                           if isinstance(name, str) and name.lower() == 'set-cookie' and value]
            else:
                cookie = response.getheader('Set-Cookie')
                cookies = [cookie] if cookie else []
            pairs = [cookie.split(';', 1)[0] for cookie in cookies if cookie]
            if pairs:
                self.cookie = '; '.join(pairs)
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
            total = 0
            for _ in range(100):
                header = b''
                while len(header) < 2:
                    part = stream.read(2 - len(header))
                    if not part:
                        raise ValueError('apcupsd closed the connection before sending a complete status header.')
                    header += part
                total += len(header)
                if total > 65_536:
                    raise ValueError('apcupsd status exceeds the size limit.')
                size = struct.unpack('!H', header)[0]
                if not size:
                    break
                if total + size > 65_536:
                    raise ValueError('apcupsd status exceeds the size limit.')
                data = b''
                while len(data) < size:
                    part = stream.read(size - len(data))
                    if not part:
                        raise ValueError('apcupsd closed the connection before sending a complete status frame.')
                    data += part
                total += len(data)
                chunks.append(data)
    fields = dict(re.findall(r'^\s*(\w+)\s*:\s*(.*?)\s*$', b''.join(chunks).decode().replace('\r', '').replace('\x00', ''), re.M))
    if 'STATUS' not in fields:
        raise ValueError('apcupsd did not return a UPS status.')
    return fields
