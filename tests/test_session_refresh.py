"""Offline session-rotation tests against the actual API client, never the cloud."""
import asyncio
from collections import deque
import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import aiohttp


PACKAGE = 'session_refresh_test'
package = types.ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1]
                       / 'custom_components' / 'deerma_water')]
sys.modules[PACKAGE] = package
api = importlib.import_module(PACKAGE + '.api_client')

OLD_ACCESS = 'synthetic-old-access'
OLD_REFRESH = 'synthetic-old-refresh'
NEW_ACCESS = 'synthetic-new-access'
NEW_REFRESH = 'synthetic-new-refresh'
USER_ID = 'synthetic-user'
REGISTRATION = 'synthetic-registration'
READ_PATH = '/api/app/read-only'
RENEW_PATH = '/api/app/session'


def response(method, path, *, code=0, data=None, status=200, error=None):
    return {'method': method, 'path': path, 'status': status,
            'result': {'code': code, 'data': data}, 'error': error}


def rejected_get(path=READ_PATH):
    return response('GET', path, code=401)


def renewed_session(**changes):
    data = {'accessToken': NEW_ACCESS, 'refreshToken': NEW_REFRESH, 'tokenType': 'Bearer'}
    data.update(changes)
    return response('PATCH', RENEW_PATH, data=data)


def successful_get(path=READ_PATH):
    return response('GET', path, data={'ready': True})


class MockResponse:
    def __init__(self, specification):
        self.specification = specification
        self.status = specification['status']

    async def __aenter__(self):
        # Yield even for an immediate result, so concurrent callers can both
        # observe the old token before the shared renewal lock is acquired.
        await asyncio.sleep(0)
        if self.specification['error'] is not None:
            raise self.specification['error']
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientError('synthetic-transport-detail')

    async def json(self):
        return self.specification['result']


