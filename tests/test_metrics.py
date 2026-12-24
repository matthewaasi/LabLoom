"""Adapter tests covering representative upstream responses and partial failures."""
import unittest
from unittest.mock import patch

from adapters import CATALOG, ServiceError
from metrics import LIST_LIMIT, METRICS, collect_metrics
from server import clean, service_view


def request_from(responses):
    def request(_self, path, **_kwargs):
        result = responses[path.split('?', 1)[0]]
        if isinstance(result, Exception):
            raise result
        return result
    return request


def collect(kind, responses, **settings):
    config = {'kind': kind, 'url': 'http://lab.test', 'key': 'token', **settings}
    with patch('adapters.Client.request', autospec=True, side_effect=request_from(responses)):
        values, options, _ = collect_metrics(config)
    return values, options


class MetricsTests(unittest.TestCase):
    def test_catalog_and_saved_empty_selection(self):
        self.assertEqual(set(CATALOG), set(METRICS))
        for items in METRICS.values():
            self.assertEqual(len({item['id'] for item in items}), len(items))
        record = clean({'kind': 'unifi', 'url': 'https://gateway', 'key': 'secret', 'metrics': [],
                        'local_username': 'reader', 'local_password': 'secret'})
        updated = clean({'kind': 'unifi', 'url': 'https://gateway'}, record)
        self.assertEqual(updated['metrics'], [])
        self.assertEqual(updated['local_password'], 'secret')
        self.assertNotIn('local_password', service_view(updated))

    def test_arr_queue_distinguishes_import_problems(self):
        for kind in ('radarr', 'sonarr'):
            with self.subTest(kind=kind):
                metrics, _ = collect(kind, {'/api/v3/health': [], '/api/v3/queue': {'totalRecords': 2, 'records': [
                    {'title': 'Blocked', 'size': 50, 'sizeleft': 0, 'trackedDownloadState': 'importBlocked'},
                    {'title': 'Downloading', 'size': 100, 'sizeleft': 50, 'timeleft': '00:01:00'},
                ]}}, metrics=['queued', 'imports', 'queue'])
                self.assertEqual(metrics['Imports needing attention'], 1)
                self.assertIn('50.0%', metrics['Queue details'][1])

    def test_lidarr_reads_music_queue(self):
        metrics, _ = collect('lidarr', {'/api/v1/health': [], '/api/v1/queue': {'totalRecords': 2, 'records': [
            {'title': 'Artist - Album', 'artist': {'title': 'Artist'}, 'size': 50, 'sizeleft': 0, 'trackedDownloadState': 'importBlocked'},
            {'title': 'Artist - Other', 'artist': {'title': 'Artist'}, 'size': 100, 'sizeleft': 50, 'timeleft': '00:01:00'},
        ]}}, metrics=['queued', 'imports', 'queue'])
        self.assertEqual(metrics['Active downloads'], 2)
        self.assertEqual(metrics['Imports needing attention'], 1)
        self.assertIn('50.0%', metrics['Queue details'][1])

    def test_slskd_keeps_downloads_when_upload_endpoint_fails(self):
        metrics, _ = collect('slskd', {
            '/api/v0/application': {'server': {'isConnected': True}, 'shares': {'files': 5}},
            '/api/v0/transfers/downloads': [{'directories': [{'files': [{'state': 'InProgress'}]}]}],
            '/api/v0/transfers/uploads': ValueError('Access denied'),
        })
        self.assertEqual(metrics['Active downloads'], 1)
        self.assertIsNone(metrics['Active uploads'])

    def test_slskd_queued_uploads_polls_only_uploads(self):
        responses = {'/api/v0/application': {'server': {'isConnected': True}},
                     '/api/v0/transfers/uploads': [{'directories': [{'files': [
                         {'state': 'Queued, Locally'}, {'state': 'Queued, Remotely'},
                         {'state': 'InProgress'}, {'state': 'Completed, Succeeded'},
                     ]}]}]}
        metrics, _ = collect('slskd', responses, metrics=['queued_uploads'])
        self.assertEqual(metrics, {'Queued uploads': 2})

        responses['/api/v0/transfers/uploads'] = ValueError('Access denied')
        metrics, _ = collect('slskd', responses, metrics=['queued_uploads'])
        self.assertEqual(metrics, {'Queued uploads': None})

    def test_slskd_combined_rates(self):
        responses = {'/api/v0/application': {'server': {'isConnected': True}},
                     '/api/v0/transfers/downloads': [{'directories': [{'files': [
                         {'state': 'InProgress', 'averageSpeed': 1048576}, {'state': 'Queued, Locally'}]}]}],
                     '/api/v0/transfers/uploads': [{'directories': [{'files': [
                         {'state': 'InProgress', 'averageSpeed': 524288}]}]}]}
        metrics, _ = collect('slskd', responses, rate_unit='MiB/s', metrics=['rates'])
        self.assertEqual(metrics, {'Download / upload rates': '↓ 1.00 MiB/s · ↑ 0.50 MiB/s'})
        metrics, _ = collect('slskd', responses, metrics=['down_rate', 'up_rate'])
        self.assertEqual((metrics['Download rate'], metrics['Upload rate']), ('8.39 Mbps', '4.19 Mbps'))

    def test_slskd_unread_messages_sums_conversations(self):
        responses = {'/api/v0/application': {'server': {'isConnected': True}},
                     '/api/v0/conversations': [
            {'username': 'alice', 'unAcknowledgedMessageCount': 3, 'hasUnAcknowledgedMessages': True},
            {'username': 'bob', 'unAcknowledgedMessageCount': 0, 'hasUnAcknowledgedMessages': False},
            {'username': 'carol', 'hasUnAcknowledgedMessages': True},
        ]}
        metrics, _ = collect('slskd', responses, metrics=['messages'])
        self.assertEqual(metrics, {'Unread messages': 3})

        responses['/api/v0/conversations'] = ValueError('Access denied')
        metrics, _ = collect('slskd', responses, metrics=['messages'])
        self.assertEqual(metrics, {'Unread messages': None})

    def test_torrent_clients(self):
        qbit, _ = collect('qbittorrent', {
            '/api/v2/transfer/info': {'dl_info_speed': 123, 'up_info_speed': 456},
            '/api/v2/torrents/info': [{'state': 'downloading', 'dlspeed': 125000, 'upspeed': 0}],
        }, category='movies')
        self.assertEqual(qbit['Download rate'], '1.00 Mbps')
        self.assertEqual(qbit['Active downloads'], 1)
        with patch('metrics.Client.request', side_effect=[{'result': True}, {'result': {'connected': False}}]):
            deluge, _, _ = collect_metrics({'kind': 'deluge', 'url': 'http://lab.test'})
        self.assertEqual(deluge['Daemon connection'], 'Disconnected')
        self.assertIsNone(deluge['Download rate'])

    def test_torrent_rate_units_and_combined_category_rate(self):
        metrics, _ = collect('qbittorrent', {
            '/api/v2/transfer/info': {'dl_info_speed': 9999, 'up_info_speed': 8888},
            '/api/v2/torrents/info': [{'dlspeed': 1048576, 'upspeed': 524288}, {'dlspeed': 0, 'upspeed': 0}],
        }, category='movies', rate_unit='MiB/s', metrics=['rates'])
        self.assertEqual(metrics, {'Download / upload rates': '↓ 1.00 MiB/s · ↑ 0.50 MiB/s'})
        with patch('metrics.Client.request', side_effect=[{'result': True}, {'result': {
            'connected': True, 'torrents': {}, 'stats': {'download_rate': 1000000, 'upload_rate': 0},
        }}]):
            deluge, _, _ = collect_metrics({'kind': 'deluge', 'url': 'http://lab.test', 'metrics': ['rates']})
        self.assertEqual(deluge, {'Download / upload rates': '↓ 8.00 Mbps · ↑ 0.00 Mbps'})

    def test_qbittorrent_accepts_both_login_shapes(self):
        for reply in (b'Ok.', b''):  # pre-5.2 replies 200 "Ok."; 5.2+ replies 204 with no body
            with self.subTest(reply=reply):
                metrics, _ = collect('qbittorrent', {
                    '/api/v2/auth/login': reply,
                    '/api/v2/transfer/info': {'dl_info_speed': 1000000, 'up_info_speed': 0},
                    '/api/v2/torrents/info': [],
                }, username='admin', password='secret')
                self.assertEqual(metrics['Download rate'], '8.00 Mbps')
                self.assertEqual(metrics['Active downloads'], 0)

    def test_sabnzbd_reads_queue_and_optional_history(self):
        from urllib.parse import parse_qs, urlsplit

        def request(path, **kwargs):
            params = parse_qs(urlsplit(path).query)
            self.assertEqual(params['apikey'], ['secret+key'])
            if params['mode'] == ['queue']:
                return {'queue': {'status': 'Downloading', 'noofslots_total': 3, 'noofslots': 1, 'kbpersec': '1024',
                                  'sizeleft': '2.1 GB', 'slots': [{'filename': 'Archive', 'percentage': '45'}]}}
            if params.get('failed_only') == ['1']:
                return {'history': {'noofslots': 2}}
            raise ValueError('History access denied')

        with patch('metrics.Client.request', side_effect=request):
            record = clean({'kind': 'sabnzbd', 'url': 'http://lab.test', 'key': 'secret+key',
                            'metrics': ['queued', 'down_rate', 'queue', 'failed', 'history']})
            metrics, _, _ = collect_metrics(record)
        self.assertEqual(metrics['Active downloads'], 3)
        self.assertEqual(metrics['Download rate'], '8.39 Mbps')
        self.assertEqual(metrics['Queue details'], ['Archive · 45.0%'])
        self.assertEqual(metrics['Failed jobs'], 2)
        self.assertIsNone(metrics['Recent history'])
        with patch('metrics.Client.request', return_value={'status': False, 'error': 'API Key Incorrect'}):
            with self.assertRaisesRegex(ValueError, 'Verify the API key'):
                collect_metrics(record)

    def test_media_sessions_exclude_paused_from_playing(self):
        jellyfin, _ = collect('jellyfin', {'/Sessions': [
            {'NowPlayingItem': {'Name': 'Film'}, 'PlayState': {'IsPaused': True}},
            {'NowPlayingItem': {'Name': 'Show'}, 'PlayState': {'IsPaused': False}, 'TranscodingInfo': {'Bitrate': 100}},
            {'DeviceName': 'Idle'},
        ]})
        self.assertEqual(jellyfin, {'Playing': 1, 'Paused': 1, 'Transcodes': 1})
        plex, _ = collect('plex', {'/status/sessions': b'<MediaContainer><Video title="Film"><Player state="playing"/>'
                               b'<Session location="wan"/><TranscodeSession videoDecision="transcode"/></Video>'
                               b'<Video title="Show"><Player state="paused"/></Video></MediaContainer>'})
        self.assertEqual(plex, {'Playing': 1, 'Paused': 1, 'Transcodes': 1})

    def test_jellyfin_authenticates_with_media_browser_header(self):
        seen = []
        def request(_self, path, **kwargs):
            seen.append(kwargs.get('headers'))
            return []
        with patch('adapters.Client.request', autospec=True, side_effect=request):
            collect_metrics({'kind': 'jellyfin', 'url': 'http://lab.test', 'key': 'token', 'metrics': ['playing']})
        self.assertTrue(seen)
        for headers in seen:
            self.assertEqual(headers, {'Authorization': 'MediaBrowser Token="token"'})

    def test_seerr_counts_issues_and_recent_requests(self):
        from urllib.parse import parse_qs, urlsplit

        counts = {'pending': 3, 'approved': 2, 'available': 1, 'failed': 1, 'all': 12}
        seen = []

        def request(path, **kwargs):
            seen.append(kwargs.get('headers'))
            params = parse_qs(urlsplit(path).query)
            if urlsplit(path).path == '/api/v1/issue':
                return {'pageInfo': {'results': 2}, 'results': []}
            if 'filter' not in params:  # the recent-request listing carries rows
                return {'pageInfo': {'results': 12}, 'results': [
                    {'type': 'movie', 'requestedBy': {'displayName': 'Robin'}},
                    {'type': 'tv', 'requestedBy': None},
                ]}
            return {'pageInfo': {'results': counts[params['filter'][0]]}, 'results': []}

        with patch('metrics.Client.request', side_effect=request):
            metrics, _, notes = collect_metrics({'kind': 'seerr', 'url': 'http://lab.test', 'key': 'token',
                                                 'metrics': ['pending', 'approved', 'available', 'failed',
                                                             'total', 'issues', 'recent']})
        self.assertEqual((metrics['Pending requests'], metrics['Approved requests'], metrics['Available requests']),
                         (3, 2, 1))
        self.assertEqual(metrics['Failed requests'], 1)
        self.assertEqual(metrics['All requests'], 12)
        self.assertEqual(metrics['Open issues'], 2)
        self.assertEqual(metrics['Recent requests'], ['Movie · Robin', 'Series'])
        self.assertEqual(notes, {})
        self.assertTrue(seen)
        for headers in seen:
            self.assertEqual(headers, {'X-Api-Key': 'token'})

    def test_seerr_survives_a_failing_status_filter(self):
        def request(path, **kwargs):
            if 'filter=failed' in path:
                raise ValueError('Access denied')
            return {'pageInfo': {'results': 4}, 'results': []}
        with patch('metrics.Client.request', side_effect=request):
            metrics, _, notes = collect_metrics({'kind': 'seerr', 'url': 'http://lab.test', 'key': 'token',
                                                 'metrics': ['pending', 'failed']})
        self.assertEqual(metrics['Pending requests'], 4)
        self.assertIsNone(metrics['Failed requests'])
        self.assertEqual(notes['Failed requests'], 'Access denied')

    def test_audiobookshelf_rollup_and_progress(self):
        path = '/api/libraries/first'
        metrics, options = collect('audiobookshelf', {
            '/api/libraries': {'libraries': [{'id': 'first', 'name': 'Books'}]},
            path + '/stats': {'totalItems': 3, 'totalDuration': 3600, 'totalSize': 1024},
            path + '/personalized': [{'id': 'continue-listening', 'entities': [
                {'id': 'item', 'media': {'metadata': {'title': 'Book'}}}]}],
            '/api/me': {'mediaProgress': [{'libraryItemId': 'item', 'progress': 0.5}]},
        }, library_id='first', metrics=['items', 'duration', 'storage', 'progress'])
        self.assertEqual(options['libraries'][0]['name'], 'Books')
        self.assertEqual(metrics['Continue Listening'], ['Book · 50.0%'])

    def test_immich_queue_versions_and_partial_data(self):
        for modern in (True, False):
            with self.subTest(modern=modern):
                queues = [{'name': 'thumbnail', 'isPaused': True, 'statistics': {'failed': 2}}]
                metrics, _ = collect('immich', {
                    '/api/server/statistics': {'photos': 3, 'videos': 0},
                    '/api/server/storage': OSError('Unavailable'),
                    '/api/queues': queues if modern else ValueError('Not found'),
                    '/api/jobs': {'thumbnail': {'jobCounts': {'failed': 2}}},
                })
                self.assertEqual(metrics['Videos'], 0)
                self.assertIsNone(metrics['Disk free'])
                self.assertEqual(metrics['Failed jobs'], 2)

    def test_unifi_keeps_unknown_wan_separate_from_uplink(self):
        site = '/proxy/network/integration/v1/sites/site'
        metrics, _ = collect('unifi', {
            site + '/devices': {'data': [{'state': 'OFFLINE', 'id': 'gateway', 'model': 'UDM-Pro'}]},
            site + '/devices/gateway/statistics/latest': {'uplink': {'rxRateBps': 500000}},
            '/proxy/network/api/s/default/stat/health': ValueError('Access denied'),
        }, site_id='site')
        self.assertEqual(metrics['Offline devices'], 1)
        self.assertIsNone(metrics['WAN download'])

    def test_unifi_reads_modern_wan_latency_and_packet_loss(self):
        site = '/proxy/network/integration/v1/sites/site'
        responses = {
            site + '/devices': {'data': [], 'totalCount': 0},
            '/proxy/network/api/s/default/stat/health': {'data': [{'subsystem': 'wan', 'rx_bytes-r': 500000, 'tx_bytes-r': 62500,
                'uptime_stats': {'WAN': {'latency_average': 16.0, 'availability': 100.0}}}]},
            '/proxy/network/v2/api/site/default/aggregated-dashboard': {'wan_activity': {'activity_by_network_group': {
                'wan-1': {'history': [{'timestamp': 1, 'avg_packet_loss_pct': 0.0}, {'timestamp': 2, 'avg_packet_loss_pct': 2.0}]}}}},
        }
        with patch('adapters.Client.request', autospec=True, side_effect=request_from(responses)):
            metrics, _, notes = collect_metrics({'kind': 'unifi', 'url': 'http://lab.test', 'key': 'token', 'site_id': 'site',
                                                 'metrics': ['down_rate', 'up_rate', 'latency', 'loss']})
        self.assertEqual(metrics['WAN download'], '4.00 Mbps')
        self.assertEqual(metrics['WAN upload'], '0.50 Mbps')
        self.assertEqual(metrics['WAN latency'], '16 ms')
        self.assertEqual(metrics['WAN packet loss'], '2.0%')
        self.assertEqual(notes, {})

    def test_unifi_packet_loss_explains_missing_dashboard_endpoint(self):
        site = '/proxy/network/integration/v1/sites/site'
        responses = {
            site + '/devices': {'data': [], 'totalCount': 0},
            '/proxy/network/api/s/default/stat/health': {'data': [{'subsystem': 'wan'}]},
            '/proxy/network/v2/api/site/default/aggregated-dashboard': ServiceError(404, 'The service returned HTTP 404.'),
        }
        with patch('adapters.Client.request', autospec=True, side_effect=request_from(responses)):
            metrics, _, notes = collect_metrics({'kind': 'unifi', 'url': 'http://lab.test', 'key': 'token', 'site_id': 'site',
                                                 'metrics': ['latency', 'loss']})
        self.assertIsNone(metrics['WAN latency'])
        self.assertEqual(notes['WAN latency'], 'The service did not supply this value.')
        self.assertIsNone(metrics['WAN packet loss'])
        self.assertIn('does not serve WAN packet loss', notes['WAN packet loss'])

    def test_unifi_protect_sensors_reports_environmental_readings(self):
        metrics, _ = collect('unifi_protect_sensors', {
            '/proxy/protect/integration/v1/sensors': [
                {'name': 'Basement', 'type': 'USL-Environmental', 'state': 'CONNECTED',
                 'featureFlags': {'temperature': {'channelCount': 1}, 'humidity': {'channelCount': 1},
                                  'light': {'channelCount': 1}, 'waterLeak': {'channelCount': 1}},
                 'stats': {'temperature': {'value': 22.5, 'status': 'neutral'}, 'humidity': {'value': 45.0, 'status': 'neutral'},
                           'light': {'value': 120, 'status': 'neutral'}},
                 'wirelessConnectionState': {'batteryStatus': {'percentage': 95, 'isLow': False}}},
                {'name': 'Garage', 'type': 'USL-Environmental', 'state': 'DISCONNECTED',
                 'featureFlags': {'temperature': {'channelCount': 1}, 'humidity': {'channelCount': 1}, 'light': {'channelCount': 1}},
                 'stats': {'temperature': {'value': 10.0, 'status': 'neutral'}, 'humidity': {'value': None, 'status': 'unknown'},
                           'light': {'value': 0, 'status': 'neutral'}},
                 'batteryStatus': {'percentage': 8, 'isLow': True},
                 'leakDetectedAt': '2026-01-01T00:00:00Z'},
                {'name': 'Front door', 'type': 'USL-Entry', 'state': 'CONNECTED',
                 'featureFlags': {'open': {'channelCount': 1}}, 'stats': {}, 'isOpened': False},
            ]})
        self.assertEqual(metrics['Environmental sensors'], 2)
        self.assertEqual(metrics['Sensor readings'][0], 'Basement · 72.5°F · 45% RH · 120 lux · 95% battery')
        self.assertIn('50.0°F', metrics['Sensor readings'][1])
        self.assertIn('Disconnected', metrics['Sensor readings'][1])
        self.assertIn('Internal leak reported', metrics['Sensor readings'][1])
        self.assertEqual(metrics['Leak reports'][0].split(' · ')[0], 'Garage')
        self.assertEqual(metrics['Low battery'], ['Garage'])

    def test_unifi_protect_sensors_configurable_readings_unit_and_filter(self):
        sensor = {'name': 'Basement', 'type': 'USL-Environmental', 'state': 'DISCONNECTED',
                  'featureFlags': {'temperature': {'channelCount': 1}, 'humidity': {'channelCount': 1}, 'light': {'channelCount': 1}},
                  'stats': {'temperature': {'value': 22.5, 'status': 'neutral'}, 'humidity': {'value': 45.0, 'status': 'neutral'},
                            'light': {'value': 120, 'status': 'neutral'}},
                  'wirelessConnectionState': {'batteryStatus': {'percentage': 95, 'isLow': False}}}
        other = dict(sensor, name='Garage')
        responses = {'/proxy/protect/integration/v1/sensors': [sensor, other]}
        metrics, _ = collect('unifi_protect_sensors', responses, temp_unit='°C',
                             show_light=False, show_battery=False, show_state=False)
        self.assertEqual(metrics['Sensor readings'][0], 'Basement · 22.5°C · 45% RH')
        metrics, _ = collect('unifi_protect_sensors', responses, sensor_names=' garage ')
        self.assertEqual(metrics['Environmental sensors'], 1)
        self.assertTrue(metrics['Sensor readings'][0].startswith('Garage'))
        with self.assertRaisesRegex(ValueError, "No sensors matched 'Attic'"):
            collect('unifi_protect_sensors', responses, sensor_names='Attic')

    def test_unifi_protect_sensors_clean_defaults_readings_on(self):
        record = clean({'kind': 'unifi_protect_sensors', 'url': 'https://gateway', 'key': 'secret'})
        for field in ('show_temperature', 'show_humidity', 'show_light', 'show_battery', 'show_state'):
            self.assertTrue(record[field])
        self.assertEqual(record['temp_unit'], '')
        updated = clean({'kind': 'unifi_protect_sensors', 'url': 'https://gateway', 'show_light': False,
                         'temp_unit': '°C', 'sensor_names': 'Basement'}, record)
        self.assertFalse(updated['show_light'])
        self.assertTrue(updated['show_temperature'])
        self.assertEqual(updated['temp_unit'], '°C')
        self.assertEqual(updated['sensor_names'], 'Basement')
        with self.assertRaisesRegex(ValueError, 'Choose °F or °C'):
            clean({'kind': 'unifi_protect_sensors', 'url': 'https://gateway', 'key': 'secret', 'temp_unit': 'K'})

    def test_unifi_protect_sensors_explains_missing_environmental(self):
        with self.assertRaisesRegex(ValueError, 'No USL environmental sensors found'):
            collect('unifi_protect_sensors', {
                '/proxy/protect/integration/v1/sensors': [
                    {'name': 'Front door', 'featureFlags': {'open': {'channelCount': 1}}, 'stats': {}}]})

    def test_unavailable_metrics_carry_the_reason(self):
        responses = {'/api/v0/application': {'server': {'isConnected': True}},
                     '/api/v0/transfers/uploads': ValueError('Access denied')}
        with patch('adapters.Client.request', autospec=True, side_effect=request_from(responses)):
            metrics, _, notes = collect_metrics({'kind': 'slskd', 'url': 'http://lab.test', 'key': 'token', 'metrics': ['up']})
        self.assertIsNone(metrics['Active uploads'])
        self.assertEqual(notes, {'Active uploads': 'Access denied'})

    def test_count_metrics_allow_large_service_responses(self):
        seen = {}
        def request(_self, path, **kwargs):
            key = path.split('?', 1)[0]
            seen[key] = kwargs
            if 'application' in key:
                return {'server': {'isConnected': True}}
            if 'transfer/info' in key:
                return {'dl_info_speed': 0, 'up_info_speed': 0}
            if 'maindata' in key:
                return {'server_state': {'free_space_on_disk': -1}, 'torrents': {}}
            return []
        with patch('adapters.Client.request', autospec=True, side_effect=request):
            collect_metrics({'kind': 'slskd', 'url': 'http://lab.test', 'key': 'token', 'metrics': ['up']})
            collect_metrics({'kind': 'qbittorrent', 'url': 'http://lab.test', 'username': '', 'password': '',
                             'metrics': ['space', 'down']})
            collect_metrics({'kind': 'lidarr', 'url': 'http://lab.test', 'key': 'token', 'metrics': ['artists']})
        self.assertEqual(seen['/api/v0/transfers/uploads']['limit'], LIST_LIMIT)
        self.assertEqual(seen['/api/v0/transfers/uploads']['timeout'], 15)
        self.assertEqual(seen['/api/v2/torrents/info']['limit'], LIST_LIMIT)
        self.assertEqual(seen['/api/v2/sync/maindata']['limit'], LIST_LIMIT)
        self.assertEqual(seen['/api/v1/artist']['limit'], LIST_LIMIT)

    def test_ups(self):
        with patch('metrics.apcups', return_value={'STATUS': 'ONBATT', 'TONBATT': '12 Seconds', 'NUMXFERS': '1'}):
            ups, _, _ = collect_metrics({'kind': 'apcups', 'url': 'tcp://lab.test', 'metrics': ['power', 'on_battery', 'transfers']})
        self.assertEqual(ups['Time on battery'], '12 Seconds')
