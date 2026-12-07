"""Philips Water Health community integration, derived from hlhk2017."""
from homeassistant.const import Platform
from .const import DOMAIN
from .coordinator import DeermaCoordinator
from .protocol import device_id

PLATFORMS = [Platform.SELECT, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SWITCH]

async def async_setup_entry(hass, entry):
    coordinator = DeermaCoordinator(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    coordinator.async_set_updated_data({})
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        coordinator.shadow.start()
    except Exception:
        await coordinator.shadow.stop()
        hass.data[DOMAIN].pop(entry.entry_id, None)
        raise
    return True

async def async_unload_entry(hass, entry):
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.shadow.stop()
        return True
    return False

async def async_migrate_entry(hass, entry):
    if entry.version > 2: return False
    if entry.version == 1:
        devices = entry.data.get('devices', [])
        identifier = entry.data.get('device_id')
        selected = next((d for d in devices if device_id(d) == identifier), None)
        token = entry.data.get('access_token')
        if not selected or not isinstance(token, str) or not token: return False
        # Retain vendor-issued session credentials, never a login password.
        session = {'access_token': entry.data['access_token']}
        refresh = entry.data.get('refresh_token')
        if isinstance(refresh, str) and refresh:
            session['refresh_token'] = refresh
        for key in ('user_id', 'registration_id'):
            value = entry.data.get(key)
            if isinstance(value, str) and value:
                session[key] = value
        hass.config_entries.async_update_entry(entry, version=2, unique_id=identifier,
            data={'device_id': identifier, 'device': selected, **session})
    return True