class MockHTTP:
    def __init__(self, *responses):
        self.responses = deque(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        path = urlsplit(url).path
        if not self.responses:
            raise AssertionError('Unexpected additional HTTP request')
        expected = self.responses.popleft()
        if (method.upper(), path) != (expected['method'], expected['path']):
            raise AssertionError('Unexpected HTTP method or endpoint')
        self.calls.append({'method': method.upper(), 'path': path,
                           'headers': dict(kwargs['headers']), 'data': kwargs.get('json')})
        return MockResponse(expected)

    @property
    def renewals(self):
        return [call for call in self.calls
                if call['method'] == 'PATCH' and call['path'] == RENEW_PATH]


class SessionRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000.0
        clock = patch.object(api, 'time', types.SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)
        self.saved = Mock()

    def client(self, http, **changes):
        options = {'refresh_token': OLD_REFRESH, 'user_id': USER_ID,
                   'registration_id': REGISTRATION, 'on_session_updated': self.saved}
        options.update(changes)
        return api.DeermaAPIClient(http, OLD_ACCESS, **options)

    def assert_old_pair(self, client):
        self.assertEqual(client.token, OLD_ACCESS)
        self.assertEqual(client.refresh_token, OLD_REFRESH)
        self.saved.assert_not_called()

    async def test_get_401_rotates_once_persists_pair_and_retries_with_new_access(self):
        for status, code in ((401, None), (200, 401), (200, '401')):
            with self.subTest(status=status, code=code):
                self.saved.reset_mock()
                http = MockHTTP(response('GET', READ_PATH, status=status, code=code),
                                renewed_session(), successful_get())
                client = self.client(http)
                self.assertEqual(await client.request('GET', READ_PATH), {'ready': True})
                self.assertEqual([call['method'] for call in http.calls], ['GET', 'PATCH', 'GET'])
                renewal = http.renewals[0]
                self.assertEqual(renewal['data'], {
                    'refreshToken': OLD_REFRESH, 'userID': USER_ID, 'registrationId': REGISTRATION})
                self.assertEqual(renewal['headers']['authorization'], 'Bearer ' + OLD_ACCESS)
                self.assertEqual(http.calls[-1]['headers']['authorization'], 'Bearer ' + NEW_ACCESS)
                self.saved.assert_called_once_with(client.session_data)
                self.assertEqual(client.session_data['refresh_token'], NEW_REFRESH)
                self.assertEqual(client.refresh_count, 1)

    async def test_two_concurrent_401s_share_one_rotation_and_one_persistence_callback(self):
        http = MockHTTP(rejected_get(), rejected_get(), renewed_session(),
                        successful_get(), successful_get())
        client = self.client(http)
        result = await asyncio.wait_for(asyncio.gather(
            client.request('GET', READ_PATH), client.request('GET', READ_PATH)), 1)
        self.assertEqual(result, [{'ready': True}, {'ready': True}])
        self.assertEqual(len(http.renewals), 1)
        self.assertEqual(client.refresh_count, 1)
        self.saved.assert_called_once_with(client.session_data)
        self.assertEqual([call['headers']['authorization'] for call in http.calls[-2:]],
                         ['Bearer ' + NEW_ACCESS] * 2)

    async def test_forbidden_does_not_rotate_session(self):
        for status, code in ((403, None), (200, 403), (200, '403')):
            with self.subTest(status=status, code=code):
                http = MockHTTP(response('GET', READ_PATH, status=status, code=code))
                client = self.client(http)
                with self.assertRaises(api.ForbiddenError) as caught:
                    await client.request('GET', READ_PATH)
                self.assertNotIsInstance(caught.exception, api.AuthError)
                self.assertEqual(len(http.calls), 1)
                self.assert_old_pair(client)

    async def test_optional_total_water_401_does_not_rotate_session(self):
        path = '/api/app/devices/test-only/totalWater'
        http = MockHTTP(rejected_get(path))
        client = self.client(http)
        with self.assertRaises(api.AuthError):
            await client.total_water('test-only')
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.renewals, [])
        self.assert_old_pair(client)

    async def test_transient_renewal_failures_cool_down_sixty_seconds_then_recover(self):
        failures = (
            {'error': aiohttp.ClientConnectionError('synthetic-private-detail')},
            {'error': TimeoutError('synthetic-private-detail')},
            {'status': 503},
            {'code': 503},
        )
        for failure in failures:
            with self.subTest(failure_kind=next(iter(failure))):
                self.saved.reset_mock()
                self.now = 1000.0
                http = MockHTTP(rejected_get(), response('PATCH', RENEW_PATH, **failure),
                                rejected_get(), rejected_get(), renewed_session(), successful_get())
                client = self.client(http)
                with self.assertRaises(api.APIError) as caught:
                    await client.request('GET', READ_PATH)
                self.assertNotIsInstance(caught.exception, api.AuthError)
                self.assertNotIn('synthetic-private-detail', str(caught.exception))
                self.assert_old_pair(client)
                self.now += 59
                with self.assertRaises(api.APIError) as caught:
                    await client.request('GET', READ_PATH)
                self.assertNotIsInstance(caught.exception, api.AuthError)
                self.assertEqual(len(http.renewals), 1)
                self.now += 1
                self.assertEqual(await client.request('GET', READ_PATH), {'ready': True})
                self.assertEqual(len(http.renewals), 2)
                self.saved.assert_called_once_with(client.session_data)

    async def test_refresh_401_is_terminal_without_repeated_cloud_reads_or_rotation(self):
        for status, code in ((401, None), (200, 401)):
            with self.subTest(status=status, code=code):
                http = MockHTTP(rejected_get(), response('PATCH', RENEW_PATH, status=status, code=code))
                client = self.client(http)
                with self.assertRaises(api.AuthError):
                    await client.request('GET', READ_PATH)
                self.now += 1000
                for _ in range(3):
                    with self.assertRaises(api.AuthError):
                        await client.request('GET', READ_PATH)
                self.assertEqual(len(http.calls), 2)
                self.assertEqual(len(http.renewals), 1)
                self.assert_old_pair(client)

    async def test_malformed_refresh_data_never_partially_replaces_old_session(self):
        malformed = (None, {}, {'accessToken': NEW_ACCESS},
                     {'accessToken': 42, 'refreshToken': NEW_REFRESH},
                     {'accessToken': NEW_ACCESS, 'refreshToken': False},
                     {'accessToken': '', 'refreshToken': NEW_REFRESH},
                     *({'accessToken': NEW_ACCESS, 'refreshToken': NEW_REFRESH, 'tokenType': value}
                       for value in (None, 42, [], 'Basic')))
        for data in malformed:
            with self.subTest(data_shape=type(data).__name__):
                http = MockHTTP(rejected_get(), response('PATCH', RENEW_PATH, data=data))
                client = self.client(http)
                with self.assertRaises(api.APIError) as caught:
                    await client.request('GET', READ_PATH)
                self.assertNotIsInstance(caught.exception, api.AuthError)
                self.assert_old_pair(client)
                self.assertEqual(len(http.calls), 2)

    async def test_non_get_requests_are_not_renewed_or_replayed(self):
        for method in ('POST', 'PATCH', 'PUT', 'DELETE'):
            with self.subTest(method=method):
                http = MockHTTP(response(method, '/api/app/test-only-action', code=401))
                client = self.client(http)
                with self.assertRaises(api.AuthError):
                    await client.request(method, '/api/app/test-only-action', data={'test': True})
                self.assertEqual(len(http.calls), 1)
                self.assertEqual(http.renewals, [])
                self.assert_old_pair(client)

    async def test_retried_get_401_does_not_loop_or_replay_rotation(self):
        http = MockHTTP(rejected_get(), renewed_session(), rejected_get())
        client = self.client(http)
        with self.assertRaises(api.AuthError):
            await client.request('GET', READ_PATH)
        self.assertEqual(len(http.calls), 3)
        self.assertEqual(len(http.renewals), 1)
        self.assertEqual(client.token, NEW_ACCESS)
        self.assertEqual(client.refresh_token, NEW_REFRESH)
        self.saved.assert_called_once_with(client.session_data)

    async def test_legacy_entry_without_refresh_context_does_not_guess_refresh_request(self):
        for missing in ({'refresh_token': None}, {'user_id': None}):
            with self.subTest(missing_field=next(iter(missing))):
                http = MockHTTP(rejected_get())
                client = self.client(http, **missing)
                with self.assertRaises(api.AuthError):
                    await client.request('GET', READ_PATH)
                self.assertEqual(len(http.calls), 1)
                self.assertEqual(http.renewals, [])
                self.saved.assert_not_called()

    async def test_persistence_failure_keeps_new_pair_and_retries_save_without_another_rotation(self):
        http = MockHTTP(rejected_get(), renewed_session(), successful_get())
        client = self.client(http)
        self.saved.side_effect = RuntimeError('synthetic-private-callback-detail')
        for expected_calls in (2, 2):
            with self.assertRaises(api.APIError) as caught:
                await client.request('GET', READ_PATH)
            self.assertNotIsInstance(caught.exception, api.AuthError)
            self.assertNotIn('synthetic-private-callback-detail', str(caught.exception))
            self.assertEqual(len(http.calls), expected_calls)
            self.assertEqual(client.token, NEW_ACCESS)
            self.assertEqual(client.refresh_token, NEW_REFRESH)
            self.assertEqual(client.last_refresh_result, 'persistence_failure')
        self.saved.side_effect = None
        self.assertEqual(await client.request('GET', READ_PATH), {'ready': True})
        self.assertEqual(len(http.renewals), 1)
        self.assertEqual(client.refresh_count, 1)
        self.assertEqual(self.saved.call_count, 3)
        self.assertTrue(all(call.args == (client.session_data,) for call in self.saved.call_args_list))
        self.assertEqual(client.last_refresh_result, 'success')

    async def test_concurrent_reader_cannot_skip_pending_persistence_after_rotation(self):
        http = MockHTTP(rejected_get(), rejected_get(), renewed_session(), successful_get())
        client = self.client(http)
        self.saved.side_effect = [RuntimeError('synthetic-private-detail'), None]
        results = await asyncio.wait_for(asyncio.gather(
            client.request('GET', READ_PATH), client.request('GET', READ_PATH),
            return_exceptions=True), 1)
        self.assertEqual(sum(isinstance(value, api.APIError) for value in results), 1)
        self.assertEqual(sum(value == {'ready': True} for value in results), 1)
        self.assertEqual(self.saved.call_count, 2)
        self.assertEqual(len(http.renewals), 1)
        self.assertEqual(len(http.calls), 4)
        self.assertEqual(client.last_refresh_result, 'success')

    async def test_cancelled_refresh_propagates_releases_lock_and_retains_old_pair(self):
        http = MockHTTP(rejected_get(), response('PATCH', RENEW_PATH, error=asyncio.CancelledError()),
                        rejected_get(), rejected_get(), renewed_session(), successful_get())
        client = self.client(http)
        with self.assertRaises(asyncio.CancelledError):
            await client.request('GET', READ_PATH)
        self.assertFalse(client._refresh_lock.locked())
        self.assert_old_pair(client)
        self.now += 59
        with self.assertRaises(api.APIError) as caught:
            await client.request('GET', READ_PATH)
        self.assertNotIsInstance(caught.exception, api.AuthError)
        self.assertEqual(len(http.renewals), 1)
        self.now += 1
        self.assertEqual(await client.request('GET', READ_PATH), {'ready': True})
        self.assertEqual(len(http.renewals), 2)
        self.saved.assert_called_once_with(client.session_data)


if __name__ == '__main__':
    unittest.main()
