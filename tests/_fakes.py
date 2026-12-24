"""Shared test doubles for platform-module unit tests.

These build a lightweight stand-in for ``TrueNASCoordinator`` (a real
``DataUpdateCoordinator`` subclass) so entity classes can be constructed and
exercised without a running ``HomeAssistant`` core instance, mirroring the
``BaseCoordinatorEntity.__init__`` contract (it only stores ``coordinator``
and ``coordinator_context``, no hass access at construction time).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from homeassistant.const import CONF_HOST, CONF_NAME

from custom_components.truenas_ce.coordinator import TrueNASData

DEFAULT_SYSTEM_INFO: dict[str, Any] = {
    "hostname": "truenas.local",
    "system_product": "TrueNAS Mini",
    "system_manufacturer": "iXsystems",
    "version": "TrueNAS-25.10.4",
}


def make_config_entry(
    *,
    name: str = "TrueNAS",
    host: str = "truenas.local",
    entry_id: str = "TrueNAS",
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
) -> SimpleNamespace:
    """Build a minimal stand-in for a ConfigEntry.

    ``entry_id`` defaults to the same string as the default ``name`` so
    identity-based unique_ids/device identifiers (see
    ``entity.resolve_entry_identity``) keep matching pre-existing test
    expectations written against the old name-based format; pass distinct
    ``entry_id``/``data={CONF_SYSTEM_ID: ...}`` values to exercise the
    identity-vs-display-name distinction explicitly.
    """
    entry_data = {CONF_NAME: name, CONF_HOST: host, **(data or {})}
    return SimpleNamespace(
        entry_id=entry_id,
        data=entry_data,
        options=options or {},
        async_get_entry=MagicMock(return_value=None),
    )


def make_coordinator(
    *,
    data: dict[str, Any] | None = None,
    config_entry: SimpleNamespace | None = None,
    api_error: str = "",
    api_scheme: str = "ws",
    host: str = "truenas.local",
    system_data: TrueNASData | None = None,
) -> SimpleNamespace:
    """Build a minimal stand-in for TrueNASCoordinator.

    Only the attributes actually touched by entity.py/sensor.py/binary_sensor.py/
    switch.py/button.py/update.py are provided; add more as new tests need them.
    """
    ds = {"system_info": dict(DEFAULT_SYSTEM_INFO), **(data or {})}
    entry = config_entry or make_config_entry(host=host)
    api = SimpleNamespace(
        query=AsyncMock(return_value=None),
        error=api_error,
        scheme=api_scheme,
    )

    def _known_app_names() -> set[str]:
        """Mirror TrueNASCoordinator.get_known_app_names()'s ds["app"] sourcing."""
        names: set[str] = set()
        for vals in ds.get("app", {}).values():
            if isinstance(vals, dict):
                name = vals.get("name") or vals.get("app_name")
                if isinstance(name, str) and name:
                    names.add(name)
        return names

    return SimpleNamespace(
        data=ds,
        ds=ds,
        config_entry=entry,
        api=api,
        host=host,
        hass=SimpleNamespace(
            config_entries=SimpleNamespace(
                async_get_entry=MagicMock(return_value=None),
                async_update_entry=MagicMock(),
            )
        ),
        last_update_success=True,
        orphaned_statistics=[],
        system_device_id="test-system-device-id",
        async_refresh=AsyncMock(),
        async_request_refresh=AsyncMock(),
        async_refresh_pools=AsyncMock(),
        scrub_lock=asyncio.Lock(),
        async_run_task=AsyncMock(),
        set_optimistic_running=MagicMock(),
        app_transition=MagicMock(return_value=None),
        begin_app_transition=MagicMock(),
        end_app_transition=MagicMock(),
        begin_app_restart=MagicMock(),
        end_app_restart=MagicMock(),
        note_expected_disconnect=MagicMock(),
        async_clear_orphaned_statistics=AsyncMock(),
        async_count_orphans_with_data=AsyncMock(return_value=0),
        raise_migration_rollback_issue=MagicMock(),
        rollback_possible=MagicMock(return_value=False),
        supports_update_run=MagicMock(return_value=False),
        supports_container_api=MagicMock(return_value=False),
        supports_service_control=MagicMock(return_value=False),
        supports_zpool_scrub=MagicMock(return_value=False),
        is_data_path_failing=MagicMock(return_value=False),
        state=SimpleNamespace(stale_endpoints=frozenset()),
        get_known_app_names=MagicMock(side_effect=_known_app_names),
        system_data=system_data or TrueNASData(),
    )
