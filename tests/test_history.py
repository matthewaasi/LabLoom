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
                return recorder.rows if sql.startswith('SELECT') else []

            def close(self):
                recorder.calls.append(('close', None))

        return types.SimpleNamespace(Connection=Connection)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        history.CONNECTION = None
        history.READY = False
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

    def test_series_downsamples_and_averages(self):
        recorder = Recorder()
        start = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        recorder.rows = [(start + timedelta(seconds=index), {'power': float(index)}) for index in range(10)]
        recorder.rows[3] = (recorder.rows[3][0], json.dumps({'power': 3.5}))  # jsonb may arrive as text
        with patch.dict(os.environ, CONFIGURED, clear=True), patch.object(history, '_driver', recorder.driver):
            samples = history.series('abc', hours=24, points=4)
        self.assertEqual(len(samples['power']), 4)
        self.assertTrue(all(isinstance(point[0], int) for point in samples['power']))
        first_bucket = [(row[1] if isinstance(row[1], dict) else json.loads(row[1]))['power'] for row in recorder.rows[:3]]
        self.assertAlmostEqual(samples['power'][0][1], sum(first_bucket) / len(first_bucket), places=2)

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
        kinds = ''.join('I' if s.startswith('INSERT') else 'D' if s.startswith('DELETE') else 'S' for s in sqls)
        self.assertIn('IDS', kinds)

    def test_retention_validation(self):
        self.assertEqual(server.clean_history_days(90), 90)
        for invalid in (0, 3651, '30', None, True, 1.5):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                server.clean_history_days(invalid)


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
                {'name': 'Main', 'usage': 0.0008}]}]}},
        })
        self.assertEqual(raw, {'power': 2880.0})
        raw = self.collect('emporia_evse', {
            '/v1/customers/devices': devices,
            '/v1/customers/devices/status': {'evses': [{'device_id': 'E1', 'connected': True, 'charging_rate': 32}]},
            '/v1/customers/evse/control': {'session_active': False},
            '/AppAPI': {'deviceListUsages': {'devices': [{'deviceGid': 222, 'channelUsages': [
                {'name': 'Main', 'usage': 0.00001}]}]}},
        })
        self.assertEqual(raw, {'rate': 32.0, 'power': 36.0})


if __name__ == '__main__':
    unittest.main()