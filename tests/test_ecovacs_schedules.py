"""EcoVacs schedule validation, due/catch-up logic, and server firing."""
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ecovacs_schedules
import server


def make_schedule(**overrides):
    data = {'service_id': 'bot', 'name': 'Morning rooms', 'enabled': True,
            'days': ['wed', 'mon'], 'time': '08:30', 'timezone': 'America/Chicago',
            'action': {'kind': 'rooms', 'rooms': ['2', '1', '2'], 'suction': 'normal',
                       'water': 20, 'passes': 2}}
    data.update(overrides)
    return ecovacs_schedules.validate_schedule(data)


class ValidateTests(unittest.TestCase):
    def test_normalizes_days_and_rooms_and_keeps_settings(self):
        schedule = make_schedule()
        self.assertEqual(schedule['days'], ['mon', 'wed'])
        self.assertEqual(schedule['action'], {'kind': 'rooms', 'suction': 'normal', 'water': 20,
                                              'passes': 2, 'rooms': ['2', '1']})
        self.assertEqual(schedule['service_id'], 'bot')
        self.assertTrue(schedule['id'])

    def test_edit_preserves_id_creation_and_last_fire(self):
        original = make_schedule()
        original['last_fired'] = '2026-12-28T08:30'
        edited = ecovacs_schedules.validate_schedule(
            {'service_id': 'bot', 'name': 'Renamed', 'days': ['mon'], 'time': '09:00',
             'timezone': 'UTC', 'action': {'kind': 'dock'}}, original)
        self.assertEqual(edited['id'], original['id'])
        self.assertEqual(edited['created_at'], original['created_at'])
        self.assertEqual(edited['last_fired'], '2026-12-28T08:30')
        self.assertEqual(edited['action'], {'kind': 'dock'})

    def test_rejects_bad_inputs(self):
        bad = [
            {'days': []}, {'days': ['funday']}, {'time': '8:30'}, {'time': '25:00'},
            {'timezone': 'Mars/Olympus'}, {'name': ''}, {'service_id': ''},
            {'action': {'kind': 'rooms', 'rooms': []}},
            {'action': {'kind': 'rooms', 'rooms': ['1'], 'suction': 'loud'}},
            {'action': {'kind': 'full', 'water': 51}},
            {'action': {'kind': 'full', 'passes': 4}},
            {'action': {'kind': 'scenario', 'qcid': 'abc'}},
            {'action': {'kind': 'station', 'station': 'explode'}},
            {'action': {'kind': 'explode'}},
        ]
        for override in bad:
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    make_schedule(**override)


class DueTests(unittest.TestCase):
    # 2026-12-28 is a Monday; 08:30 America/Chicago is 14:30 UTC (CST).
    def setUp(self):
        self.schedule = make_schedule()
        self.schedule['created_at'] = '2026-12-27T00:00:00+00:00'

    def test_due_at_time_and_within_catch_up_window(self):
        self.assertEqual(ecovacs_schedules.due_occurrence(
            self.schedule, datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc)), '2026-12-28T08:30')
        self.assertEqual(ecovacs_schedules.due_occurrence(
            self.schedule, datetime(2026, 12, 28, 14, 44, tzinfo=timezone.utc)), '2026-12-28T08:30')

    def test_not_due_before_or_after_window_or_on_other_days(self):
        self.assertIsNone(ecovacs_schedules.due_occurrence(
            self.schedule, datetime(2026, 12, 28, 14, 29, tzinfo=timezone.utc)))
        self.assertIsNone(ecovacs_schedules.due_occurrence(
            self.schedule, datetime(2026, 12, 28, 14, 45, tzinfo=timezone.utc)))
        self.assertIsNone(ecovacs_schedules.due_occurrence(  # Tuesday is not scheduled
            self.schedule, datetime(2026, 12, 29, 14, 30, tzinfo=timezone.utc)))

    def test_disabled_and_already_fired_never_fire(self):
        self.schedule['enabled'] = False
        self.assertIsNone(ecovacs_schedules.due_occurrence(
            self.schedule, datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc)))
        self.schedule['enabled'] = True
        self.schedule['last_fired'] = '2026-12-28T08:30'
        self.assertIsNone(ecovacs_schedules.due_occurrence(
            self.schedule, datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc)))

    def test_occurrence_before_creation_never_fires(self):
        self.schedule['created_at'] = '2026-12-28T15:00:00+00:00'  # created after 08:30 local
        self.assertIsNone(ecovacs_schedules.due_occurrence(
            self.schedule, datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc)))

    def test_next_occurrence_skips_to_next_scheduled_day(self):
        upcoming = ecovacs_schedules.next_occurrence(
            self.schedule, datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc))
        self.assertEqual(upcoming.isoformat(), '2026-12-30T08:30:00-06:00')  # Wednesday


