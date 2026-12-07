"""Real coordinator methods with mocked HA/cloud; no network or device writes."""
import asyncio
import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch


class CoordinatorBase:
    def __init__(self, hass, *args, **kwargs):
        self.hass = hass

    def async_set_updated_data(self, data):
        self.data = data


class UsageAuthenticationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        name = 'auth_coordinator_test'
        package = types.ModuleType(name)
        package.__path__ = [str(Path(__file__).resolve().parents[1]
                               / 'custom_components' / 'deerma_water')]
        coordinator = types.ModuleType('homeassistant.helpers.update_coordinator')
        coordinator.DataUpdateCoordinator = CoordinatorBase
        client = types.ModuleType('homeassistant.helpers.aiohttp_client')
        client.async_get_clientsession = lambda _: None
        exceptions = types.ModuleType('homeassistant.exceptions')
        exceptions.HomeAssistantError = type('HomeAssistantError', (Exception,), {})
        modules = {
            name: package,
            'homeassistant': types.ModuleType('homeassistant'),
            'homeassistant.helpers': types.ModuleType('homeassistant.helpers'),
            'homeassistant.helpers.update_coordinator': coordinator,
            'homeassistant.helpers.aiohttp_client': client,
            'homeassistant.exceptions': exceptions,
        }
        # API and MQTT classes are never invoked. This permits the isolated
        # coordinator tests to run even without HA/aiohttp installed locally.
        if 'aiohttp' not in sys.modules:
            try:
                importlib.import_module('aiohttp')
            except ImportError:
                modules['aiohttp'] = types.ModuleType('aiohttp')
        module_patch = patch.dict(sys.modules, modules)
        module_patch.start()
        self.addCleanup(module_patch.stop)
        self.mod = importlib.import_module(name + '.coordinator')
        self.now = 1000.0
        clock = patch.object(self.mod, 'time', types.SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)
        self.api = types.SimpleNamespace(
            total_water=AsyncMock(return_value={'total': 1}),
            devices=AsyncMock(return_value=[]),
        )
        self.shadow = types.SimpleNamespace(
            ws=types.SimpleNamespace(send_bytes=AsyncMock()),
            prefix='$aws/things/test-only/shadow/',
            on_desired=None,
        )
        self.entry = types.SimpleNamespace(
            data={'device': {}, 'device_id': 'test-only', 'access_token': 'synthetic'},
            async_start_reauth=Mock(),
        )
        with patch.object(self.mod, 'DeermaAPIClient', return_value=self.api), \
                patch.object(self.mod, 'ShadowClient', return_value=self.shadow):
            self.c = self.mod.DeermaCoordinator(object(), self.entry)
        self.c.on_connection(True)
        self.c.on_state({'SetTemp': 202, 'TDS': 6})

    def error(self, status, auth=False):
        error = (self.mod.AuthError if auth else self.mod.APIError)('Synthetic failure')
        error.http_status = status
        error.code = status
        return error

    def assert_reported_connection_preserved(self):
        self.assertTrue(self.c.connected)
        self.assertTrue(self.c.live)
        self.assertEqual(self.c.reported, {'SetTemp': 202, 'TDS': 6})

    async def test_usage_401_valid_session_isolated_without_reauth(self):
        self.api.total_water.side_effect = self.error(401, auth=True)
        result = await self.c._async_update_data()
        self.assertEqual(result, self.c.reported)
        self.assertIsNone(self.c.usage)
        self.api.devices.assert_awaited_once_with()
        self.entry.async_start_reauth.assert_not_called()
        self.assertFalse(self.c.reauth_requested)
        self.assert_reported_connection_preserved()
        self.now += 60
        await self.c._async_update_data()
        self.api.total_water.assert_awaited_once_with('test-only')
        self.api.devices.assert_awaited_once_with()
        self.assertEqual(self.shadow.ws.send_bytes.await_count, 2)

    async def test_two_401s_request_reauth_once_and_stop_rest_even_after_backoff(self):
        self.api.total_water.side_effect = self.error(401, auth=True)
        self.api.devices.side_effect = self.error(401, auth=True)
        await self.c._async_update_data()
        self.assertTrue(self.c.reauth_requested)
        self.c.on_auth()  # A later MQTT failure must share the same guard.
        for _ in range(3):
            self.now += 1000
            self.c.on_state({'TDS': 6})
            await self.c._async_update_data()
        self.api.total_water.assert_awaited_once_with('test-only')
        self.api.devices.assert_awaited_once_with()
        self.entry.async_start_reauth.assert_called_once_with(self.c.hass)
        self.assertEqual(self.shadow.ws.send_bytes.await_count, 4)
        self.assert_reported_connection_preserved()

    async def test_confirmation_forbidden_outage_or_timeout_does_not_reauth(self):
        self.api.total_water.side_effect = self.error(401, auth=True)
        for status in (403, 503, None):
            with self.subTest(status=status):
                self.api.devices.side_effect = self.error(status)
                self.now += 1000
                self.c.on_state({'TDS': 6})
                before = self.api.devices.await_count
                await self.c._async_update_data()
                self.assertEqual(self.api.devices.await_count, before + 1)
                await self.c._async_update_data()
                self.assertEqual(self.api.devices.await_count, before + 1)
                self.entry.async_start_reauth.assert_not_called()
                self.assert_reported_connection_preserved()

    async def test_usage_api_failures_back_off_without_confirmation(self):
        for status in (403, 503, None):
            with self.subTest(status=status):
                self.api.total_water.side_effect = self.error(status)
                self.now += 1000
                self.c.on_state({'TDS': 6})
                before = self.api.total_water.await_count
                await self.c._async_update_data()
                self.now += 60
                await self.c._async_update_data()
                self.assertEqual(self.api.total_water.await_count, before + 1)
                self.api.devices.assert_not_awaited()
                self.entry.async_start_reauth.assert_not_called()
                self.assert_reported_connection_preserved()

    async def test_retry_after_fifteen_minutes_recovers_and_resumes_normal_polling(self):
        self.api.total_water.side_effect = self.error(401, auth=True)
        await self.c._async_update_data()
        self.now += 899
        await self.c._async_update_data()
        self.assertEqual(self.api.total_water.await_count, 1)
        self.now += 1
        self.api.total_water.side_effect = None
        await self.c._async_update_data()
        self.assertEqual(self.api.total_water.await_count, 2)
        self.assertEqual(self.c.usage, {'total': 1})
        self.assertEqual(self.c.usage_seen, self.now)
        self.now += 60
        await self.c._async_update_data()
        self.assertEqual(self.api.total_water.await_count, 3)
        self.api.devices.assert_awaited_once_with()

    async def test_mqtt_auth_failure_skips_rest_but_keeps_reported_state(self):
        self.c.on_auth()
        await self.c._async_update_data()
        self.api.total_water.assert_not_awaited()
        self.api.devices.assert_not_awaited()
        self.entry.async_start_reauth.assert_called_once_with(self.c.hass)
        self.assert_reported_connection_preserved()

    async def test_overlapping_updates_share_one_failed_usage_and_confirmation(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def rejected_usage(_):
            started.set()
            await release.wait()
            raise self.error(401, auth=True)

        self.api.total_water.side_effect = rejected_usage
        first = asyncio.create_task(self.c._async_update_data())
        await started.wait()
        second = asyncio.create_task(self.c._async_update_data())
        release.set()
        results = await asyncio.gather(first, second)
        self.assertEqual(results, [self.c.reported, self.c.reported])
        self.api.total_water.assert_awaited_once_with('test-only')
        self.api.devices.assert_awaited_once_with()
        self.entry.async_start_reauth.assert_not_called()
        self.assert_reported_connection_preserved()


if __name__ == '__main__':
    unittest.main()
