"""Adapter tests covering representative upstream responses and partial failures."""
import unittest
from unittest.mock import patch

from adapters import CATALOG
from metrics import METRICS, collect_metrics
from server import clean, service_view


def collect(kind, responses, **settings):
    config = {'kind': kind, 'url': 'http://lab.test', 'key': 'token', **settings}
    def request(_self, path, **_kwargs):
        result = responses[path.split('?', 1)[0]]
        if isinstance(result, Exception):
            raise result
        return result
    with patch('adapters.Client.request', autospec=True, side_effect=request):
        return collect_metrics(config)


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

    def test_torrent_clients(self):
        qbit, _ = collect('qbittorrent', {
            '/api/v2/transfer/info': {'dl_info_speed': 123, 'up_info_speed': 456},
            '/api/v2/torrents/info': [{'state': 'downloading', 'dlspeed': 125000, 'upspeed': 0}],
        }, category='movies')
        self.assertEqual(qbit['Download rate'], '1.00 Mbps')
        self.assertEqual(qbit['Active downloads'], 1)
        with patch('metrics.Client.request', side_effect=[{'result': True}, {'result': {'connected': False}}]):
            deluge, _ = collect_metrics({'kind': 'deluge', 'url': 'http://lab.test'})
        self.assertEqual(deluge['Daemon connection'], 'Disconnected')
        self.assertIsNone(deluge['Download rate'])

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

    def test_ups_and_website(self):
        with patch('metrics.apcups', return_value={'STATUS': 'ONBATT', 'TONBATT': '12 Seconds', 'NUMXFERS': '1'}):
            ups, _ = collect_metrics({'kind': 'apcups', 'url': 'tcp://lab.test', 'metrics': ['power', 'on_battery', 'transfers']})
        self.assertEqual(ups['Time on battery'], '12 Seconds')
        site, _ = collect('link', {'': 503}, metrics=['check', 'latency'])
        self.assertEqual(site['HTTP status'], 'HTTP 503')
        empty, _ = collect('link', {})
        self.assertEqual(empty, {})