class ControlParamsTests(unittest.TestCase):
    def test_maps_each_kind_to_ecovacs_control(self):
        self.assertEqual(ecovacs_schedules.control_params_for_schedule(
            {'action': {'kind': 'full', 'suction': 'max', 'water': 10}}),
            ('start', {'suction': 'max', 'water': 10}))
        self.assertEqual(ecovacs_schedules.control_params_for_schedule(
            {'action': {'kind': 'rooms', 'rooms': ['1'], 'passes': 1}}),
            ('clean_rooms', {'rooms': ['1'], 'passes': 1}))
        self.assertEqual(ecovacs_schedules.control_params_for_schedule(
            {'action': {'kind': 'scenario', 'qcid': '5510'}}), ('scenario', {'qcid': '5510'}))
        self.assertEqual(ecovacs_schedules.control_params_for_schedule(
            {'action': {'kind': 'dock'}}), ('dock', {}))
        self.assertEqual(ecovacs_schedules.control_params_for_schedule(
            {'action': {'kind': 'station', 'station': 'wash_mop'}}),
            ('station', {'station': 'wash_mop'}))


class Request(server.Handler):
    def __init__(self, path, authenticated=True):
        self.path = path
        self.is_authenticated = authenticated
        self.headers = {}
        self.command = 'GET'

    def authenticated(self):
        return self.is_authenticated

    def respond(self, status, payload, content_type='application/json', headers=None):
        return status, payload, content_type

    def respond_asset(self, asset):
        return 200, asset.body, asset.media


class ServerScheduleTests(unittest.TestCase):
    def setUp(self):
        self.state = {'passwordless': True, 'services': [
            {'id': 'bot', 'kind': 'ecovacs', 'email': 'you@example.com', 'password': 'secret'}],
            'poll_intervals': {}, 'ecovacs_schedules': []}
        self._patches = [patch.object(server, 'STATE', self.state)]
        for patcher in self._patches:
            patcher.start()
        self.addCleanup(lambda: [patcher.stop() for patcher in reversed(self._patches)])

    def test_create_list_and_delete_via_handlers(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'DATA', Path(directory)):
            request = Request('/api/ecovacs/schedules?id=bot')
            status, payload, _ = request.post('/api/ecovacs/schedules', {
                'service_id': 'bot', 'name': 'Morning', 'days': ['mon'], 'time': '08:30',
                'timezone': 'America/Chicago', 'action': {'kind': 'full'}})
            self.assertEqual(status, 200)
            schedule_id = payload['schedule']['id']
            status, payload, _ = request.do_GET()
            self.assertEqual(status, 200)
            self.assertEqual([item['id'] for item in payload['schedules']], [schedule_id])
            self.assertIn('next', payload['schedules'][0])
            status, _, _ = request.post('/api/ecovacs/schedules', {'action': 'delete', 'id': schedule_id})
            self.assertEqual(status, 200)
            self.assertEqual(self.state['ecovacs_schedules'], [])

    def test_fires_once_with_no_client_open_and_records_result(self):
        schedule = make_schedule()
        schedule['created_at'] = '2026-12-27T00:00:00+00:00'
        self.state['ecovacs_schedules'] = [schedule]
        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'DATA', Path(directory)), \
                patch.object(server.WORKERS, 'submit', side_effect=lambda fn, *args: fn(*args)), \
                patch.object(server.ecovacs, 'control', return_value='Room clean started.') as control:
            server.run_ecovacs_schedules(datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc))
            control.assert_called_once()
            self.assertEqual(control.call_args.kwargs, {'action': 'clean_rooms',
                'params': {'suction': 'normal', 'water': 20, 'passes': 2, 'rooms': ['2', '1']}})
            self.assertEqual(self.state['ecovacs_schedules'][0]['last_fired'], '2026-12-28T08:30')
            self.assertEqual(self.state['ecovacs_schedules'][0]['last_result'], 'Room clean started.')
            server.run_ecovacs_schedules(datetime(2026, 12, 28, 14, 31, tzinfo=timezone.utc))
            control.assert_called_once()  # claimed occurrence never refires

    def test_failed_fire_records_error_and_stays_claimed(self):
        schedule = make_schedule()
        schedule['created_at'] = '2026-12-27T00:00:00+00:00'
        self.state['ecovacs_schedules'] = [schedule]
        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'DATA', Path(directory)), \
                patch.object(server.WORKERS, 'submit', side_effect=lambda fn, *args: fn(*args)), \
                patch.object(server.ecovacs, 'control', side_effect=RuntimeError('offline')):
            server.run_ecovacs_schedules(datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc))
            stored = self.state['ecovacs_schedules'][0]
            self.assertEqual(stored['last_fired'], '2026-12-28T08:30')
            self.assertIn('did not answer', stored['last_error'])


if __name__ == '__main__':
    unittest.main()
