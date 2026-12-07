"""Offline session persistence and migration tests; no HA/cloud/device requests.

The synchronous helper contract was checked against HA core 2026.10.1,
homeassistant/config_entries.py:3677-3732. ``data`` replaces entry data;
the real helper schedules reload and returns the reauth-successful abort.
The small stub below records this boundary; it does not claim to run HA.
"""
from copy import deepcopy
import importlib
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch


PACKAGE = Path(__file__).resolve().parents[1] / 'custom_components' / 'deerma_water'


class FlowBoundary:
    def __init_subclass__(cls, **kwargs):
        pass

    def async_show_form(self, **kwargs):
        return {'type': 'form', **kwargs}

    def async_update_reload_and_abort(self, entry, *, data):
        # A keyword-only full replacement, deliberately not data_updates.
        self.helper_calls.append((entry, data))
        return self.helper_result

    def async_create_entry(self, *, title, data):
        return {'type': 'create_entry', 'title': title, 'data': data}


class SessionFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        name = 'session_flow_test'
        spec = importlib.util.spec_from_file_location(
            name, PACKAGE / '__init__.py', submodule_search_locations=[str(PACKAGE)])
        package = importlib.util.module_from_spec(spec)
        ha = types.ModuleType('homeassistant')
        ha.config_entries = types.SimpleNamespace(ConfigFlow=FlowBoundary)
        const = types.ModuleType('homeassistant.const')
        const.Platform = types.SimpleNamespace(SELECT='select', SENSOR='sensor',
                                              BUTTON='button', SWITCH='switch')
        client = types.ModuleType('homeassistant.helpers.aiohttp_client')
        client.async_get_clientsession = Mock(return_value=None)
        coordinator = types.ModuleType(name + '.coordinator')
        coordinator.DeermaCoordinator = Mock()
        modules = patch.dict(sys.modules, {
            name: package,
            name + '.coordinator': coordinator,
            'homeassistant': ha,
            'homeassistant.const': const,
            'homeassistant.helpers': types.ModuleType('homeassistant.helpers'),
            'homeassistant.helpers.aiohttp_client': client,
        })
        modules.start()
        self.addCleanup(modules.stop)
        spec.loader.exec_module(package)
        self.integration = package
        self.module = importlib.import_module(name + '.config_flow')
        self.api_module = importlib.import_module(name + '.api_client')
        self.flow = self.module.ConfigFlow()
        self.flow.helper_calls = []
        self.flow.helper_result = {'type': 'abort', 'reason': 'reauth_successful'}
        self.flow.async_set_unique_id = AsyncMock()
        self.flow._abort_if_unique_id_configured = Mock()
        self.selected = {'id': 'synthetic-device-a', 'deviceNickname': '测试净饮机'}
        self.flow.devices = [self.selected]
        self.flow.api = self.module.DeermaAPIClient(None, 'synthetic-old-access',
                                                    refresh_token='synthetic-old-refresh')
        self.entry = types.SimpleNamespace(
            entry_id='synthetic-entry-id', unique_id='synthetic-device-a', version=2,
            title='原有设备标题', options={'scan_interval': 70},
            data={
                'device_id': 'synthetic-device-a',
                'device': {'id': 'synthetic-device-a', 'deviceNickname': '旧名称'},
                'access_token': 'synthetic-old-access',
                'refresh_token': 'synthetic-old-refresh',
                'user_id': 'synthetic-old-user',
                'registration_id': 'synthetic-old-registration',
                'future_setting': {'enabled': True, 'value': 0},
                'password': 'synthetic-discard-password',
                'phone': 'synthetic-discard-phone',
                'pin': 'synthetic-discard-pin',
            },
        )
        self.manager = types.SimpleNamespace(
            async_update_entry=Mock(), async_get_entry=Mock(return_value=self.entry))
        self.hass = types.SimpleNamespace(config_entries=self.manager)
        self.flow.hass = self.hass

    async def login_response(self, response):
        # Exercise real login response parsing without a transport/session.
        self.flow.api.request = AsyncMock(return_value=response)
        with patch.object(self.api_module.secrets, 'token_hex', return_value='synthetic-new-registration'):
            await self.flow.api.login('+8613800000000', 'synthetic-pin', 'captcha')
        self.flow.api.request.assert_awaited_once()
        self.assertEqual(self.flow.api.registration_id,
                         self.flow.api.request.call_args.kwargs['data']['registrationId'],
                         'persist the identifier actually used for this login')

    async def test_reauth_rotates_credentials_and_preserves_entry_and_unknown_settings(self):
        self.flow.reauth_entry = self.entry
        original = deepcopy(vars(self.entry))
        await self.login_response({'accessToken': 'synthetic-new-access',
                                   'refreshToken': 'synthetic-new-refresh',
                                   'userID': 'synthetic-new-user'})
        result = await self.flow.async_step_device({'device_id': 'synthetic-device-a'})
        self.assertIs(result, self.flow.helper_result, 'synchronous helper result must be returned directly')
        self.assertEqual(len(self.flow.helper_calls), 1)
        entry, data = self.flow.helper_calls[0]
        self.assertIs(entry, self.entry, 'reauth must update the existing config entry')
        self.assertEqual(data, {
            'device_id': 'synthetic-device-a', 'device': self.selected,
            'access_token': 'synthetic-new-access', 'refresh_token': 'synthetic-new-refresh',
            'user_id': 'synthetic-new-user', 'registration_id': 'synthetic-new-registration',
            'future_setting': {'enabled': True, 'value': 0},
        })
        self.assertEqual(vars(self.entry), original, 'prepare replacement without mutating the original data')
        self.flow.async_set_unique_id.assert_not_awaited()
        self.flow._abort_if_unique_id_configured.assert_not_called()
        self.manager.async_update_entry.assert_not_called()

    async def test_reauth_without_new_refresh_removes_old_refresh_in_full_replacement(self):
        for response in ({'accessToken': 'synthetic-new-access'},
                         {'accessToken': 'synthetic-new-access', 'refreshToken': ''},
                         {'accessToken': 'synthetic-new-access', 'refreshToken': None}):
            with self.subTest(response_keys=list(response), refresh=response.get('refreshToken')):
                self.flow.reauth_entry = self.entry
                self.flow.api.refresh_token = 'synthetic-old-refresh'
                self.flow.helper_calls.clear()
                await self.login_response(response)
                result = await self.flow.async_step_device({'device_id': 'synthetic-device-a'})
                self.assertIs(result, self.flow.helper_result)
                data = self.flow.helper_calls[0][1]
                self.assertNotIn('refresh_token', data)
                self.assertEqual(data['access_token'], 'synthetic-new-access')
                self.assertEqual(data['future_setting'], self.entry.data['future_setting'])
                self.assertFalse({'phone', 'password', 'pin'} & data.keys())

    async def test_initial_setup_stores_only_selected_device_and_vendor_session(self):
        self.flow.phone = '+8613800000000'
        await self.login_response({'accessToken': 'synthetic-new-access',
                                   'refreshToken': 'synthetic-new-refresh',
                                   'userID': 'synthetic-new-user',
                                   'unrelatedResponseField': 'must-not-be-stored'})
        result = await self.flow.async_step_device({'device_id': 'synthetic-device-a'})
        self.assertEqual(result, {'type': 'create_entry', 'title': '测试净饮机', 'data': {
            'device_id': 'synthetic-device-a', 'device': self.selected,
            'access_token': 'synthetic-new-access', 'refresh_token': 'synthetic-new-refresh',
            'user_id': 'synthetic-new-user', 'registration_id': 'synthetic-new-registration',
        }})
        self.flow.async_set_unique_id.assert_awaited_once_with('synthetic-device-a')
        self.flow._abort_if_unique_id_configured.assert_called_once_with()
        self.assertEqual(self.flow.helper_calls, [])

    async def test_login_uses_user_id_from_userID_and_not_enduser_id(self):
        await self.login_response({'accessToken': 'synthetic-new-access',
                                   'refreshToken': 'synthetic-new-refresh',
                                   'userID': 'synthetic-session-user',
                                   'enduser_id': 'synthetic-unrelated-legacy-user'})
        self.assertEqual(self.flow.api.user_id, 'synthetic-session-user')
        self.assertEqual(self.flow.api.session_data['user_id'], 'synthetic-session-user')
        self.assertNotIn('enduser_id', self.flow.api.session_data)
        for user in (None, '', False, 123):
            with self.subTest(user_type=type(user).__name__):
                self.flow.api.user_id = 'synthetic-old-user'
                await self.login_response({'accessToken': 'synthetic-new-access',
                                           'refreshToken': 'synthetic-new-refresh',
                                           'userID': user,
                                           'enduser_id': 'synthetic-not-a-fallback'})
                self.assertIsNone(self.flow.api.user_id)
                self.assertNotIn('user_id', self.flow.api.session_data)
                self.assertFalse(self.flow.api.can_refresh)

    async def test_missing_new_session_identifiers_remove_old_entry_identifiers(self):
        self.flow.reauth_entry = self.entry
        await self.login_response({'accessToken': 'synthetic-new-access',
                                   'refreshToken': 'synthetic-new-refresh',
                                   'enduser_id': 'synthetic-not-the-renewal-user'})
        result = await self.flow.async_step_device({'device_id': 'synthetic-device-a'})
        self.assertIs(result, self.flow.helper_result)
        data = self.flow.helper_calls[-1][1]
        self.assertNotIn('user_id', data)
        self.assertEqual(data['registration_id'], 'synthetic-new-registration')
        self.assertNotEqual(data['registration_id'], self.entry.data['registration_id'])
        # The flow also accepts a vendor-session object without optional
        # registration metadata; never merge an old session's ID into it.
        self.flow.api.registration_id = None
        await self.flow.async_step_device({'device_id': 'synthetic-device-a'})
        data = self.flow.helper_calls[-1][1]
        self.assertFalse({'user_id', 'registration_id'} & data.keys())
        self.assertEqual(data['future_setting'], self.entry.data['future_setting'])
        self.assertEqual(self.entry.data['user_id'], 'synthetic-old-user')

    async def test_different_device_cannot_rebind_existing_entry(self):
        self.flow.reauth_entry = self.entry
        self.flow.devices.append({'id': 'synthetic-device-b', 'name': '另一设备'})
        original = deepcopy(vars(self.entry))
        result = await self.flow.async_step_device({'device_id': 'synthetic-device-b'})
        self.assertEqual(result['step_id'], 'device')
        self.assertEqual(result['errors'], {'base': 'wrong_device'})
        self.assertEqual(self.flow.helper_calls, [])
        self.assertEqual(vars(self.entry), original)
        self.flow.async_set_unique_id.assert_not_awaited()

    async def test_unlisted_device_is_rejected_before_any_entry_update(self):
        self.flow.reauth_entry = self.entry
        self.flow.devices = []
        result = await self.flow.async_step_device({'device_id': 'synthetic-device-a'})
        self.assertEqual(result['errors'], {'base': 'no_devices'})
        self.assertEqual(self.flow.helper_calls, [])
        self.manager.async_update_entry.assert_not_called()

    async def test_reauth_resolves_the_context_entry_without_creating_a_replacement(self):
        self.flow.context = {'entry_id': self.entry.entry_id}
        result = await self.flow.async_step_reauth(self.entry.data)
        self.manager.async_get_entry.assert_called_once_with('synthetic-entry-id')
        self.assertIs(self.flow.reauth_entry, self.entry)
        self.assertEqual(result['step_id'], 'user')
        self.assertEqual(self.flow.helper_calls, [])

    def legacy_entry(self, **changes):
        return types.SimpleNamespace(entry_id='synthetic-legacy-entry', version=1, data={
            'device_id': 'synthetic-device-a',
            'devices': [self.selected, {'id': 'synthetic-device-b'}],
            'access_token': 'synthetic-legacy-access',
            'refresh_token': 'synthetic-legacy-refresh',
            'password': 'synthetic-discard-password', 'phone': 'synthetic-discard-phone',
            'pin': 'synthetic-discard-pin', **changes,
        })

    async def test_v1_migration_retains_refresh_but_removes_login_credentials_and_other_devices(self):
        entry = self.legacy_entry()
        original = deepcopy(entry.data)
        self.assertTrue(await self.integration.async_migrate_entry(self.hass, entry))
        self.manager.async_update_entry.assert_called_once_with(entry, version=2,
            unique_id='synthetic-device-a', data={
                'device_id': 'synthetic-device-a', 'device': self.selected,
                'access_token': 'synthetic-legacy-access',
                'refresh_token': 'synthetic-legacy-refresh',
            })
        self.assertEqual(entry.entry_id, 'synthetic-legacy-entry')
        self.assertEqual(entry.data, original)

    async def test_v1_migration_omits_missing_or_invalid_refresh_credentials(self):
        for refresh in (None, '', False, 123, {'unexpected': 'value'}):
            with self.subTest(refresh_type=type(refresh).__name__):
                self.manager.async_update_entry.reset_mock()
                entry = self.legacy_entry(refresh_token=refresh)
                self.assertTrue(await self.integration.async_migrate_entry(self.hass, entry))
                data = self.manager.async_update_entry.call_args.kwargs['data']
                self.assertEqual(set(data), {'device_id', 'device', 'access_token'})
                self.assertEqual(data['access_token'], 'synthetic-legacy-access')

    async def test_v1_migration_retains_valid_renewal_identifiers_without_guessing_missing_values(self):
        entry = self.legacy_entry(user_id='synthetic-legacy-user',
                                  registration_id='synthetic-legacy-registration')
        self.assertTrue(await self.integration.async_migrate_entry(self.hass, entry))
        data = self.manager.async_update_entry.call_args.kwargs['data']
        self.assertEqual(data['user_id'], 'synthetic-legacy-user')
        self.assertEqual(data['registration_id'], 'synthetic-legacy-registration')
        for invalid in (None, '', False, 123):
            with self.subTest(invalid_type=type(invalid).__name__):
                entry = self.legacy_entry(user_id=invalid, registration_id=invalid,
                                          enduser_id='synthetic-not-a-fallback')
                self.assertTrue(await self.integration.async_migrate_entry(self.hass, entry))
                data = self.manager.async_update_entry.call_args.kwargs['data']
                self.assertFalse({'user_id', 'registration_id', 'enduser_id'} & data.keys())

    async def test_invalid_legacy_binding_or_access_token_cannot_migrate(self):
        for changes in ({'devices': [{'id': 'synthetic-device-b'}]}, {'access_token': ''},
                        {'access_token': None}):
            with self.subTest(changes=changes):
                entry = self.legacy_entry(**changes)
                self.assertFalse(await self.integration.async_migrate_entry(self.hass, entry))
        self.manager.async_update_entry.assert_not_called()

    async def test_current_entry_is_unchanged_and_future_versions_are_rejected(self):
        original = deepcopy(vars(self.entry))
        self.assertTrue(await self.integration.async_migrate_entry(self.hass, self.entry))
        self.assertEqual(vars(self.entry), original)
        for version in (3, 99):
            self.entry.version = version
            self.assertFalse(await self.integration.async_migrate_entry(self.hass, self.entry))
        self.manager.async_update_entry.assert_not_called()


if __name__ == '__main__':
    unittest.main()
