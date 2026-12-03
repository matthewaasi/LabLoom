"""Read-only service integrations."""
import http.client
import json
import re
import socket
import ssl
import struct
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

CATALOG = {
    'radarr': ('Radarr', 'Downloads', ['key']),
    'sonarr': ('Sonarr', 'Downloads', ['key']),
    'slskd': ('slskd', 'Downloads', ['key']),
    'qbittorrent': ('qBittorrent', 'Downloads', ['username', 'password']),
    'deluge': ('Deluge', 'Downloads', ['password']),
    'jellyfin': ('Jellyfin', 'Media', ['key']),
    'plex': ('Plex', 'Media', ['key']),
    'audiobookshelf': ('Audiobookshelf', 'Media', ['key']),
    'immich': ('Immich', 'Media', ['key']),
    'unifi': ('UniFi WAN', 'Infrastructure', ['key', 'site_id', 'device_id']),
    'apcups': ('APC UPS', 'Infrastructure', []),
    'link': ('Website link', 'Links', []),
}


def traffic(value):
    return f'{float(value) * 8 / 1_000_000:,.2f} Mbps'


class Client:
    def __init__(self, config):
        self.url = urlsplit(config['url'])
        self.cookie = ''
        self.tls = ssl.create_default_context()
        if config.get('allow_self_signed'):
            self.tls.check_hostname = False
            self.tls.verify_mode = ssl.CERT_NONE

    def request(self, path, *, headers=None, body=None, method='GET', raw=False):
        headers = dict(headers or {})
        if self.cookie:
            headers['Cookie'] = self.cookie
        if self.url.scheme == 'https':
            connection = http.client.HTTPSConnection(self.url.hostname, self.url.port, timeout=5, context=self.tls)
        else:
            connection = http.client.HTTPConnection(self.url.hostname, self.url.port, timeout=5)
        try:
            connection.request(method, self.url.path.rstrip('/') + path, body, headers)
            response = connection.getresponse()
            if response.status in (401, 403):
                raise ValueError('The service rejected the credentials or denied access.')
            if response.status >= 300:
                raise ValueError(f'The service returned HTTP {response.status}. Check its base URL and API permissions.')
            cookie = response.getheader('Set-Cookie')
            if cookie:
                self.cookie = cookie.split(';', 1)[0]
            data = response.read(8_000_001)
            if len(data) > 8_000_000:
                raise ValueError('The service response exceeds the size limit.')
            return data if raw else json.loads(data)
        finally:
            connection.close()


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
    return {label: fields[key] for key, label in [('STATUS', 'Power'), ('BCHARGE', 'Battery'), ('LOADPCT', 'Load'), ('TIMELEFT', 'Runtime')] if key in fields}


def poll(config):
    kind = config['kind']
    key = config.get('key', '')
    if kind == 'link':
        return {}
    if kind == 'apcups':
        return apcups(config['url'])
    client = Client(config)
    if kind in ('radarr', 'sonarr'):
        headers = {'X-Api-Key': key}
        queue = client.request('/api/v3/queue?page=1&pageSize=1', headers=headers)
        health = client.request('/api/v3/health', headers=headers)
        return {'Queued': queue['totalRecords'], 'Health notices': len(health)}
    if kind == 'slskd':
        headers = {'X-API-Key': key}
        state = client.request('/api/v0/application', headers=headers)
        connection = state.get('server', {}).get('isConnected')
        return {'Soulseek': ('Connected' if connection else 'Disconnected') if connection is not None else 'Unknown',
                'Download files': transfer_count(client.request('/api/v0/transfers/downloads', headers=headers)),
                'Upload files': transfer_count(client.request('/api/v0/transfers/uploads', headers=headers))}
    if kind == 'qbittorrent':
        origin = f'{client.url.scheme}://{client.url.netloc}'
        headers = {'Content-Type': 'application/x-www-form-urlencoded', 'Referer': origin + '/'}
        if config.get('username') or config.get('password'):
            result = client.request('/api/v2/auth/login', headers=headers, method='POST', raw=True,
                                    body=urlencode({'username': config.get('username', ''), 'password': config.get('password', '')}))
            if result.strip() != b'Ok.':
                raise ValueError('qBittorrent login failed.')
        state = client.request('/api/v2/transfer/info', headers=headers)
        return {'Downloading': traffic(state['dl_info_speed']), 'Uploading': traffic(state['up_info_speed']),
                'Connection': state['connection_status']}
    if kind == 'deluge':
        def rpc(method, params):
            result = client.request('/json', headers={'Content-Type': 'application/json'}, method='POST',
                                    body=json.dumps({'id': 1, 'method': method, 'params': params}))
            if result.get('error'):
                raise ValueError('Deluge returned an RPC error. Check that its WebUI is connected to the daemon.')
            return result['result']
        if not rpc('auth.login', [config.get('password', '')]):
            raise ValueError('Deluge WebUI login failed.')
        result = rpc('web.update_ui', [['state'], {}])
        states = [torrent.get('state') for torrent in result['torrents'].values()]
        return {'Downloading': states.count('Downloading'), 'Seeding': states.count('Seeding'),
                'Torrents': len(states)}
    if kind == 'jellyfin':
        sessions = client.request('/Sessions', headers={'X-Emby-Token': key})
        return {'Playing': sum(bool(item.get('NowPlayingItem')) and not item.get('PlayState', {}).get('IsPaused') for item in sessions),
                'Sessions': len(sessions)}
    if kind == 'plex':
        data = client.request('/status/sessions', headers={'X-Plex-Token': key, 'Accept': 'application/xml'}, raw=True)
        return {'Streams': int(ElementTree.fromstring(data).get('size', '0'))}
    if kind == 'audiobookshelf':
        data = client.request('/api/libraries', headers={'Authorization': f'Bearer {key}'})
        return {'Libraries': len(data['libraries'])}
    if kind == 'immich':
        data = client.request('/api/server/statistics', headers={'x-api-key': key})
        return {'Photos': data['photos'], 'Videos': data['videos'], 'Storage': f"{data['usage'] / 1e9:,.2f} GB"}
    if kind == 'unifi':
        headers = {'X-API-Key': key}
        base = '/proxy/network/integration/v1'
        site_id = config.get('site_id')
        if not site_id:
            sites = client.request(base + '/sites', headers=headers)['data']
            if len(sites) != 1:
                raise ValueError('Enter the UniFi site ID when the console does not return exactly one site.')
            site_id = sites[0]['id']
        device_id = config.get('device_id')
        if not device_id:
            devices = client.request(f'{base}/sites/{site_id}/devices', headers=headers)['data']
            matches = [device for device in devices if 'gateway' in [str(value).lower() for value in device.get('features', [])]
                       or str(device.get('model', '')).upper().startswith('UDM')]
            if len(matches) != 1:
                raise ValueError('Enter the gateway device ID. Automatic detection did not find exactly one gateway.')
            device_id = matches[0]['id']
        data = client.request(f'{base}/sites/{site_id}/devices/{device_id}/statistics/latest', headers=headers)
        uplink = data.get('uplink') or {}
        if uplink.get('rxRateBps') is None or uplink.get('txRateBps') is None:
            raise ValueError('The gateway API did not return uplink throughput.')
        return {'WAN down': traffic(uplink['rxRateBps']), 'WAN up': traffic(uplink['txRateBps']),
                'Gateway sample': data.get('lastHeartbeatAt') or 'Unavailable'}
    raise ValueError('Unknown integration.')


def transfer_count(users):
    return sum(len(directory.get('files', [])) for user in users for directory in user.get('directories', []))
