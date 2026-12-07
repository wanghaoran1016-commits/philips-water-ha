"""Allowlisted export: no config-entry data, account or cloud response dump."""
from .const import DOMAIN, VERSION
from .protocol import diagnostics_snapshot

async def async_get_config_entry_diagnostics(hass, entry):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    return {'integration_version': VERSION, 'connection_live': coordinator.live,
            'session': {'reauth_requested': coordinator.reauth_requested,
                        'refresh_credential_present': bool(coordinator.api.refresh_token),
                        'can_refresh': coordinator.api.can_refresh,
                        'successful_refreshes_this_run': coordinator.api.refresh_count,
                        'last_refresh_result': coordinator.api.last_refresh_result},
            'control_trace': coordinator.control_trace.snapshot(),
            **diagnostics_snapshot(coordinator.device, coordinator.reported)}
