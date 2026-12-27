"""Dependency update notification tests with mocked PyPI and installed versions."""
import unittest
from unittest.mock import patch

import updates
from server import dismissed_updates, has_ecovacs, updates_payload


def reset_cache():
    updates.CACHE.update({'checked_at': 0.0, 'packages': None, 'error': None})


class RequirementsTests(unittest.TestCase):
    def test_parse_requirements_ignores_comments_and_blank_lines(self):
        text = '# comment\npg8000>=1.31,<2\n\ndeebot-client>=18.7,<19  # trailing\n'
        self.assertEqual(updates.parse_requirements(text),
                         [('pg8000', '>=1.31,<2'), ('deebot-client', '>=18.7,<19')])

    def test_satisfies_handles_the_ranges_used_here(self):
        self.assertTrue(updates.satisfies('18.8.0', '>=18.7,<19'))
        self.assertFalse(updates.satisfies('19.0.0', '>=18.7,<19'))
        self.assertFalse(updates.satisfies('18.6.0', '>=18.7,<19'))
        self.assertTrue(updates.satisfies('1.31.0', '>=1.31,<2'))

    def test_assess_distinguishes_in_range_and_out_of_range(self):
        self.assertEqual(updates.assess('deebot-client', '>=18.7,<19', '18.7.0', '18.8.0')['status'], 'available')
        self.assertEqual(updates.assess('deebot-client', '>=18.7,<19', '18.7.0', '19.0.0')['status'], 'out_of_range')
        self.assertEqual(updates.assess('deebot-client', '>=18.7,<19', '18.7.0', '18.7.0')['status'], 'current')
        self.assertEqual(updates.assess('deebot-client', '>=18.7,<19', None, '18.8.0')['status'], 'not_installed')


class CheckTests(unittest.TestCase):
    def setUp(self):
        reset_cache()

    def test_check_uses_cache_until_forced(self):
        calls = []
        def fetcher(name):
            calls.append(name)
            return '18.8.0'
        with patch('updates.installed_version', return_value='18.7.0'):
            first = updates.check(requirements=[('deebot-client', '>=18.7,<19')], fetcher=fetcher)
            second = updates.check(requirements=[('deebot-client', '>=18.7,<19')], fetcher=fetcher)
            forced = updates.check(force=True, requirements=[('deebot-client', '>=18.7,<19')], fetcher=fetcher)
        self.assertEqual(calls, ['deebot-client', 'deebot-client'])
        self.assertTrue(first['has_update'] and second['has_update'] and forced['has_update'])
        self.assertEqual(first['packages'][0]['latest'], '18.8.0')

    def test_failed_fetch_keeps_last_good_results(self):
        with patch('updates.installed_version', return_value='18.7.0'):
            updates.check(requirements=[('deebot-client', '>=18.7,<19')], fetcher=lambda name: '18.8.0')
            result = updates.check(force=True, requirements=[('deebot-client', '>=18.7,<19')],
                                   fetcher=lambda name: (_ for _ in ()).throw(ValueError('PyPI down')))
        self.assertEqual(result['packages'][0]['latest'], '18.8.0')
        self.assertIn('PyPI down', result['error'])

    def test_visible_updates_hides_dismissed_until_a_newer_version(self):
        packages = [updates.assess('deebot-client', '>=18.7,<19', '18.7.0', '18.8.0'),
                    updates.assess('pg8000', '>=1.31,<2', '1.31.0', '1.31.0')]
        self.assertEqual(len(updates.visible_updates(packages, {})), 1)
        self.assertEqual(updates.visible_updates(packages, {'deebot-client': '18.8.0'}), [])
        newer = [updates.assess('deebot-client', '>=18.7,<19', '18.7.0', '18.9.0')]
        self.assertEqual(len(updates.visible_updates(newer, {'deebot-client': '18.8.0'})), 1)


class ServerGateTests(unittest.TestCase):
    def setUp(self):
        reset_cache()
        self._services = globals()
        import server
        self.server = server
        self._old_services = server.STATE.get('services')
        self._old_dismissed = server.STATE.get('dismissed_updates')

    def tearDown(self):
        if self._old_services is None:
            self.server.STATE.pop('services', None)
        else:
            self.server.STATE['services'] = self._old_services
        if self._old_dismissed is None:
            self.server.STATE.pop('dismissed_updates', None)
        else:
            self.server.STATE['dismissed_updates'] = self._old_dismissed

    def test_updates_are_disabled_without_an_ecovacs_integration(self):
        self.server.STATE['services'] = [{'kind': 'radarr'}]
        self.assertFalse(has_ecovacs())
        payload = updates_payload()
        self.assertFalse(payload['enabled'])
        self.assertEqual(payload['packages'], [])

    def test_updates_payload_applies_persisted_dismissals(self):
        self.server.STATE['services'] = [{'kind': 'ecovacs'}]
        self.server.STATE['dismissed_updates'] = {'deebot-client': '18.8.0'}
        with patch('updates.check', return_value={
                'checked_at': 123.0,
                'packages': [updates.assess('deebot-client', '>=18.7,<19', '18.7.0', '18.8.0')],
                'error': None, 'has_update': True}):
            payload = updates_payload()
        self.assertTrue(payload['enabled'])
        self.assertEqual(payload['visible'], [])
        self.assertEqual(dismissed_updates(), {'deebot-client': '18.8.0'})


if __name__ == '__main__':
    unittest.main()
