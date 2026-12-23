"""Postgres history tests with a fake pg8000 driver; no database required."""
import json
import os
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import history
import server
from metrics import collect_metrics

CONFIGURED = {'LABLOOM_PG_HOST': 'db', 'LABLOOM_PG_USER': 'labloom', 'LABLOOM_PG_PASSWORD': 'secret'}


class Recorder:
    """Stands in for the pg8000 native driver and records every statement."""

    def __init__(self):
        self.calls = []
        self.rows = []
        self.device_rows = []
        self.fail_next = None

    def driver(self):
        recorder = self

        class Connection:
            def __init__(self, **kwargs):
                recorder.calls.append(('connect', kwargs))

            def run(self, sql, **params):
                recorder.calls.append((sql, params))
                if recorder.fail_next is not None:
                    error, recorder.fail_next = recorder.fail_next, None
                    raise error
                if 'DISTINCT' in sql:
                    return recorder.device_rows
                return recorder.rows if sql.lstrip().upper().startswith(('SELECT', 'WITH')) else []

            def close(self):
                recorder.calls.append(('close', None))

        return types.SimpleNamespace(Connection=Connection)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        history.CONNECTION = None
        history.READY = False
        history.completed_window.cache_clear()
        history.PRUNED_AT = 0.0
        history.STATUS['error'] = None

    def test_settings_parsing(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(history.settings())
        with patch.dict(os.environ, {'LABLOOM_PG_URL': 'postgresql://labloom:pw@db.host:5432/labloom'}, clear=True):
            self.assertEqual(history.settings(), {'host': 'db.host', 'port': 5432, 'database': 'labloom',
                                                  'user': 'labloom', 'password': 'pw'})
        with patch.dict(os.environ, {'LABLOOM_PG_URL': 'mysql://db/labloom'}, clear=True):
            with self.assertRaises(history.HistoryError):
                history.settings()
        with patch.dict(os.environ, {'LABLOOM_PG_URL': 'postgresql://db:notaport/labloom'}, clear=True):
            with self.assertRaises(history.HistoryError):
                history.settings()
        with patch.dict(os.environ, CONFIGURED | {'LABLOOM_PG_PORT': 'oops'}, clear=True):
            with self.assertRaises(history.HistoryError):
                history.settings()

    def test_record_creates_schema_once_then_inserts(self):
        recorder = Recorder()
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            history.record('abc', 'emporia_vue', {'power': 3060.0})
            history.record('abc', 'emporia_vue', {'power': 2900.5})
        statements = [call[0] for call in recorder.calls if call[0] != 'connect']
        self.assertEqual(sum('CREATE TABLE' in sql for sql in statements), 1)
        inserts = [call for call in recorder.calls if call[0].startswith('INSERT')]
        self.assertEqual(len(inserts), 2)
        self.assertEqual(json.loads(inserts[0][1]['values']), {'power': 3060.0})

    def test_stale_connection_reconnects_and_retries(self):
        recorder = Recorder()
        recorder.fail_next = RuntimeError('the database closed the connection')
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            history.record('abc', 'emporia_vue', {'power': 1})
        kinds = [call[0] for call in recorder.calls]
        self.assertEqual(kinds.count('connect'), 2)
        self.assertIn('close', kinds)

    def test_prune_skips_unconfigured_and_runs_hourly(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(history, '_driver') as driver:
            history.prune(90)
            driver.assert_not_called()
        recorder = Recorder()
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            history.prune(30)
            history.prune(30)
        deletes = [call for call in recorder.calls if isinstance(call[0], str) and call[0].startswith('DELETE')]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], {'days': 30})

    def test_prune_backs_off_after_failure(self):
        # The hourly slot is consumed by the attempt itself, so an unreachable database
        # is not retried on every dashboard poll (which would block request threads).
        connects = []

        class Broken:
            def __init__(self, **_kwargs):
                connects.append(1)

            def run(self, sql, **_params):
                raise RuntimeError('connection refused')

            def close(self):
                pass

        with patch.dict(os.environ, CONFIGURED, clear=True), \
                patch.object(history, '_driver', lambda: types.SimpleNamespace(Connection=Broken)):
            with self.assertRaises(history.HistoryError):
                history.prune(30)  # the first attempt exhausts its retry and surfaces the failure
            history.prune(30)      # later polls back off instead of retrying behind the timeout
            history.prune(30)
        # One prune ran (initial attempt + the single reconnect retry); the two later
        # polls were skipped by the backoff.
        self.assertEqual(len(connects), 2)

    def test_series_downsamples_and_averages(self):
        recorder = Recorder()
        recorder.rows = [('power', 100.2, 1.5), ('power', 150.4, 5.25)]
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            samples = history.series('abc', hours=24, points=4, metrics=['power'])
        self.assertEqual(samples, {'power': [[100, 1.5], [150, 5.25]]})
        sql, params = recorder.calls[-1]
        self.assertIn('AVG(', sql)
        self.assertIn('GROUP BY', sql)
        self.assertEqual(params['points'], 4)
        self.assertEqual(params['keys'], ['power'])

    def test_live_view_returns_recent_power_points(self):
        recorder = Recorder()
        recorder.device_rows = [('V1',)]
        recorder.rows = [(1000.0, {'power': 1200.0}), (1020.0, {'power': 1500.5})]
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            data = history.emporia_live('emporia_vue', 30)
        self.assertEqual(data['minutes'], 30)
        self.assertEqual(data['device_id'], 'V1')
        self.assertEqual(data['points'], [{'t': 1000.0, 'w': 1200.0}, {'t': 1020.0, 'w': 1500.5}])
        # Out-of-range windows clamp instead of failing.
        recorder.calls.clear()
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            history.emporia_live('emporia_vue', 0)
        windows = [params for sql, params in recorder.calls if isinstance(sql, str) and 'make_interval(mins' in sql]
        self.assertEqual(windows[0]['minutes'], 1)
        with self.assertRaises(history.HistoryError):
            history.emporia_live('not_a_kind', 30)

    def test_live_view_keeps_circuits_separate_and_preserves_missing_readings(self):
        recorder = Recorder()
        recorder.device_rows = [('V1',), ('V2',)]
        recorder.rows = [
            (1000.0, {'device': 'V2', 'power': 100, 'circuit:Kitchen': 50, 'circuit:Office': 25}),
            (1020.0, {'device': 'V2', 'circuit:Kitchen': 90, 'branch:1': 0, 'branch:2': 20, 'branch:3': 30,
                      'labels': {'branch:1': 'Kitchen', 'branch:2': 'Office', 'branch:3': 'Office'}}),
            (1040.0, {'device': 'V2', 'power': 95, 'branch:3': -10}),
        ]
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            data = history.emporia_live('emporia_vue', device='V2')
            charging = history.emporia_live('emporia_evse', device='V2')
        self.assertEqual(data['points'], [{'t': 1000, 'w': 100}, {'t': 1040, 'w': 95}])
        self.assertEqual({item['id']: item['name'] for item in data['circuits']},
                         {'branch:1': 'Kitchen', 'branch:2': 'Office (2)', 'branch:3': 'Office (3)',
                          'circuit:Office': 'Office (circuit:Office)'})
        points = {item['id']: item['points'] for item in data['circuits']}
        self.assertEqual(points['branch:1'], [{'t': 1000, 'w': 50}, {'t': 1020, 'w': 0}])
        self.assertEqual(points['branch:3'], [{'t': 1020, 'w': 30}, {'t': 1040, 'w': -10}])
        sql, params = recorder.calls[-1]
        self.assertIn("(s.values ->> 'device') = :device", sql)
        self.assertEqual(params['device'], 'V2')
        self.assertEqual(charging['circuits'], [])

    def test_series_accepts_fractional_hours(self):
        recorder = Recorder()
        recorder.rows = [('power', 100.0, 1200.0)]
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            samples = history.series('abc', hours=0.25, points=4, metrics=['power'])
        self.assertEqual(samples, {'power': [[100, 1200.0]]})
        self.assertEqual(recorder.calls[-1][1]['hours'], 0.25)

    def test_sql_uses_pg8000_named_placeholders(self):
        """Guard the placeholder style: pg8000.native binds :name params, not DB-API %s."""
        try:
            import pg8000.native
        except ImportError:
            self.skipTest('pg8000 not installed')
        to_statement = pg8000.native.to_statement
        recorder = Recorder()
        sqls = []

        class Connection:
            def __init__(self, **kwargs):
                pass

            def run(self, sql, **params):
                # Parse every statement the way the real driver does; DB-API %s
                # markers would be sent to the server verbatim and fail there.
                if '%s' in sql:
                    raise AssertionError('DB-API %s marker reached the driver: ' + sql)
                if params:
                    statement, make_vals = to_statement(sql)
                    make_vals(params)
                sqls.append(sql)
                return recorder.rows if sql.startswith('SELECT') else []

            def close(self):
                pass

        with patch.dict(os.environ, CONFIGURED, clear=True), \
                patch.object(history, '_driver', lambda: types.SimpleNamespace(Connection=Connection)):
            history.record('abc', 'emporia_vue', {'power': 1.0})
            history.prune(30)
            history.series('abc', hours=24, points=4)
            start = datetime(2024, 12, 4, tzinfo=timezone.utc)
            history.emporia_series('emporia_vue', 'HOURS', start, start + timedelta(days=1), 'UTC')
            history.emporia_series('emporia_evse', 'DAYS', start, start + timedelta(days=1), 'UTC')
        kinds = ''.join('I' if s.startswith('INSERT') else 'D' if s.startswith('DELETE') else 'S' for s in sqls)
        self.assertIn('IDS', kinds)

    def test_retention_validation(self):
        self.assertEqual(server.clean_history_days(90), 90)
        for invalid in (0, 3651, '30', None, True, 1.5):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                server.clean_history_days(invalid)


try:
    from test_settings import Request
except ImportError:  # imported as tests.test_history from the repository root
    from tests.test_settings import Request


class EmporiaSeriesTests(unittest.TestCase):
    """The Emporia tab charts the Postgres history, so its queries must stay parameterized."""

    def setUp(self):
        history.CONNECTION = None
        history.READY = False
        history.completed_window.cache_clear()
        history.PRUNED_AT = 0.0
        history.STATUS['error'] = None

    def test_validates_inputs_and_requires_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(history.HistoryError, 'not configured'):
                history.emporia_series('emporia_vue', 'HOURS', None, None)
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver') as driver:
            with self.assertRaises(history.HistoryError):
                history.emporia_series('not_a_kind', 'HOURS', None, None)
            with self.assertRaises(history.HistoryError):
                history.emporia_series('emporia_vue', 'NOPE', None, None)
            driver.assert_not_called()
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver') as driver:
            with self.assertRaisesRegex(history.HistoryError, 'history window'):
                history.emporia_series('emporia_vue', 'HOURS', None, None)
            driver.assert_not_called()

    def test_aggregates_recorded_rows_into_viewer_series(self):
        recorder = Recorder()
        start = datetime(2024, 12, 4, 12, tzinfo=timezone.utc)
        recorder.rows = [('circuit:Kitchen', start, 0.5), ('circuit:Shop', start, 0.25)]
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            payload = history.emporia_series('emporia_vue', 'HOURS', start, start + timedelta(hours=1), 'America/Chicago')
        self.assertEqual(payload['devices'], [])
        self.assertEqual({series['name'] for series in payload['series']}, {'Kitchen', 'Shop'})
        self.assertEqual(payload['series'][0]['points'][0]['kwh'], 0.5)
        statement = next(call[0] for call in recorder.calls if isinstance(call[0], str) and call[0].startswith('WITH'))
        self.assertIn("LIKE 'circuit:%'", statement)
        self.assertNotIn('%s', statement)
        # The EV charger charts its whole-home power under a single series.
        recorder.rows = [('power', start, 12.5)]
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            payload = history.emporia_series('emporia_evse', 'DAYS', start, start + timedelta(days=1), 'UTC')
        self.assertEqual([series['name'] for series in payload['series']], ['Charging'])

    def test_device_filter_is_parameterized_and_lists_devices(self):
        recorder = Recorder()
        recorder.device_rows = [['VUE2SERIAL'], ['EVSE0001']]
        start = datetime(2024, 12, 4, tzinfo=timezone.utc)
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            payload = history.emporia_series('emporia_vue', 'HOURS', start, start + timedelta(days=1), 'UTC', device='VUE2SERIAL')
        statement, params = next((call[0], call[1]) for call in recorder.calls
                                 if isinstance(call[0], str) and call[0].startswith('WITH'))
        self.assertIn("s.values ->> 'device'", statement)
        self.assertEqual(params['device'], 'VUE2SERIAL')
        self.assertNotIn('%s', statement)
        # The selector is fed from the recorded serials, sorted and de-duplicated.
        self.assertEqual(payload['devices'], [{'device_id': 'EVSE0001', 'name': 'EVSE0001'},
                                              {'device_id': 'VUE2SERIAL', 'name': 'VUE2SERIAL'}])

    def test_reconciles_only_unambiguous_circuits_on_the_same_monitor(self):
        start = datetime(2024, 12, 4, tzinfo=timezone.utc)
        next_day = start + timedelta(days=1)
        rows = [
            ('circuit:Servers', start, 5.0, None, 'V1', []),
            ('circuit:Servers', next_day, 2.0, None, 'V1', []),
            ('circuit:Servers', next_day, 3.0, None, 'V1', ['branch:15']),
            ('branch:15', next_day, 3.0, 'Servers', 'V1', None),
            ('circuit:Office', start, 4.0, None, 'V1', []),
            ('branch:16', next_day, 1.0, 'Office', 'V1', None),
            ('branch:17', next_day, 2.0, 'Office', 'V1', None),
            ('circuit:Shop', start, 6.0, None, 'V1', []),
            ('branch:2', next_day, 7.0, 'Shop', 'V2', None),
        ]
        with patch.dict(os.environ, CONFIGURED, clear=True), \
                patch.object(history, 'chart_rows', side_effect=[rows[:1], rows[1:]]), \
                patch.object(history, 'device_rows', return_value=[]):
            payload = history.emporia_series('emporia_vue', 'DAYS', start, next_day + timedelta(days=1))
        values = {series['name']: [point['kwh'] for point in series['points']] for series in payload['series']}
        self.assertEqual(values, {'Servers': [5.0, 5.0], 'Office (circuit:Office)': [4.0],
                                  'Office (16)': [1.0], 'Office (17)': [2.0],
                                  'Shop (circuit:Shop)': [6.0], 'Shop (2)': [7.0]})

    def test_window_integrates_the_last_sample_up_to_its_end(self):
        # The newest sample has no LEAD row, so it must still contribute energy up to the
        # window end (capped) instead of being dropped from the chart.
        recorder = Recorder()
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            history.emporia_series('emporia_vue', 'HOURS', datetime(2024, 12, 4, tzinfo=timezone.utc),
                                   datetime(2024, 12, 5, tzinfo=timezone.utc), 'UTC')
        statement = next(call[0] for call in recorder.calls if isinstance(call[0], str) and call[0].startswith('WITH'))
        self.assertIn('COALESCE(next_at, :end)', statement)
        self.assertNotIn('WHERE next_at IS NOT NULL', statement)

    def test_endpoint_serves_series_and_surfaces_database_problems(self):
        with patch.object(server, 'STATE', {'passwordless': True}), patch.dict(os.environ, {}, clear=True):
            status, payload, _ = Request('/api/emporia/history?kind=emporia_vue&start=2024-12-04T00:00:00Z&end=2024-12-04T01:00:00Z', True).do_GET()
        self.assertEqual(status, 200)
        self.assertIn('not configured', payload['error'])
        with patch.object(server, 'STATE', {'passwordless': True}), patch.dict(os.environ, CONFIGURED, clear=True), \
                patch.object(history, '_driver') as driver:
            Request('/api/emporia/history?start=nonsense&end=x', True).do_GET()
            driver.assert_not_called()
        recorder = Recorder()
        recorder.rows = [('circuit:Kitchen', datetime(2024, 12, 4, 6, tzinfo=timezone.utc), 0.5)]
        with patch.object(server, 'STATE', {'passwordless': True}), patch.dict(os.environ, CONFIGURED, clear=True), \
                patch.object(history, '_driver', recorder.driver):
            status, payload, _ = Request('/api/emporia/history?kind=emporia_vue&resolution=HOURS'
                                         '&start=2024-12-04T00:00:00Z&end=2024-12-04T01:00:00Z&tz=America/Chicago', True).do_GET()
        self.assertEqual(status, 200)
        self.assertEqual(payload['series'][0]['name'], 'Kitchen')
        self.assertEqual(payload['series'][0]['points'][0]['kwh'], 0.5)


class RawValueTests(unittest.TestCase):
    def collect(self, kind, responses, **settings):
        config = {'kind': kind, 'url': '', 'email': 'you@example.com', 'password': 'secret', **settings}
        raw = {}

        def respond(path, params=None, **_kwargs):
            result = responses[path]
            if isinstance(result, Exception):
                raise result
            return result

        with patch('emporia.request', side_effect=respond):
            collect_metrics(config, raw)
        return raw

    def test_emporia_readers_emit_numeric_originals(self):
        devices = {'devices': [{'device_type': 'MONITOR', 'device_id': 'V1', 'device_gid': 111},
                               {'device_type': 'EV_CHARGER', 'device_id': 'E1', 'device_gid': 222}]}
        raw = self.collect('emporia_vue', {
            '/v1/customers/devices': devices,
            '/v1/customers/devices/status': {'monitors': [{'device_id': 'V1', 'connected': True}]},
            '/AppAPI': {'deviceListUsages': {'devices': [{'deviceGid': 111, 'channelUsages': [
                {'name': 'Main', 'usage': 0.0008}, {'name': 'Kitchen', 'usage': 0.00005},
                {'name': 'Shop', 'usage': 0.00001}]}]}},
        })
        # Whole-home power plus one raw watts sample per branch circuit for the Emporia tab.
        self.assertEqual(raw, {'device': 'V1', 'power': 2880.0, 'circuit:Kitchen': 180.0, 'circuit:Shop': 36.0})
        raw = self.collect('emporia_evse', {
            '/v1/customers/devices': devices,
            '/v1/customers/devices/status': {'evses': [{'device_id': 'E1', 'connected': True, 'charging_rate': 32}]},
            '/v1/customers/evse/control': {'session_active': False},
            '/AppAPI': {'deviceListUsages': {'devices': [{'deviceGid': 222, 'channelUsages': [
                {'name': 'Main', 'usage': 0.00001}]}]}},
        })
        self.assertEqual(raw, {'device': 'E1', 'rate': 32.0, 'power': 36.0})


if __name__ == '__main__':
    unittest.main()
