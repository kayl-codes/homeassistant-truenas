"""Unit tests for the pure/self-contained helpers and mockable logic in
coordinator.py.

Like ``config_flow.py``, this module uses relative imports and must be loaded
as a real package module. ``TrueNASCoordinator`` normally requires a running
Home Assistant (``__init__`` builds a real ``DataUpdateCoordinator``), which
``pytest-homeassistant-custom-component`` would be needed for -- unusable on
this repo's Windows dev machine (see the memory note on that incompatibility).
Instead, instance methods here are tested by constructing a bare instance via
``TrueNASCoordinator.__new__`` and setting only the attributes each method
under test actually touches, mirroring the Mock/AsyncMock approach already
used for ``TrueNASConfigFlow``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aiotruenas import (
    InterfaceTraffic,
    NetworkInterface,
    SystemInfo,
    SystemStats,
    TrueNASState,
)
from aiotruenas.exceptions import (
    TrueNASCallError,
    TrueNASConnectionError,
    TrueNASMalformedResponseError,
)
from homeassistant.const import (
    CONF_API_KEY,
    CONF_HOST,
    CONF_NAME,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from custom_components.truenas_ce import coordinator as coordinator_module
from custom_components.truenas_ce.app_watchdog import AppWatchdog
from custom_components.truenas_ce.const import (
    BEHAVIOR_SKIP_DISABLED_CRONJOBS,
    CONF_BEHAVIORS,
    CONF_MONITORED_GROUPS,
    CONF_POLL_INTERVAL,
    CONF_SNAPSHOT_RETENTION_DAYS,
    CONF_STATISTICS_CLEANUP_IGNORED,
    DEFAULT_DEVICE_NAME,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    ERR_CONNECTION_REFUSED,
    LEGACY_DOMAIN,
    MIGRATION_LEGACY_ENTRY_ID,
    MIGRATION_RECORDS,
    MONITOR_GROUP_CLOUDSYNC,
    MONITOR_GROUP_CONTAINERS,
    MONITOR_GROUP_CRONJOBS,
    MONITOR_GROUP_DATASETS,
    MONITOR_GROUP_DIRECTORY_SERVICES,
    MONITOR_GROUP_REPLICATION,
    MONITOR_GROUP_RSYNC,
    MONITOR_GROUP_SNAPSHOTS,
    MONITOR_GROUP_UPS,
    MONITOR_GROUP_VMS,
)
from custom_components.truenas_ce.coordinator import (
    SubscriptionCircuitBreaker,
    TrueNASCoordinator,
    TrueNASData,
    _count_statistics_with_data,
    _is_truenas_sensor_id,
    _PushSourceState,
)
from custom_components.truenas_ce.sensor_types import DEVICE_ATTRIBUTES_ALERTS


def _bare_coordinator() -> TrueNASCoordinator:
    """Build a TrueNASCoordinator without running its hass-dependent __init__."""
    coord = TrueNASCoordinator.__new__(TrueNASCoordinator)
    coord._app_stats_event_name = None
    coord._app_stats_sub_id = None
    coord._alerts_sub_id = None
    coord._alerts_push_consumer = None
    coord._alerts_breaker = SubscriptionCircuitBreaker()
    coord._legacy_code_installed = None
    coord._service_push = _PushSourceState()
    coord._pool_push = _PushSourceState()
    coord._cloudsync_push = _PushSourceState()
    coord._replication_push = _PushSourceState()
    coord._rsync_push = _PushSourceState()
    coord._vm_push = _PushSourceState()
    coord._container_push = _PushSourceState()
    coord._app_push = _PushSourceState()
    coord._app_upgrade_jobs_adopted = False
    coord._app_transitions = {}
    coord._app_restart_holds = {}
    coord.app_watchdog = AppWatchdog()
    # No boot grace: the app watchdog acts from the first poll in these tests.
    coord._watchdog_started = float("-inf")
    coord.orphaned_statistics = []
    coord.last_updatecheck_update = datetime(1970, 1, 1, tzinfo=UTC)
    coord.last_snapshot_cleanup = datetime(1970, 1, 1, tzinfo=UTC)
    coord._snapshot_cleanup_failing = False
    coord._snapshot_delete_failed = set()
    coord._snapshot_cleanup_task = None
    coord._snapshot_cleanup_stopped = False
    coord.host = "truenas.local"
    coord._api_key = "test-api-key"
    coord._version = None
    coord._version_parse_warned = False
    coord._username_unknown = False
    coord._poisoned_certificate_commons = set()
    coord._systemstats_stale_graphs_logged = frozenset()
    coord._system_info = None
    coord._system_info_stale = False
    coord._interface_stale = False
    coord._network_interfaces = {}
    coord._system_stats = None
    coord._job_failing = set()
    coord._job_permission_denied = set()
    coord._connection_failing = False
    coord._connection_failing_error = None
    coord._connection_failing_reason = None
    coord._expected_disconnect_reason = None
    coord._expected_disconnect_deadline = None
    coord.hass = SimpleNamespace(
        data={}, config=SimpleNamespace(components=set()), is_running=True
    )
    coord.config_entry = SimpleNamespace(
        entry_id="test-entry",
        data={
            CONF_HOST: "truenas.local",
            CONF_API_KEY: "test-api-key",
            CONF_VERIFY_SSL: True,
        },
        options={},
        # Eager like Home Assistant's own: runs up to its first suspension.
        async_create_background_task=lambda hass, coro, name: (
            asyncio.eager_task_factory(asyncio.get_running_loop(), coro)
        ),
    )
    return coord


# ---------------------------
#   _is_truenas_sensor_id
# ---------------------------
def test_is_truenas_sensor_id_matches_device_slug_token() -> None:
    slug = slugify(DEFAULT_DEVICE_NAME)
    assert _is_truenas_sensor_id(f"sensor.{slug}_cpu_usage", slug) is True
    assert _is_truenas_sensor_id(f"sensor.system_{slug}_uptime", slug) is True
    assert _is_truenas_sensor_id(f"sensor.{slug}viacfnoauth_cpu", slug) is True


def test_is_truenas_sensor_id_rejects_other_domains() -> None:
    slug = slugify(DEFAULT_DEVICE_NAME)
    assert _is_truenas_sensor_id("sensor.unrelated_integration_temp", slug) is False


def test_is_truenas_sensor_id_rejects_non_sensor_entities() -> None:
    slug = slugify(DEFAULT_DEVICE_NAME)
    assert _is_truenas_sensor_id(f"binary_sensor.{slug}_online", slug) is False


def test_is_truenas_sensor_id_unaffected_by_domain_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: matching used to depend on DOMAIN/LEGACY_DOMAIN, which broke
    since the 2.0.0 CE rename because DOMAIN ("truenas_ce") contains an
    underscore and can never appear whole inside an underscore-split token.
    The fix matches the device-name slug instead -- the same string real
    entity ids are slugged from -- so behavior no longer depends on
    DOMAIN/LEGACY_DOMAIN at all, even if both constants are ever renamed or
    removed (e.g. a future HA Core submission dropping the "_ce" suffix).
    """
    monkeypatch.setattr(coordinator_module, "DOMAIN", "something_else_entirely")
    monkeypatch.setattr(coordinator_module, "LEGACY_DOMAIN", "unrelated")
    assert _is_truenas_sensor_id("sensor.truenas_cpu_usage", "truenas") is True


def test_is_truenas_sensor_id_scoped_to_this_entrys_device_slug() -> None:
    """Regression (#61): a global slug match flagged every entry's orphans on
    multi-entry installs. Each entry must only match its own device slug.
    """
    assert (
        _is_truenas_sensor_id("sensor.truenas_nuc13_cpu_usage", "truenas_nuc13") is True
    )
    assert (
        _is_truenas_sensor_id("sensor.truenas_x11dpu_cpu_usage", "truenas_nuc13")
        is False
    )


def test_is_truenas_sensor_id_rejects_empty_device_slug() -> None:
    """An empty slug (e.g. a blank device name) must never match every id."""
    assert _is_truenas_sensor_id("sensor.truenas_nuc13_cpu_usage", "") is False


# ---------------------------
#   _is_group_monitored
# ---------------------------
def test_is_group_monitored_true_when_in_options() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_VMS]}
    assert coord._is_group_monitored(MONITOR_GROUP_VMS) is True


def test_is_group_monitored_false_when_absent() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    assert coord._is_group_monitored(MONITOR_GROUP_VMS) is False


# ---------------------------
#   set_optimistic_running
# ---------------------------
def test_set_optimistic_running_sets_state_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"vm": {"1": {"state": "STOPPED"}}}
    coord.async_update_listeners = MagicMock()
    coord.set_optimistic_running("vm", "1")
    assert coord.ds["vm"]["1"]["state"] == "RUNNING"
    coord.async_update_listeners.assert_called_once()


def test_set_optimistic_running_noop_for_unknown_object_id() -> None:
    coord = _bare_coordinator()
    coord.ds = {"vm": {"1": {"state": "STOPPED"}}}
    coord.async_update_listeners = MagicMock()
    coord.set_optimistic_running("vm", "does-not-exist")
    assert coord.ds["vm"]["1"]["state"] == "STOPPED"
    coord.async_update_listeners.assert_not_called()


def test_set_optimistic_running_matches_int_object_id_against_str_keyed_ds() -> None:
    """Migrated endpoints (rsynctask, replication, snapshottask, scrub, ...)
    pass the raw ``id`` field from entity data, which is still int-typed at
    the API level, while self.ds is str-keyed end to end (see
    ``_as_str_keyed``) -- the lookup must convert, not fail to match."""
    coord = _bare_coordinator()
    coord.ds = {"rsynctask": {"1": {"state": "STOPPED"}}}
    coord.async_update_listeners = MagicMock()
    coord.set_optimistic_running("rsynctask", 1)
    assert coord.ds["rsynctask"]["1"]["state"] == "RUNNING"
    coord.async_update_listeners.assert_called_once()


# ---------------------------
#   async_run_task
# ---------------------------
async def test_async_run_task_marks_running_on_success() -> None:
    coord = _bare_coordinator()
    coord.ds = {"rsynctask": {"1": {"state": "STOPPED"}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=42)
    coord.api.error = ""
    coord.async_update_listeners = MagicMock()
    await coord.async_run_task("rsynctask.run", "1", "rsynctask")
    assert coord.ds["rsynctask"]["1"]["state"] == "RUNNING"


async def test_async_run_task_raises_and_skips_optimistic_state_on_failure() -> None:
    coord = _bare_coordinator()
    coord.ds = {"rsynctask": {"1": {"state": "STOPPED"}}}
    coord.host = "truenas.local"
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=None)
    coord.api.error = "ERR_LOST_QUERY"
    coord.async_update_listeners = MagicMock()
    with pytest.raises(HomeAssistantError) as exc_info:
        await coord.async_run_task("rsynctask.run", "1", "rsynctask")
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "run_task_failed"
    assert exc_info.value.translation_placeholders == {
        "host": "truenas.local",
        "error": "ERR_LOST_QUERY",
    }
    assert coord.ds["rsynctask"]["1"]["state"] == "STOPPED"
    coord.async_update_listeners.assert_not_called()


# ---------------------------
#   _parse_version
# ---------------------------
def test_parse_version_extracts_major_minor() -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"version": "TrueNAS-SCALE-25.04.1"}}
    coord._parse_version()
    assert coord._version == (25, 4)


@pytest.mark.parametrize("version", ["not-a-version-string", "unknown", "", None])
def test_parse_version_unparseable_stays_unknown_and_warns_once(
    version: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"version": version}}
    with caplog.at_level(logging.WARNING):
        coord._parse_version()
        coord._parse_version()
    assert coord._version is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "assuming the newest API for update" in warnings[0].getMessage()


def test_parse_version_keeps_last_known_on_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _bare_coordinator()
    coord._version = (25, 10)
    coord.ds = {"system_info": {"version": "garbage"}}
    with caplog.at_level(logging.WARNING):
        coord._parse_version()
    assert coord._version == (25, 10)
    assert "keeping the last known version 25.10" in caplog.text
    # The last known version keeps driving the gates -- no fail-forward.
    assert coord.supports_update_run() is True
    assert coord.supports_container_api() is False
    assert coord.supports_service_control() is False


def test_parse_version_success_rearms_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"version": "garbage"}}
    with caplog.at_level(logging.INFO):
        coord._parse_version()
        coord.ds = {"system_info": {"version": "26.0.1"}}
        coord._parse_version()
        assert coord._version == (26, 0)
        coord.ds = {"system_info": {"version": "garbage"}}
        coord._parse_version()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "keeping the last known version 26.0" in warnings[1].getMessage()
    assert "TrueNAS version detection recovered: 26.0" in caplog.text
    assert coord._version == (26, 0)


def test_parse_version_success_without_prior_failure_logs_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"version": "25.10.1"}}
    with caplog.at_level(logging.INFO):
        coord._parse_version()
    assert coord._version == (25, 10)
    assert "recovered" not in caplog.text


def test_version_gates_when_version_unknown() -> None:
    coord = _bare_coordinator()
    coord._version = None
    assert coord.supports_update_run() is True
    assert coord.supports_service_control() is True
    # Containers follow aiotruenas' own legacy fallback for an unknown version.
    assert coord.supports_container_api() is False


def test_supports_update_run_from_25_10() -> None:
    coord = _bare_coordinator()
    coord._version = (25, 4)
    assert coord.supports_update_run() is False
    coord._version = (25, 10)
    assert coord.supports_update_run() is True
    coord._version = (26, 0)
    assert coord.supports_update_run() is True
    coord._version = (24, 10)
    assert coord.supports_update_run() is False


def test_supports_zpool_scrub_from_27_0() -> None:
    """zpool.scrub.run exists from TrueNAS 27.0 (#268)."""
    coord = _bare_coordinator()
    coord._version = (26, 0)
    assert coord.supports_zpool_scrub() is False
    coord._version = (27, 0)
    assert coord.supports_zpool_scrub() is True
    coord._version = (27, 1)
    assert coord.supports_zpool_scrub() is True
    coord._version = (26, 99)
    assert coord.supports_zpool_scrub() is False
    coord._version = (28, 0)
    assert coord.supports_zpool_scrub() is True
    coord._version = (25, 10)
    assert coord.supports_zpool_scrub() is False


def test_supports_zpool_scrub_keeps_legacy_method_when_version_unknown() -> None:
    coord = _bare_coordinator()
    coord._version = None
    assert coord.supports_zpool_scrub() is False


# ---------------------------
#   rollback_possible / issue-id builders
# ---------------------------
def test_rollback_possible_false_when_domain_is_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coord = _bare_coordinator()
    monkeypatch.setattr(coordinator_module, "DOMAIN", LEGACY_DOMAIN)
    assert coord.rollback_possible() is False


def test_rollback_possible_true_when_legacy_entry_exists() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.data = {MIGRATION_LEGACY_ENTRY_ID: "legacy-id-1"}
    coord.hass = MagicMock()
    coord.hass.config_entries.async_get_entry.return_value = MagicMock()
    assert coord.rollback_possible() is True


def test_rollback_possible_false_when_no_legacy_id_recorded() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.data = {}
    coord.hass = MagicMock()
    assert coord.rollback_possible() is False


def test_rollback_possible_false_when_legacy_code_missing() -> None:
    """Entry left behind by a HACS-only uninstall can't be rolled back to (#201)."""
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.data = {MIGRATION_LEGACY_ENTRY_ID: "legacy-id-1"}
    coord.hass = MagicMock()
    coord.hass.config_entries.async_get_entry.return_value = MagicMock()
    coord._legacy_code_installed = False
    assert coord.rollback_possible() is False


# ---------------------------
#   _async_update_legacy_entry_issue (#201)
# ---------------------------
_OLD_NAS = SimpleNamespace(entry_id="legacy-1", title="Old NAS")


def _legacy_issue_coordinator(legacy_entry: object | None) -> TrueNASCoordinator:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.data = {MIGRATION_LEGACY_ENTRY_ID: "legacy-1"}
    coord.hass = MagicMock()
    coord.hass.config_entries.async_get_entry.return_value = legacy_entry
    return coord


async def test_legacy_entry_issue_raised_when_legacy_code_missing() -> None:
    coord = _legacy_issue_coordinator(_OLD_NAS)
    code_check = AsyncMock(return_value=False)
    with (
        patch.object(coordinator_module, "async_legacy_code_installed", code_check),
        patch.object(
            coordinator_module,
            "async_legacy_integration_resolvable",
            AsyncMock(return_value=False),
        ),
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        await coord._async_update_legacy_entry_issue()
        await coord._async_update_legacy_entry_issue()

    # Missing files stay missing until a restart; the issue is kept up each poll.
    code_check.assert_awaited_once_with(coord.hass)
    assert create_mock.call_count == 2
    _, args, kwargs = create_mock.mock_calls[0]
    assert args == (coord.hass, DOMAIN, "legacy_entry_orphaned_entry1")
    assert kwargs["is_fixable"] is True
    assert kwargs["translation_key"] == "legacy_entry_orphaned"
    assert kwargs["translation_placeholders"] == {"title": "Old NAS"}
    assert kwargs["data"] == {MIGRATION_LEGACY_ENTRY_ID: "legacy-1"}
    delete_mock.assert_not_called()
    assert coord.rollback_possible() is False


async def test_legacy_entry_issue_cleared_when_legacy_code_installed() -> None:
    coord = _legacy_issue_coordinator(_OLD_NAS)
    code_check = AsyncMock(return_value=True)
    resolvable = AsyncMock(return_value=True)
    with (
        patch.object(coordinator_module, "async_legacy_code_installed", code_check),
        patch.object(
            coordinator_module, "async_legacy_integration_resolvable", resolvable
        ),
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        await coord._async_update_legacy_entry_issue()
        await coord._async_update_legacy_entry_issue()

    # Installed files are re-checked each poll to catch a later uninstall.
    assert code_check.await_count == 2
    resolvable.assert_not_awaited()
    assert coord._legacy_code_installed is True
    create_mock.assert_not_called()
    assert delete_mock.call_count == 2
    delete_mock.assert_called_with(coord.hass, DOMAIN, "legacy_entry_orphaned_entry1")
    assert coord.rollback_possible() is True


async def test_legacy_entry_uninstall_while_running_blocks_rollback_only() -> None:
    """Uninstalled in HACS after startup: the next poll blocks the rollback.

    The removal issue waits for a restart: until then Home Assistant still
    resolves the old integration and would fail to remove its entry.
    """
    coord = _legacy_issue_coordinator(_OLD_NAS)
    code_check = AsyncMock(side_effect=[True, False])
    resolvable = AsyncMock(return_value=True)
    with (
        patch.object(coordinator_module, "async_legacy_code_installed", code_check),
        patch.object(
            coordinator_module, "async_legacy_integration_resolvable", resolvable
        ),
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        await coord._async_update_legacy_entry_issue()
        assert coord.rollback_possible() is True
        await coord._async_update_legacy_entry_issue()

    resolvable.assert_awaited_once_with(coord.hass)
    create_mock.assert_not_called()
    assert delete_mock.call_count == 2
    assert coord.rollback_possible() is False


async def test_legacy_entry_issue_withdrawn_after_entry_removed() -> None:
    """Fixed via Repairs: the next poll withdraws the issue without re-checking."""
    coord = _legacy_issue_coordinator(_OLD_NAS)
    code_check = AsyncMock(return_value=False)
    with (
        patch.object(coordinator_module, "async_legacy_code_installed", code_check),
        patch.object(
            coordinator_module,
            "async_legacy_integration_resolvable",
            AsyncMock(return_value=False),
        ),
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        await coord._async_update_legacy_entry_issue()
        coord.hass.config_entries.async_get_entry.return_value = None
        await coord._async_update_legacy_entry_issue()

    code_check.assert_awaited_once()
    create_mock.assert_called_once()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, "legacy_entry_orphaned_entry1"
    )


def test_rollback_possible_before_first_file_check_follows_entry() -> None:
    """Until the first poll checked the files, only the entry decides."""
    coord = _legacy_issue_coordinator(_OLD_NAS)
    assert coord._legacy_code_installed is None
    assert coord.rollback_possible() is True
    coord._legacy_code_installed = True
    coord.hass.config_entries.async_get_entry.return_value = None
    assert coord.rollback_possible() is False


async def test_legacy_entry_issue_cleared_without_checking_once_entry_gone() -> None:
    coord = _legacy_issue_coordinator(None)
    code_check = AsyncMock(return_value=False)
    with (
        patch.object(coordinator_module, "async_legacy_code_installed", code_check),
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        await coord._async_update_legacy_entry_issue()

    code_check.assert_not_awaited()
    create_mock.assert_not_called()
    delete_mock.assert_called_once()


async def test_legacy_entry_issue_inert_for_legacy_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coordinator_module, "DOMAIN", LEGACY_DOMAIN)
    coord = _legacy_issue_coordinator(_OLD_NAS)
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        await coord._async_update_legacy_entry_issue()

    create_mock.assert_not_called()
    delete_mock.assert_not_called()


def test_statistics_issue_id_includes_entry_id() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry123"
    assert coord._statistics_issue_id() == "statistics_orphaned_entry123"


def test_migration_rollback_issue_id_includes_entry_id() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry123"
    assert (
        coord._migration_rollback_issue_id() == "migration_rollback_available_entry123"
    )


# ---------------------------
#   get_alerts
# ---------------------------
# The dismissed-filtering/level-counting/disk_issues-heuristic logic these
# tests used to exercise directly now lives in and is tested by aiotruenas's
# own TrueNASState.get_alerts() (see tests/test_domain_state.py in that
# repo). _refresh_alerts just delegates and assigns the result, so this only
# needs to lock in that plumbing.
async def test_refresh_alerts_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {"alerts": {}}
    coord.state = MagicMock()
    coord.state.get_alerts = AsyncMock(
        return_value={
            "count": 1,
            "messages": ["Pool full"],
            "critical": 1,
            "warning": 0,
            "info": 0,
            "disk_issues": True,
            "uuids": ["u1"],
        }
    )
    await coord._refresh_alerts()
    assert coord.ds["alerts"]["count"] == 1
    assert coord.ds["alerts"]["uuids"] == ["u1"]


# ---------------------------
#   alerts push subscription
# ---------------------------
def _hass_with_background_tasks() -> MagicMock:
    """A hass stub whose async_create_background_task really schedules the coro.

    A plain MagicMock would return a mock without ever awaiting the passed
    coroutine, leaving it un-awaited (and the consumer loop never running) --
    real ``asyncio.create_task`` is needed so ``SubscriptionPushConsumer``
    behaves like it does in production.
    """
    hass = MagicMock()
    hass.async_create_background_task = lambda coro, name: asyncio.create_task(
        coro, name=name
    )
    return hass


async def test_ensure_alerts_subscription_noop_when_not_connected() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.subscribe_events = AsyncMock()

    await coord._ensure_alerts_subscription()

    coord.api.subscribe_events.assert_not_awaited()
    assert coord._alerts_sub_id is None


async def test_ensure_alerts_subscription_subscribes_once() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord._ensure_alerts_subscription()

    coord.api.subscribe_events.assert_awaited_once_with("alert.list")
    assert coord._alerts_sub_id == "sub-1"
    assert coord._alerts_push_consumer is not None
    await coord._alerts_push_consumer.stop()


async def test_ensure_alerts_subscription_noop_when_already_active() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.is_subscribed = AsyncMock(return_value=True)
    coord.api.subscribe_events = AsyncMock()
    coord._alerts_sub_id = "sub-existing"

    await coord._ensure_alerts_subscription()

    coord.api.subscribe_events.assert_not_awaited()
    assert coord._alerts_sub_id == "sub-existing"


async def test_ensure_alerts_subscription_resubscribes_when_stale() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.is_subscribed = AsyncMock(return_value=False)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", asyncio.Queue()))
    coord._alerts_sub_id = "sub-stale"

    await coord._ensure_alerts_subscription()

    coord.api.subscribe_events.assert_awaited_once_with("alert.list")
    assert coord._alerts_sub_id == "sub-new"
    await coord._alerts_push_consumer.stop()


async def test_ensure_alerts_subscription_stops_orphaned_consumer_when_stale() -> None:
    """A stale alerts subscription must stop the old consumer's background
    task, not just drop the local reference, or it keeps running orphaned
    and delivering duplicate refreshes (#101 review, same bug as the
    generic _ensure_push_subscription path)."""
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.is_subscribed = AsyncMock(return_value=False)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    coord._alerts_sub_id = "sub-stale"
    old_consumer = coord._alerts_push_consumer = MagicMock()
    old_consumer.stop = AsyncMock()

    await coord._ensure_alerts_subscription()

    old_consumer.stop.assert_awaited_once()
    assert coord._alerts_push_consumer is not old_consumer
    await coord._alerts_push_consumer.stop()


async def test_ensure_alerts_subscription_handles_subscribe_failure() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(side_effect=Exception("subscribe failed"))

    await coord._ensure_alerts_subscription()

    assert coord._alerts_sub_id is None
    assert coord._alerts_push_consumer is None


async def test_ensure_alerts_subscription_handles_no_sub_id_returned() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=(None, None))

    await coord._ensure_alerts_subscription()

    assert coord._alerts_sub_id is None


async def test_ensure_alerts_subscription_respects_breaker_cooldown() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock()
    for _ in range(3):  # default config trips after 3 consecutive breaches
        coord._alerts_breaker.record_batch(9999)

    await coord._ensure_alerts_subscription()

    coord.api.subscribe_events.assert_not_awaited()
    assert coord._alerts_sub_id is None


async def test_on_alerts_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"alerts": {}}
    coord.state = MagicMock()
    coord.state.get_alerts = AsyncMock(return_value={"count": 1})
    coord.async_set_updated_data = MagicMock()

    await coord._on_alerts_push([{"msg": "removed"}])

    assert coord.ds["alerts"]["count"] == 1
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


async def test_on_alerts_breaker_trip_stops_subscription() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()
    coord._alerts_sub_id = "sub-1"

    await coord._on_alerts_breaker_trip()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._alerts_sub_id is None
    assert coord._alerts_push_consumer is None


async def test_stop_alerts_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_alerts_subscription()

    await coord.stop_alerts()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._alerts_sub_id is None
    assert coord._alerts_push_consumer is None


async def test_stop_alerts_noop_when_not_subscribed() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()

    await coord.stop_alerts()

    coord.api.unsubscribe_events.assert_not_awaited()
    assert coord._alerts_sub_id is None


# ---------------------------
#   get_smb
# ---------------------------
# The list/dict-with-sessions parsing and malformed-response fallback these
# tests used to exercise directly now live in and are tested by aiotruenas's
# own TrueNASState.get_smb(). get_smb just stores the result under its own
# "smb" ds key, so this only needs to lock in that plumbing.
def _smb_registry(disabled_by: object = None, *, registered: bool = True) -> MagicMock:
    """Fake entity registry holding (or not) the SMB connections sensor."""
    reg = MagicMock()
    reg.async_get_entity_id.return_value = (
        "sensor.truenas_smb_connections" if registered else None
    )
    reg.async_get.return_value = (
        SimpleNamespace(disabled_by=disabled_by) if registered else None
    )
    return reg


async def test_get_smb_stores_result_under_own_ds_key() -> None:
    coord = _bare_coordinator()
    coord.ds = {"smb": {}}
    coord.state = MagicMock()
    coord.state.get_smb = AsyncMock(return_value={"connections": 2})
    with patch.object(coordinator_module.er, "async_get", return_value=_smb_registry()):
        await coord.get_smb()
    assert coord.ds["smb"] == {"connections": 2}


async def test_get_smb_skipped_while_sensor_disabled() -> None:
    """A disabled SMB sensor means no smb.status call (private on TrueNAS 25.10)."""
    coord = _bare_coordinator()
    coord.ds = {"smb": {}}
    coord.state = MagicMock()
    coord.state.get_smb = AsyncMock(return_value={"connections": 2})
    reg = _smb_registry(disabled_by=er.RegistryEntryDisabler.USER)
    with patch.object(coordinator_module.er, "async_get", return_value=reg):
        await coord.get_smb()
    coord.state.get_smb.assert_not_awaited()
    assert coord.ds["smb"] == {}
    reg.async_get_entity_id.assert_called_once_with(
        "sensor", DOMAIN, "test-entry-system_smb_connections"
    )


async def test_get_smb_polls_before_sensor_is_registered() -> None:
    """First setup: no registry entry yet, so poll and let the sensor get data."""
    coord = _bare_coordinator()
    coord.ds = {"smb": {}}
    coord.state = MagicMock()
    coord.state.get_smb = AsyncMock(return_value={"connections": 1})
    reg = _smb_registry(registered=False)
    with patch.object(coordinator_module.er, "async_get", return_value=reg):
        await coord.get_smb()
    coord.state.get_smb.assert_awaited_once()
    assert coord.ds["smb"] == {"connections": 1}


async def test_get_smb_polls_without_config_entry() -> None:
    coord = _bare_coordinator()
    coord.config_entry = None
    coord.ds = {"smb": {}}
    coord.state = MagicMock()
    coord.state.get_smb = AsyncMock(return_value={"connections": 3})
    await coord.get_smb()
    assert coord.ds["smb"] == {"connections": 3}


# ---------------------------
#   get_updatecheck
# ---------------------------
# The update.status parsing/malformed-response handling these tests used to
# exercise directly now live in and are tested by aiotruenas's own
# TrueNASState.get_update(). get_updatecheck just merges the result into
# ds["system_info"], so this only needs to lock in that plumbing.
async def test_get_updatecheck_no_update_falls_back_to_running_version() -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"version": "25.04.1"}}
    coord.state = MagicMock()
    coord.state.get_update = AsyncMock(
        return_value={
            "update_available": False,
            "update_state": "IDLE",
            "update_version": "up-to-date",
            "update_date": None,
            "update_profile": None,
            "update_train": None,
            "update_filename": None,
        }
    )
    await coord.get_updatecheck()
    info = coord.ds["system_info"]
    assert info["update_available"] is False
    assert info["update_version"] == "25.04.1"


async def test_get_updatecheck_pending_update_keeps_new_version() -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"version": "25.04.1"}}
    coord.state = MagicMock()
    coord.state.get_update = AsyncMock(
        return_value={
            "update_available": True,
            "update_state": "AVAILABLE",
            "update_version": "25.10.0",
            "update_date": None,
            "update_profile": None,
            "update_train": None,
            "update_filename": None,
        }
    )
    await coord.get_updatecheck()
    info = coord.ds["system_info"]
    assert info["update_available"] is True
    assert info["update_version"] == "25.10.0"


async def test_start_app_stats_stops_when_containers_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {}},
        "app_stats": {"old-app": {"app_name": "old-app"}},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", MagicMock()))
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord._app_stats_sub_id = "sub-old"
    coord._app_stats_event_name = 'app.stats:{"interval": 5}'

    with patch.object(coord, "stop_app_stats", new=AsyncMock()) as stop_mock:
        await coord.start_app_stats()

    stop_mock.assert_awaited_once_with(force=True)
    assert coord.ds["app_stats"] == {}


async def test_start_app_stats_clears_stats_when_never_subscribed() -> None:
    """Containers unmonitored and never subscribed: clear stats, no stop."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {}},
        "app_stats": {"old-app": {"app_name": "old-app"}},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", MagicMock()))
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord._app_stats_sub_id = None
    coord._app_stats_event_name = None

    with patch.object(coord, "stop_app_stats", new=AsyncMock()) as stop_mock:
        await coord.start_app_stats()

    stop_mock.assert_not_awaited()
    assert coord.ds["app_stats"] == {}


async def test_start_app_stats_defaults_when_config_entry_missing() -> None:
    """start_app_stats should treat groups as monitored when config_entry is None."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", MagicMock()))
    coord.config_entry = None
    coord._app_stats_sub_id = None
    coord._app_stats_event_name = 'app.stats:{"interval": 5}'

    with patch.object(
        coord, "_is_group_monitored", wraps=coord._is_group_monitored
    ) as monitored_mock:
        await coord.start_app_stats()

    monitored_mock.assert_called()
    coord.api.subscribe_events.assert_awaited_once()


async def test_start_app_stats_defaults_when_monitored_groups_missing() -> None:
    """Treat groups as monitored when CONF_MONITORED_GROUPS is absent."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", MagicMock()))
    coord.config_entry = MagicMock()
    coord.config_entry.options = {}
    coord._app_stats_sub_id = None
    coord._app_stats_event_name = 'app.stats:{"interval": 5}'

    with patch.object(
        coord, "_is_group_monitored", wraps=coord._is_group_monitored
    ) as monitored_mock:
        await coord.start_app_stats()

    monitored_mock.assert_called()
    coord.api.subscribe_events.assert_awaited_once()


async def test_start_app_stats_noops_when_api_not_connected() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {}},
        "app_stats": {"existing-app": {"app_name": "existing-app"}},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.subscribe_events = AsyncMock()
    coord.config_entry = MagicMock()
    coord.config_entry.options = {
        CONF_MONITORED_GROUPS: ["app", MONITOR_GROUP_CONTAINERS]
    }
    coord._app_stats_sub_id = None
    coord._app_stats_event_name = 'app.stats:{"interval": 5}'

    with patch.object(coord, "stop_app_stats", new=AsyncMock()) as stop_mock:
        await coord.start_app_stats()

    coord.api.subscribe_events.assert_not_called()
    stop_mock.assert_not_awaited()
    assert coord.ds["app_stats"] == {
        "existing-app": {"app_name": "existing-app"},
    }


async def test_start_app_stats_keeps_existing_sub_when_no_apps() -> None:
    """With no apps and same event name, start_app_stats keeps the existing sub."""
    coord = _bare_coordinator()
    coord.ds = {"app": {}, "app_stats": {"existing-app": {"app_name": "existing-app"}}}

    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", MagicMock()))
    coord.api.is_subscribed = AsyncMock(return_value=True)

    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_CONTAINERS]}

    coord._app_stats_sub_id = "sub-old"
    coord._app_stats_event_name = 'app.stats:{"interval": 60}'

    await coord.start_app_stats()

    coord.api.subscribe_events.assert_not_awaited()
    assert coord._app_stats_sub_id == "sub-old"
    assert coord._app_stats_event_name == 'app.stats:{"interval": 60}'


async def test_get_app_stats_clears_when_containers_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app_stats": {"stale-app": {"cpu": 1}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.stop_app_stats = AsyncMock()
    coord._app_stats_sub_id = "sub-1"

    await coord.get_app_stats()

    coord.stop_app_stats.assert_awaited_once_with(force=True)
    assert coord.ds["app_stats"] == {}


async def test_get_app_stats_does_nothing_when_disconnected_mid_call() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {"test-app": {"cpu": 1, "memory": 2}},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.get_subscription_events = AsyncMock()
    coord.api.is_subscribed = AsyncMock()
    coord._app_stats_sub_id = "existing-sub-id"

    original_ds = coord.ds.copy()
    original_sub_id = coord._app_stats_sub_id

    await coord.get_app_stats()

    coord.api.get_subscription_events.assert_not_called()
    assert coord.ds == original_ds
    assert coord._app_stats_sub_id == original_sub_id


async def test_get_app_stats_prunes_stale_entries_when_no_apps() -> None:
    """No apps: get_app_stats skips the subscription dance entirely (no
    app_stats entities exist to mark unavailable over a failed resubscribe)
    and just prunes any leftover app_stats entries."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {},
        "app_stats": {"existing-app": {"app_name": "existing-app"}},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock()
    coord.api.is_subscribed = AsyncMock(return_value=True)
    coord._app_stats_sub_id = "sub-1"

    await coord.get_app_stats()

    coord.api.get_subscription_events.assert_not_called()
    assert coord.ds["app_stats"] == {}


async def test_get_app_stats_re_subscribes_when_sub_id_missing() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(return_value=([], "", False))
    coord.api.is_subscribed = AsyncMock(return_value=False)
    coord._app_stats_sub_id = None

    async def _fake_start_app_stats() -> None:
        coord._app_stats_sub_id = "new-sub-id"

    with patch.object(
        coord,
        "start_app_stats",
        new_callable=AsyncMock,
        side_effect=_fake_start_app_stats,
    ) as start_mock:
        await coord.get_app_stats()

    start_mock.assert_awaited_once()


async def test_get_app_stats_re_subscribes_when_existing_sub_not_active() -> None:
    """If sub_id exists but api.is_subscribed is False, clear and resubscribe."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    original_sub_id = "sub-1"
    coord._app_stats_sub_id = original_sub_id

    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(return_value=([], "", False))
    coord.api.is_subscribed = AsyncMock(return_value=False)

    with patch.object(coord, "start_app_stats", new_callable=AsyncMock) as start_mock:
        await coord.get_app_stats()

    start_mock.assert_awaited_once()


async def test_get_app_stats_raises_when_resubscribe_fails() -> None:
    """start_app_stats()/_subscribe_to_app_stats() never raise on their own --

    get_app_stats() is the one place a persistently failing resubscribe
    attempt becomes visible, via this raise, so is_data_path_failing
    ("app_stats") can mark app_stats entities unavailable instead of serving
    a frozen last-good snapshot forever. The raise also folds in and chains
    the underlying exception _subscribe_to_app_stats stashed, so the one
    ERROR line _run_job logs for this isn't a generic, unexplained failure.
    """
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.is_subscribed = AsyncMock(return_value=False)
    coord._app_stats_sub_id = None
    underlying = ValueError("boom")
    coord._app_stats_subscribe_error = underlying

    with (
        patch.object(coord, "start_app_stats", new_callable=AsyncMock),
        pytest.raises(coordinator_module.UpdateFailed) as exc_info,
    ):
        await coord.get_app_stats()

    assert "boom" in str(exc_info.value)
    assert exc_info.value.__cause__ is underlying


async def test_get_app_stats_raise_does_not_chain_a_plain_reason_string() -> None:
    """A failed-resubscribe cause that isn't an exception (e.g. "no sub_id/

    queue returned") is folded into the message but must not be (mis-)used
    as an exception cause.
    """
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.is_subscribed = AsyncMock(return_value=False)
    coord._app_stats_sub_id = None
    coord._app_stats_subscribe_error = "no sub_id/queue returned"

    with (
        patch.object(coord, "start_app_stats", new_callable=AsyncMock),
        pytest.raises(coordinator_module.UpdateFailed) as exc_info,
    ):
        await coord.get_app_stats()

    assert "no sub_id/queue returned" in str(exc_info.value)
    assert exc_info.value.__cause__ is None


async def test_get_app_stats_skips_raise_when_disconnected_mid_resubscribe() -> None:
    """A connection drop between the connected() guard and the resubscribe

    attempt is already surfaced by the poll's other jobs via their own
    connected() guards -- raising here too would misattribute the actual
    root cause, so get_app_stats() returns quietly instead.
    """
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(side_effect=[True, False])
    coord.api.is_subscribed = AsyncMock(return_value=False)
    coord._app_stats_sub_id = None

    with patch.object(coord, "start_app_stats", new_callable=AsyncMock):
        await coord.get_app_stats()


async def test_get_app_stats_skips_malformed_app_name() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(
        return_value=(
            [
                {"fields": [{"app_name": 123}]},
                {"fields": [{"app_name": "", "cpu_usage": 2.0}]},
                {"fields": [{"app_name": "test-app", "cpu_usage": 1.0}]},
            ],
            "",
            False,
        )
    )
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)

    await coord.get_app_stats()

    assert "test-app" in coord.ds["app_stats"]
    assert 123 not in coord.ds["app_stats"]
    assert "" not in coord.ds["app_stats"]


def _coord_with_active_app_stats_sub() -> TrueNASCoordinator:
    """Coordinator with an already-active app.stats subscription.

    Shared by the get_subscription_events() read-failure tests below, which
    only differ in their get_subscription_events() mock.
    """
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)
    return coord


async def test_get_app_stats_raises_when_reading_subscription_events_fails() -> None:
    """A failed read is signaled via get_subscription_events()'s own returned

    error, not api.error (get_app_stats decides from the call's own
    returned outcome -- see the raise's own comment).
    Uses is_connection_error=False, as a real application-level failure
    (e.g. a permission error) would -- must surface as UpdateFailed
    regardless of self.api.connected()'s current (possibly unrelated,
    racy) state, instead of being read as a routine empty poll and leaving
    app_stats entities serving a frozen last-good snapshot forever.
    """
    coord = _coord_with_active_app_stats_sub()
    coord.api.get_subscription_events = AsyncMock(
        return_value=([], "permission denied", False)
    )

    with pytest.raises(coordinator_module.UpdateFailed) as exc_info:
        await coord.get_app_stats()

    assert "permission denied" in str(exc_info.value)


async def test_get_app_stats_skips_raise_when_disconnected_mid_read() -> None:
    """Mirrors test_get_app_stats_skips_raise_when_disconnected_mid_resubscribe:
    a connection drop during get_subscription_events()'s own internal
    reconnect attempt is reported by get_subscription_events() itself via
    is_connection_error=True (not re-derived from self.api.connected(),
    which a concurrent sibling job could otherwise make misleading -- see
    get_subscription_events()'s docstring). The poll's other jobs already
    report "TrueNAS disconnected" via their own connected() guards, so
    raising the subscription-specific message here too would misattribute
    the actual root cause.
    """
    coord = _coord_with_active_app_stats_sub()
    coord.api.get_subscription_events = AsyncMock(
        return_value=([], ERR_CONNECTION_REFUSED, True)
    )

    await coord.get_app_stats()  # must not raise


# ---------------------------
#   start_app_stats / get_app_stats / stop_app_stats
# ---------------------------
async def test_start_app_stats_subscribes_once() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"test-app": {}}}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", MagicMock()))
    coord.config_entry = MagicMock()
    coord.config_entry.options = {}
    coord._app_stats_sub_id = None

    await coord.start_app_stats()

    coord.api.subscribe_events.assert_awaited_once()
    assert coord._app_stats_sub_id == "sub-1"


async def test_start_app_stats_clears_stale_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"test-app": {}}}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", MagicMock()))
    coord.api.unsubscribe_events = AsyncMock()
    coord.config_entry = MagicMock()
    coord.config_entry.options = {}
    coord._app_stats_sub_id = "sub-old"
    coord._app_stats_event_name = 'app.stats:{"interval": 5}'

    await coord.start_app_stats()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-old")
    coord.api.subscribe_events.assert_awaited_once()
    assert coord._app_stats_sub_id == "sub-new"


async def test_start_app_stats_handles_subscribe_failure() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"test-app": {}}}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(side_effect=Exception("subscribe failed"))
    coord.config_entry = MagicMock()
    coord.config_entry.options = {}
    coord._app_stats_sub_id = None

    await coord.start_app_stats()

    assert coord._app_stats_sub_id is None


async def test_get_app_stats_processes_and_updates_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(
        return_value=(
            [
                {
                    "fields": [
                        {
                            "app_name": "test-app",
                            "cpu_usage": 12.5,
                            "memory": 1024000,
                            "blkio": {"read": 5000, "write": 2000},
                            "networks": [
                                {
                                    "interface_name": "eth0",
                                    "rx_bytes": 1000,
                                    "tx_bytes": 500,
                                }
                            ],
                        }
                    ]
                }
            ],
            "",
            False,
        )
    )
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)

    await coord.get_app_stats()

    assert coord.ds["app_stats"]["test-app"]["app_name"] == "test-app"
    assert coord.ds["app_stats"]["test-app"]["cpu_usage"] == pytest.approx(12.5)
    assert coord.ds["app_stats"]["test-app"]["memory"] == 1024000
    assert coord.ds["app_stats"]["test-app"]["blkio_read"] == 5000
    assert coord.ds["app_stats"]["test-app"]["blkio_write"] == 2000
    assert coord.ds["app_stats"]["test-app"]["networks"] == [
        {"interface_name": "eth0", "rx_bytes": 1000, "tx_bytes": 500}
    ]


async def test_get_app_stats_removes_missing_apps() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {
            "test-app": {"name": "test-app"},
        },
        "app_stats": {
            "test-app": {"app_name": "test-app"},
            "old-app": {"app_name": "old-app"},
        },
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(return_value=([], "", False))
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)

    await coord.get_app_stats()

    assert "test-app" in coord.ds["app_stats"]
    assert "old-app" not in coord.ds["app_stats"]


async def test_get_app_stats_skips_malformed_fields() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(
        return_value=(
            [
                {"fields": "not-a-list"},
                {"fields": [{"not_an_app": 1}]},
                {"fields": [{"app_name": "test-app", "cpu_usage": 1.0}]},
            ],
            "",
            False,
        )
    )
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)

    await coord.get_app_stats()

    assert "test-app" in coord.ds["app_stats"]
    assert coord.ds["app_stats"]["test-app"]["cpu_usage"] == pytest.approx(1.0)


async def test_stop_app_stats_unsubscribes_events() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()
    coord._app_stats_sub_id = "sub-1"

    await coord.stop_app_stats()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._app_stats_sub_id is None
    assert coord._app_stats_event_name is None


async def test_stop_app_stats_default_clears_even_when_disconnected() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.unsubscribe_events = AsyncMock()
    coord._app_stats_sub_id = "sub-1"
    coord._app_stats_event_name = 'app.stats:{"interval": 5}'

    await coord.stop_app_stats()

    coord.api.unsubscribe_events.assert_not_awaited()
    assert coord._app_stats_sub_id is None
    assert coord._app_stats_event_name is None


async def test_get_app_stats_unwraps_collection_update_envelope() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(
        return_value=(
            [
                {
                    "method": "collection_update",
                    "params": {
                        "fields": [
                            {
                                "app_name": "test-app",
                                "cpu_usage": 12.5,
                                "memory": 1024000,
                                "blkio": {"read": 5000, "write": 2000},
                                "networks": [
                                    {
                                        "interface_name": "eth0",
                                        "rx_bytes": 1000,
                                        "tx_bytes": 500,
                                    }
                                ],
                            }
                        ]
                    },
                }
            ],
            "",
            False,
        )
    )
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)

    await coord.get_app_stats()

    assert coord.ds["app_stats"]["test-app"]["app_name"] == "test-app"
    assert coord.ds["app_stats"]["test-app"]["cpu_usage"] == pytest.approx(12.5)
    assert coord.ds["app_stats"]["test-app"]["memory"] == 1024000
    assert coord.ds["app_stats"]["test-app"]["blkio_read"] == 5000
    assert coord.ds["app_stats"]["test-app"]["blkio_write"] == 2000
    assert coord.ds["app_stats"]["test-app"]["networks"] == [
        {"interface_name": "eth0", "rx_bytes": 1000, "tx_bytes": 500}
    ]


async def test_get_app_stats_handles_missing_blkio_and_networks() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(
        return_value=(
            [
                {
                    "fields": [
                        {
                            "app_name": "test-app",
                            "cpu_usage": 1.0,
                            "memory": 1024,
                            "blkio": "not-a-dict",
                            "networks": "not-a-list",
                        }
                    ]
                }
            ],
            "",
            False,
        )
    )
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)

    await coord.get_app_stats()

    assert coord.ds["app_stats"]["test-app"]["blkio_read"] is None
    assert coord.ds["app_stats"]["test-app"]["blkio_write"] is None
    assert coord.ds["app_stats"]["test-app"]["networks"] == []


async def test_get_app_stats_handles_malformed_networks_list() -> None:
    """Ensure _upsert_app_stats_entry keeps only valid network dicts."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(
        return_value=(
            [
                {
                    "fields": [
                        {
                            "app_name": "test-app",
                            "cpu_usage": 5.0,
                            "memory": 2048,
                            "networks": [
                                "bad",
                                {
                                    "interface_name": None,
                                    "rx_bytes": 10,
                                    "tx_bytes": 20,
                                },
                                {},
                                {
                                    "interface_name": "eth0",
                                    "rx_bytes": 1000,
                                    "tx_bytes": 500,
                                },
                                {
                                    "interface_name": "eth1",
                                    "rx_bytes": 2000,
                                    "tx_bytes": 1500,
                                },
                            ],
                        }
                    ]
                }
            ],
            "",
            False,
        )
    )
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)

    await coord.get_app_stats()

    networks = coord.ds["app_stats"]["test-app"]["networks"]
    assert networks == [
        {"interface_name": "eth0", "rx_bytes": 1000, "tx_bytes": 500},
        {"interface_name": "eth1", "rx_bytes": 2000, "tx_bytes": 1500},
    ]


async def test_get_app_stats_ignores_non_dict_app_entries() -> None:
    """Ensure _upsert_app_stats_entry ignores non-dict app objects in messages."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {"test-app": {"name": "test-app"}},
        "app_stats": {},
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(
        return_value=(
            [
                {"fields": ["not-a-dict", 42, None]},
            ],
            "",
            False,
        )
    )
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)

    await coord.get_app_stats()

    assert coord.ds["app_stats"] == {}


def test_upsert_app_stats_entry_redacts_skipped_entries_in_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Skipped app.stats entries are logged redacted, never verbatim."""
    coord = _bare_coordinator()
    coord.ds = {"app": {}, "app_stats": {}}

    with caplog.at_level(logging.DEBUG, logger="custom_components.truenas_ce"):
        coord._upsert_app_stats_entry([{"secret_access_key": "S3-SECRET-SAMPLE"}])
        coord._upsert_app_stats_entry({"token": "TOKEN-SAMPLE"})

    assert "Skipping non-dict app.stats entry" in caplog.text
    assert "missing/invalid app_name" in caplog.text
    assert "SAMPLE" not in caplog.text
    assert coord.ds["app_stats"] == {}


async def test_get_app_stats_normalizes_invalid_app_stats_to_none() -> None:
    """Invalid cpu_usage/memory/blkio_read values should be normalized to None."""
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.get_subscription_events = AsyncMock(
        return_value=(
            [
                {
                    "fields": [
                        {
                            "app_name": "test-app",
                            "cpu_usage": "bad",
                            "memory": {},
                            "blkio": {"read": "x"},
                            "networks": [],
                        }
                    ]
                }
            ],
            "",
            False,
        )
    )
    coord._app_stats_sub_id = "sub-1"
    coord.api.is_subscribed = AsyncMock(return_value=True)
    coord.ds = {"app": {"test-app": {"name": "test-app"}}, "app_stats": {}}

    await coord.get_app_stats()

    assert coord.ds["app_stats"]["test-app"]["cpu_usage"] is None
    assert coord.ds["app_stats"]["test-app"]["memory"] is None
    assert coord.ds["app_stats"]["test-app"]["blkio_read"] is None


def test_unwrap_app_stats_message_accepts_collection_update() -> None:
    from custom_components.truenas_ce.coordinator import _unwrap_app_stats_message

    msg = {"method": "collection_update", "params": {"fields": [{"app_name": "x"}]}}
    assert _unwrap_app_stats_message(msg) == {"fields": [{"app_name": "x"}]}


def test_unwrap_app_stats_message_accepts_top_level_fields() -> None:
    from custom_components.truenas_ce.coordinator import _unwrap_app_stats_message

    msg = {"fields": [{"app_name": "x"}]}
    assert _unwrap_app_stats_message(msg) == msg


def test_unwrap_app_stats_message_rejects_missing_fields() -> None:
    from custom_components.truenas_ce.coordinator import _unwrap_app_stats_message

    assert (
        _unwrap_app_stats_message({"method": "collection_update", "params": {}}) is None
    )
    assert (
        _unwrap_app_stats_message(
            {"method": "collection_update", "params": {"other": 1}}
        )
        is None
    )
    assert _unwrap_app_stats_message({"method": "collection_update"}) is None
    assert _unwrap_app_stats_message({"other": "data"}) is None


def test_unwrap_app_stats_message_rejects_non_dict_params() -> None:
    from custom_components.truenas_ce.coordinator import _unwrap_app_stats_message

    assert (
        _unwrap_app_stats_message({"method": "collection_update", "params": "bad"})
        is None
    )


async def test_start_app_stats_falls_back_on_invalid_poll_interval() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"test-app": {}}}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", MagicMock()))
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_POLL_INTERVAL: "not-a-number"}
    coord._app_stats_sub_id = "sub-old"
    coord._app_stats_event_name = 'app.stats:{"interval": 5}'

    await coord.start_app_stats()

    assert (
        coord._app_stats_event_name
        == f'app.stats:{{"interval": {DEFAULT_POLL_INTERVAL}}}'
    )
    coord.api.subscribe_events.assert_awaited_once()


# ---------------------------
#   connected
# ---------------------------
# Note: TrueNASCoordinator.__init__ itself is not unit-tested here -- HA's
# DataUpdateCoordinator.__init__ calls frame.report_usage(), which requires
# hass's frame helper to have been set up by a running Home Assistant core
# (unavailable via pytest-homeassistant-custom-component on this Windows dev
# machine). It is exercised by CI's hass-fixture-based integration tests.
def test_connected_delegates_to_api() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    assert coord.connected() is True
    coord.api.connected.assert_called_once()


# ---------------------------
#   _async_ensure_connected
# ---------------------------
async def test_async_ensure_connected_noop_when_already_connected() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.connect = AsyncMock()
    await coord._async_ensure_connected()
    coord.api.connect.assert_not_awaited()


async def test_async_ensure_connected_raises_update_failed_on_exception() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(side_effect=Exception("boom"))
    with pytest.raises(coordinator_module.UpdateFailed):
        await coord._async_ensure_connected()


async def test_async_ensure_connected_raises_auth_failed_on_invalid_key() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "ERR_INVALID_KEY"
    coord.host = "truenas.local"
    with (
        patch.object(coordinator_module, "ERR_INVALID_KEY", "ERR_INVALID_KEY"),
        # A wrong username fails like a wrong key, so the message names both.
        pytest.raises(
            coordinator_module.ConfigEntryAuthFailed, match="API key or the username"
        ),
    ):
        await coord._async_ensure_connected()


async def test_async_ensure_connected_raises_update_failed_on_other_error() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "ERR_LOST_QUERY"
    coord.host = "truenas.local"
    with pytest.raises(coordinator_module.UpdateFailed):
        await coord._async_ensure_connected()


async def test_async_ensure_connected_succeeds() -> None:
    coord = _bare_coordinator()
    coord._store_learned_username = MagicMock()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=True)
    await coord._async_ensure_connected()  # must not raise
    # Also for an entry with a username: that call withdraws the Repairs issue.
    coord._store_learned_username.assert_called_once_with()


def _coordinator_with_entry_data(data: dict[str, object]) -> TrueNASCoordinator:
    """Bare coordinator whose entry holds ``data`` and whose hass can update it."""
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.data = data
    coord._api_key = data.get(CONF_API_KEY)
    coord.hass = MagicMock()
    return coord


def test_store_learned_username_saves_it_in_the_entry() -> None:
    """An entry without a username keeps what the login learned (issue #242)."""
    data = {CONF_HOST: "truenas.local", CONF_API_KEY: "test-api-key"}
    coord = _coordinator_with_entry_data(data)
    coord.api.username = "Claude"

    coord._store_learned_username()

    coord.hass.config_entries.async_update_entry.assert_called_once_with(
        coord.config_entry,
        data={**data, CONF_USERNAME: "Claude"},
    )


@pytest.mark.parametrize(
    ("stored", "learned"),
    [
        pytest.param("Claude", "Claude", id="already stored"),
        pytest.param("Claude", "other", id="stored name is not overwritten"),
        pytest.param(None, None, id="nothing learned"),
        pytest.param(None, "", id="empty name learned"),
    ],
)
def test_store_learned_username_leaves_the_entry_alone(
    stored: str | None, learned: str | None
) -> None:
    data = {CONF_HOST: "truenas.local"}
    if stored:
        data[CONF_USERNAME] = stored
    coord = _coordinator_with_entry_data(data)
    coord.api.username = learned

    coord._store_learned_username()

    coord.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize("learned", [None, "Claude"])
def test_store_learned_username_ignores_a_removed_entry(learned: str | None) -> None:
    """A login finishing after removal must not bring the Repairs issue back."""
    coord = _coordinator_with_entry_data({CONF_HOST: "truenas.local"})
    coord.hass.config_entries.async_get_entry.return_value = None
    coord.api.username = learned

    with patch.object(coordinator_module.ir, "async_create_issue") as create_mock:
        coord._store_learned_username()

    coord.hass.config_entries.async_get_entry.assert_called_once_with("entry1")
    coord.hass.config_entries.async_update_entry.assert_not_called()
    create_mock.assert_not_called()


@pytest.mark.parametrize("learned", [None, "Claude"])
@pytest.mark.parametrize(
    ("key", "value"), [(CONF_HOST, "other.local"), (CONF_API_KEY, "other-key")]
)
def test_store_learned_username_ignores_a_login_for_old_settings(
    key: str, value: str, learned: str | None
) -> None:
    """Reconfigure writes the entry before the old coordinator is unloaded."""
    data = {CONF_HOST: "truenas.local", CONF_API_KEY: "test-api-key"}
    coord = _coordinator_with_entry_data(data)
    coord.config_entry.data = {**data, key: value}
    coord.api.username = learned

    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._store_learned_username()

    coord.hass.config_entries.async_update_entry.assert_not_called()
    create_mock.assert_not_called()
    delete_mock.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (CONF_HOST, "other.local"),
        (CONF_API_KEY, "other-key"),
        (CONF_VERIFY_SSL, False),
        (CONF_USERNAME, "other"),
    ],
)
def test_connection_fingerprint_changes_with_each_connection_setting(
    key: str, value: object
) -> None:
    """A changed setting must not inherit the previous outage's log dedup."""
    data = {
        CONF_HOST: "truenas.local",
        CONF_API_KEY: "test-api-key",
        CONF_VERIFY_SSL: True,
        CONF_USERNAME: "admin",
    }
    before = coordinator_module._connection_fingerprint(SimpleNamespace(data=data))
    after = coordinator_module._connection_fingerprint(
        SimpleNamespace(data={**data, key: value})
    )

    assert before != after


def test_init_passes_the_stored_username_to_the_api() -> None:
    """The stored owner reaches the API, so the login is auth.login_ex."""
    entry = _config_entry_stub()
    entry.options = {}
    entry.data = {
        **entry.data,
        CONF_NAME: "TrueNAS",
        CONF_VERIFY_SSL: True,
        CONF_USERNAME: "admin",
    }
    with (
        patch.object(
            coordinator_module.DataUpdateCoordinator, "__init__", return_value=None
        ),
        patch.object(coordinator_module, "TrueNASAPI") as api_cls,
        patch.object(coordinator_module, "TrueNASState"),
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        hass = SimpleNamespace(
            data={}, config=SimpleNamespace(components=set()), is_running=True
        )
        coord = TrueNASCoordinator(hass, entry)

    assert api_cls.call_args.kwargs["username"] == "admin"
    assert coord._username_unknown is False
    assert (coord.host, coord._api_key) == ("truenas.local", "key1")
    # Withdrawn at setup already: TrueNAS may be unreachable after Reconfigure.
    delete_mock.assert_called_once_with(hass, DOMAIN, "username_unknown_entry1")


@pytest.mark.parametrize("stored", [{}, {CONF_USERNAME: ""}])
def test_init_keeps_the_username_issue_without_a_stored_username(
    stored: dict[str, str],
) -> None:
    entry = _config_entry_stub()
    entry.options = {}
    entry.data = {**entry.data, CONF_NAME: "TrueNAS", CONF_VERIFY_SSL: True, **stored}
    with (
        patch.object(
            coordinator_module.DataUpdateCoordinator, "__init__", return_value=None
        ),
        patch.object(coordinator_module, "TrueNASAPI"),
        patch.object(coordinator_module, "TrueNASState"),
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        TrueNASCoordinator(
            SimpleNamespace(
                data={}, config=SimpleNamespace(components=set()), is_running=True
            ),
            entry,
        )

    delete_mock.assert_not_called()


def test_store_learned_username_warns_when_the_login_learned_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed auth.me leaves the name unknown; warn about it, store nothing."""
    coord = _coordinator_with_entry_data({CONF_HOST: "truenas.local"})
    coord.api.username = None

    with (
        caplog.at_level("WARNING", logger=coordinator_module.__name__),
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._store_learned_username()

    assert "enter the username under Reconfigure" in caplog.text
    coord.hass.config_entries.async_update_entry.assert_not_called()
    delete_mock.assert_not_called()
    create_mock.assert_called_once()
    args, kwargs = create_mock.call_args
    assert args == (coord.hass, DOMAIN, "username_unknown_entry1")
    assert kwargs["is_fixable"] is False
    assert kwargs["severity"] == coordinator_module.ir.IssueSeverity.WARNING
    assert kwargs["translation_key"] == "username_unknown"
    assert kwargs["translation_placeholders"] == {"host": "truenas.local"}


@pytest.mark.parametrize(
    ("stored", "learned"),
    [
        pytest.param("Claude", None, id="entered under Reconfigure"),
        pytest.param(None, "Claude", id="looked up by a later login"),
    ],
)
def test_store_learned_username_withdraws_the_issue_once_known(
    stored: str | None, learned: str | None
) -> None:
    data = {CONF_HOST: "truenas.local"}
    if stored:
        data[CONF_USERNAME] = stored
    coord = _coordinator_with_entry_data(data)
    coord.api.username = learned

    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._store_learned_username()

    create_mock.assert_not_called()
    delete_mock.assert_called_once_with(coord.hass, DOMAIN, "username_unknown_entry1")


@pytest.mark.parametrize("supported", [True, False])
def test_username_issue_is_tied_to_the_entry_where_supported(
    monkeypatch: pytest.MonkeyPatch, supported: bool
) -> None:
    monkeypatch.setattr(
        coordinator_module, "_ISSUE_SUPPORTS_CONFIG_ENTRY_ID", supported
    )
    coord = _coordinator_with_entry_data({CONF_HOST: "truenas.local"})
    coord.api.username = None

    with patch.object(coordinator_module.ir, "async_create_issue") as create_mock:
        coord._store_learned_username()

    kwargs = create_mock.call_args.kwargs
    assert kwargs.get("config_entry_id") == ("entry1" if supported else None)
    assert ("config_entry_id" in kwargs) is supported


@pytest.mark.parametrize(
    "connected",
    [
        pytest.param(True, id="still connected"),
        pytest.param(False, id="connection gone again"),
    ],
)
async def test_username_learned_by_a_reconnect_elsewhere_is_picked_up(
    connected: bool,
) -> None:
    """api.query() reconnects on its own, past the coordinator's connect path."""
    coord = _coordinator_with_entry_data({CONF_HOST: "truenas.local"})
    coord.api.connected = MagicMock(return_value=connected)
    coord.api.connect = AsyncMock(return_value=False)
    coord._set_connection_failing = MagicMock()
    coord._connection_failing = True
    coord._connection_failing_error = coord.api.error = "ERR_CONNECTION_REFUSED"
    coord._expected_disconnect_reason = None
    coord._expected_disconnect_deadline = None
    coord.api.username = None
    coord._note_connection_recovered = MagicMock()

    async def poll() -> None:
        if connected:
            await coord._async_ensure_connected()
            return
        # Without a connection the poll fails after the pick-up.
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()

    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._store_learned_username()
        await poll()  # unknown: no second notice
        coord.api.username = "Claude"
        await poll()
        await poll()

    create_mock.assert_called_once()
    delete_mock.assert_called_once_with(coord.hass, DOMAIN, "username_unknown_entry1")
    coord.hass.config_entries.async_update_entry.assert_called_once_with(
        coord.config_entry,
        data={CONF_HOST: "truenas.local", CONF_USERNAME: "Claude"},
    )


def test_username_issue_has_its_texts() -> None:
    strings = json.loads(
        (Path(coordinator_module.__file__).parent / "strings.json").read_text("utf-8")
    )
    issue = strings["issues"][coordinator_module.ISSUE_USERNAME_UNKNOWN]
    assert "{host}" in issue["title"]
    assert "{host}" in issue["description"]


async def test_async_ensure_connected_does_not_store_a_username_on_failure() -> None:
    coord = _coordinator_with_entry_data(
        {
            CONF_HOST: "truenas.local",
            CONF_API_KEY: "test-api-key",
            CONF_VERIFY_SSL: True,
        }
    )
    coord.api.username = "Claude"
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "ERR_LOST_QUERY"

    with pytest.raises(coordinator_module.UpdateFailed):
        await coord._async_ensure_connected()

    coord.hass.config_entries.async_update_entry.assert_not_called()


async def test_async_ensure_connected_stores_the_learned_username() -> None:
    """A fresh login that learned the owner saves it, so the next one is login_ex."""
    coord = _coordinator_with_entry_data({CONF_HOST: "truenas.local"})
    coord.api.username = "Claude"
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=True)

    await coord._async_ensure_connected()

    coord.hass.config_entries.async_update_entry.assert_called_once_with(
        coord.config_entry,
        data={CONF_HOST: "truenas.local", CONF_USERNAME: "Claude"},
    )


async def test_async_ensure_connected_logs_error_once_then_debug_then_recovers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """First failed connect logs an ERROR, repeat failures only log at DEBUG
    (no spam every 60s poll while e.g. deliberately shut down), and
    recovery logs one INFO line -- see #145.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "ERR_LOST_QUERY"
    coord.host = "truenas.local"

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert any(
            r.levelname == "ERROR" and "connection failed" in r.message
            for r in caplog.records
        )
        assert coord._connection_failing is True
        coord.api.connect.assert_awaited_with(quiet=False)

        caplog.clear()
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert not any(r.levelname == "ERROR" for r in caplog.records)
        assert any(
            r.levelname == "DEBUG" and "still failing" in r.message
            for r in caplog.records
        )
        assert coord._connection_failing is True
        coord.api.connect.assert_awaited_with(quiet=True)

        caplog.clear()
        coord.api.connected = MagicMock(return_value=True)
        await coord._async_ensure_connected()  # must not raise
        assert any(
            r.levelname == "INFO" and "recovered" in r.message for r in caplog.records
        )
        assert coord._connection_failing is False


async def test_async_ensure_connected_relogs_error_when_failure_reason_changes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure cause change mid-outage must re-log ERROR once, not stay

    silently pinned to DEBUG for whatever error code was first seen -- the
    dedup marker now persists the ERR_* code itself (see
    _connection_failing_error), not just a bare failing/not-failing bool, so
    this must be re-detected even without a recovery in between.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "ERR_LOST_QUERY"
    coord.host = "truenas.local"

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert coord._connection_failing_error == "ERR_LOST_QUERY"

        # Same cause again: still deduped to DEBUG, no new ERROR.
        caplog.clear()
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert not any(r.levelname == "ERROR" for r in caplog.records)

        # Cause changes without ever recovering in between.
        caplog.clear()
        coord.api.error = "ERR_LOST_LOGIN"
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert any(
            r.levelname == "ERROR" and "failure changed" in r.message
            for r in caplog.records
        )
        assert coord._connection_failing is True
        assert coord._connection_failing_error == "ERR_LOST_LOGIN"
        # Must actually go through the setter (re-persisting into hass.data),
        # not just reassign the in-memory attribute -- otherwise a later
        # setup-retry recreation would seed the stale pre-change code again.
        assert (
            coordinator_module._seed_connection_failing(coord.hass, coord.config_entry)
            == "ERR_LOST_LOGIN"
        )

        # The new cause is now itself deduped to DEBUG on repeat.
        caplog.clear()
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert not any(r.levelname == "ERROR" for r in caplog.records)


async def test_async_ensure_connected_recovers_via_reconnect_without_flapping(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A host that never reports connected() == True between polls (e.g.
    reconnecting fresh every cycle) but whose connect() call succeeds must
    still clear _connection_failing and log recovery -- otherwise a later,
    genuinely new failure would be silently deduped to DEBUG forever.
    """
    coord = _bare_coordinator()
    coord._store_learned_username = MagicMock()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "ERR_LOST_QUERY"
    coord.host = "truenas.local"

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert coord._connection_failing is True
        coord.api.connect.assert_awaited_with(quiet=False)

        # connect() itself succeeds now, but connected() is still False on
        # entry (e.g. the client reconnects fresh every poll).
        coord.api.connect = AsyncMock(return_value=True)
        caplog.clear()
        await coord._async_ensure_connected()  # must not raise
        assert any(
            r.levelname == "INFO" and "recovered" in r.message for r in caplog.records
        )
        assert coord._connection_failing is False

        # A subsequent, genuinely new failure must log ERROR again, not be
        # swallowed by a stale dedup flag.
        coord.api.connect = AsyncMock(return_value=False)
        coord.api.error = "ERR_LOST_LOGIN"
        caplog.clear()
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        coord.api.connect.assert_awaited_with(quiet=False)
        assert any(
            r.levelname == "ERROR" and "connection failed" in r.message
            for r in caplog.records
        )
        assert coord._connection_failing is True


async def test_note_expected_disconnect_dedups_first_failure_to_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A disconnect anticipated via note_expected_disconnect() (e.g. right

    after a successful system.shutdown/system.reboot RPC) must skip the
    first-time ERROR entirely once actually observed -- see #145's
    follow-up report that a deliberate shutdown still logged one ERROR
    traceback.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "handshake_timeout"
    coord.host = "truenas.local"

    coord.note_expected_disconnect("shutdown")
    # Not yet folded into the dedup state -- only consumed once a reconnect
    # is actually attempted (see the "still connected" race test below).
    assert coord._connection_failing is False

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert not any(r.levelname == "ERROR" for r in caplog.records)
        assert any(
            r.levelname == "DEBUG" and "requested shutdown" in r.message
            for r in caplog.records
        )
        coord.api.connect.assert_awaited_once_with(quiet=True)
        assert coord._connection_failing is True
        # Consumed: a later, unrelated arming decision must start fresh.
        assert coord._expected_disconnect_reason is None

        # Repeat failures keep deduping as usual.
        caplog.clear()
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert not any(r.levelname == "ERROR" for r in caplog.records)
        coord.api.connect.assert_awaited_with(quiet=True)

        # Recovery echoes the reason, then clears it.
        caplog.clear()
        coord.api.connected = MagicMock(return_value=True)
        await coord._async_ensure_connected()  # must not raise
        assert any(
            r.levelname == "INFO"
            and "recovered" in r.message
            and "shutdown" in r.message
            for r in caplog.records
        )
        assert coord._connection_failing is False
        assert coord._connection_failing_reason is None


async def test_note_expected_disconnect_recovers_on_first_attempt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A disconnect that is observed and reconnects successfully on the very

    first attempt must still echo the requested-shutdown/reboot reason, even
    though _connection_failing was never set True for this episode (that
    only happens in the failure branch) -- otherwise _note_connection_recovered
    silently discards the reason note_expected_disconnect recorded, and the
    fast-recovery case gets no log at all. See Sourcery's review on PR #153.
    """
    coord = _bare_coordinator()
    coord._store_learned_username = MagicMock()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=True)
    coord.host = "truenas.local"

    coord.note_expected_disconnect("reboot")

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        await coord._async_ensure_connected()  # must not raise
        assert any(
            r.levelname == "INFO" and "recovered" in r.message and "reboot" in r.message
            for r in caplog.records
        )
        assert coord._connection_failing is False
        assert coord._expected_disconnect_reason is None


async def test_note_expected_disconnect_survives_a_still_connected_poll(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A poll landing before the websocket has actually dropped (TrueNAS

    keeps it up for a few seconds to tens of seconds while exporting pools/
    stopping services after the shutdown/reboot RPC returns) must not
    misreport a "recovery" that never happened, nor discard the pending
    reason before the real disconnect follows -- otherwise that real
    disconnect logs a full first-time ERROR again, defeating the dedup
    entirely. See the #145 follow-up and the HIGH-severity review finding
    on the first version of this fix.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.host = "truenas.local"

    coord.note_expected_disconnect("shutdown")

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        # Poll #1: RPC succeeded, but the socket is still up.
        coord.api.connected = MagicMock(return_value=True)
        await coord._async_ensure_connected()  # must not raise
        assert not caplog.records
        assert coord._connection_failing is False
        assert coord._expected_disconnect_reason == "shutdown"

        # Poll #2: the real disconnect has now happened.
        caplog.clear()
        coord.api.connected = MagicMock(return_value=False)
        coord.api.connect = AsyncMock(return_value=False)
        coord.api.error = "handshake_timeout"
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert not any(r.levelname == "ERROR" for r in caplog.records)
        coord.api.connect.assert_awaited_once_with(quiet=True)
        assert coord._connection_failing is True


async def test_note_expected_disconnect_expires_after_grace_period(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A shutdown/reboot that never actually disconnected the host (e.g.

    cancelled on the TrueNAS side) must not mislabel a much later, unrelated
    failure as expected -- see _EXPECTED_DISCONNECT_GRACE.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "handshake_timeout"
    coord.host = "truenas.local"

    coord.note_expected_disconnect("shutdown")
    coord._expected_disconnect_deadline = (
        coordinator_module.dt_util.utcnow() - timedelta(seconds=1)
    )

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_ensure_connected()
        assert any(
            r.levelname == "ERROR" and "connection failed" in r.message
            for r in caplog.records
        )
        coord.api.connect.assert_awaited_once_with(quiet=False)


def _config_entry_stub(
    *,
    entry_id: str = "entry1",
    host: str = "truenas.local",
    api_key: str = "key1",
    verify_ssl: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id=entry_id,
        data={CONF_HOST: host, CONF_API_KEY: api_key, CONF_VERIFY_SSL: verify_ssl},
    )


def test_seed_connection_failing_defaults_to_none() -> None:
    hass = SimpleNamespace(
        data={}, config=SimpleNamespace(components=set()), is_running=True
    )
    entry = _config_entry_stub()
    assert coordinator_module._seed_connection_failing(hass, entry) is None


def test_seed_connection_failing_reads_persisted_marker() -> None:
    entry = _config_entry_stub()
    other_entry = _config_entry_stub(entry_id="other-entry")
    hass = SimpleNamespace(
        data={
            coordinator_module.DOMAIN: {
                coordinator_module._DATA_CONNECTION_FAILING: {
                    "entry1": (
                        coordinator_module._connection_fingerprint(entry),
                        "ERR_LOST_QUERY",
                    )
                }
            }
        }
    )
    assert coordinator_module._seed_connection_failing(hass, entry) == "ERR_LOST_QUERY"
    assert coordinator_module._seed_connection_failing(hass, other_entry) is None


def test_seed_connection_failing_ignores_marker_for_different_target() -> None:
    """A marker left by a since-reconfigured host/API key must not carry over.

    Reproduces the #145 follow-up's critical gap: reconfiguring away from a
    config entry stuck in Home Assistant's SETUP_RETRY state never calls
    async_unload_entry (see clear_persisted_connection_failing's docstring),
    so the marker can only be neutralized here, by fingerprint mismatch, not
    by being explicitly cleared.
    """
    entry = _config_entry_stub()
    hass = SimpleNamespace(
        data={
            coordinator_module.DOMAIN: {
                coordinator_module._DATA_CONNECTION_FAILING: {
                    "entry1": (
                        coordinator_module._connection_fingerprint(entry),
                        "ERR_LOST_QUERY",
                    )
                }
            }
        }
    )
    reconfigured_entry = _config_entry_stub(host="truenas-new.local")
    assert coordinator_module._seed_connection_failing(hass, reconfigured_entry) is None


def test_seed_connection_failing_ignores_marker_for_changed_verify_ssl() -> None:
    """A reconfigure that only flips CONF_VERIFY_SSL must also invalidate the marker.

    Sourcery caught this on PR #153: CONF_VERIFY_SSL changes how the
    connection is actually established and is set via the same reconfigure
    flow as host/API key, so it belongs in the fingerprint alongside them --
    otherwise the first failure after such a reconfigure stays wrongly
    deduped to DEBUG instead of producing a fresh ERROR diagnostic.
    """
    entry = _config_entry_stub(verify_ssl=True)
    hass = SimpleNamespace(
        data={
            coordinator_module.DOMAIN: {
                coordinator_module._DATA_CONNECTION_FAILING: {
                    "entry1": (
                        coordinator_module._connection_fingerprint(entry),
                        "ERR_LOST_QUERY",
                    )
                }
            }
        }
    )
    reconfigured_entry = _config_entry_stub(verify_ssl=False)
    assert coordinator_module._seed_connection_failing(hass, reconfigured_entry) is None


async def test_connection_failing_survives_coordinator_recreation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dedup must survive the coordinator recreation of a setup retry.

    A setup retry recreates the coordinator (see async_setup_entry), which
    would otherwise reset _connection_failing to False and re-log a fresh
    ERROR every ~10 minutes (the setup-retry backoff cap) while TrueNAS stays
    down. The hass.data mirror written by _set_connection_failing must let a
    *second*, freshly-constructed coordinator instance for the same config
    entry pick the dedup back up and actually behave like a repeat failure
    (DEBUG, not ERROR) -- see the #145 follow-up report.
    """
    hass = SimpleNamespace(
        data={}, config=SimpleNamespace(components=set()), is_running=True
    )
    entry = _config_entry_stub()
    coord = _bare_coordinator()
    coord.hass = hass
    coord.config_entry = entry
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.connect = AsyncMock(return_value=False)
    coord.api.error = "ERR_LOST_QUERY"
    coord.host = "truenas.local"

    with pytest.raises(coordinator_module.UpdateFailed):
        await coord._async_ensure_connected()
    assert coord._connection_failing is True

    # A brand-new coordinator instance for the *same* config entry, exactly
    # as TrueNASCoordinator.__init__ seeds self._connection_failing(_error).
    coord2 = _bare_coordinator()
    coord2.hass = hass
    coord2.config_entry = entry
    coord2._connection_failing_error = coordinator_module._seed_connection_failing(
        hass, entry
    )
    coord2._connection_failing = coord2._connection_failing_error is not None
    coord2.api = MagicMock()
    coord2.api.connected = MagicMock(return_value=False)
    coord2.api.connect = AsyncMock(return_value=False)
    coord2.api.error = "ERR_LOST_QUERY"
    coord2.host = "truenas.local"

    caplog.clear()
    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        with pytest.raises(coordinator_module.UpdateFailed):
            await coord2._async_ensure_connected()
        assert not any(r.levelname == "ERROR" for r in caplog.records)
        assert any(
            r.levelname == "DEBUG" and "still failing" in r.message
            for r in caplog.records
        )
        coord2.api.connect.assert_awaited_with(quiet=True)

    # Recovery on either instance clears the persisted marker too.
    coord2.api.connected = MagicMock(return_value=True)
    await coord2._async_ensure_connected()  # must not raise
    assert coord2._connection_failing is False
    assert coordinator_module._seed_connection_failing(hass, entry) is None


async def test_init_seeds_connection_failing_from_hass_data() -> None:
    """Exercise the real TrueNASCoordinator.__init__ seeding line directly.

    Unlike the bare-instance tests above (which set _connection_failing by
    hand), this drives the actual constructor so a regression there (wrong
    attribute, wrong hass.data key, or reverting to a hardcoded False) would
    fail this test even though it can't otherwise use the full Home
    Assistant test harness on this platform -- see the module docstring.
    """
    entry = _config_entry_stub()
    entry.options = {}
    entry.data = {**entry.data, CONF_NAME: "TrueNAS", CONF_VERIFY_SSL: True}
    hass = SimpleNamespace(
        data={
            coordinator_module.DOMAIN: {
                coordinator_module._DATA_CONNECTION_FAILING: {
                    "entry1": (
                        coordinator_module._connection_fingerprint(entry),
                        "ERR_LOST_QUERY",
                    )
                }
            }
        },
        is_running=True,
    )

    with (
        patch.object(
            coordinator_module.DataUpdateCoordinator, "__init__", return_value=None
        ),
        patch.object(coordinator_module, "TrueNASAPI") as api_cls,
        patch.object(coordinator_module, "TrueNASState"),
    ):
        coord = TrueNASCoordinator(hass, entry)

    assert coord._connection_failing is True
    assert coord._connection_failing_error == "ERR_LOST_QUERY"
    # No username stored yet: the API logs in without one and learns it.
    assert api_cls.call_args.kwargs["username"] is None
    # A fresh coordinator starts with an unknown version, not a fake (0, 0).
    assert coord._version is None
    assert coord._version_parse_warned is False
    # The scrub buttons serialize on it (#204); the test fake has its own.
    assert isinstance(coord.scrub_lock, asyncio.Lock)


@pytest.mark.parametrize("host", ["user@nas.local", "nas local", ""])
def test_init_rejected_host_raises_config_entry_error(
    host: str, repo_root: Path
) -> None:
    """A stored host aiotruenas refuses ends setup with a translated error.

    aiotruenas 1.10.0 validates the host in the client constructor and raises
    ValueError for strings 1.9.0 still accepted. The real client is used on
    purpose; if "DID NOT RAISE" shows up after an aiotruenas upgrade, it relaxed
    its host validation: drop that host from this list.
    """
    entry = _config_entry_stub(host=host)
    entry.options = {}
    entry.data = {**entry.data, CONF_NAME: "TrueNAS", CONF_VERIFY_SSL: True}
    hass = SimpleNamespace(
        data={}, config=SimpleNamespace(components=set()), is_running=True
    )

    with (
        patch.object(
            coordinator_module.DataUpdateCoordinator, "__init__", return_value=None
        ),
        patch.object(coordinator_module, "TrueNASState"),
        pytest.raises(ConfigEntryError) as excinfo,
    ):
        TrueNASCoordinator(hass, entry)

    assert excinfo.value.translation_domain == coordinator_module.DOMAIN
    assert excinfo.value.translation_key == "invalid_host"
    # The host stays out of the message: it may carry "user:key@" userinfo.
    assert not excinfo.value.translation_placeholders
    # Not chained: HA logs the setup traceback with its cause, and the library's
    # error text could one day include the rejected host (and its userinfo).
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ is True
    # The key must resolve to a real message, or the UI would show the raw key.
    strings = json.loads(
        (repo_root / "custom_components" / "truenas_ce" / "strings.json").read_text(
            encoding="utf-8"
        )
    )
    assert strings["exceptions"][excinfo.value.translation_key]["message"]


async def test_initial_alerts_defaults_match_aiotruenas_keys() -> None:
    """The hand-kept ds["alerts"] defaults must not drift from aiotruenas.

    extra_state_attributes silently skips missing keys, so a renamed/new key
    in aiotruenas (or a typo in DEVICE_ATTRIBUTES_ALERTS) would otherwise just
    drop an attribute without any error.
    """
    entry = _config_entry_stub()
    entry.options = {}
    entry.data = {**entry.data, CONF_NAME: "TrueNAS", CONF_VERIFY_SSL: True}
    hass = SimpleNamespace(
        data={}, config=SimpleNamespace(components=set()), is_running=True
    )
    with (
        patch.object(
            coordinator_module.DataUpdateCoordinator, "__init__", return_value=None
        ),
        patch.object(coordinator_module, "TrueNASAPI"),
        patch.object(coordinator_module, "TrueNASState"),
    ):
        coord = TrueNASCoordinator(hass, entry)

    client = MagicMock()
    client.call = AsyncMock(return_value=[])
    real_alerts = await TrueNASState(client).get_alerts()

    assert set(coord.ds["alerts"]) == set(real_alerts)
    assert set(DEVICE_ATTRIBUTES_ALERTS) <= set(real_alerts)


def test_clear_persisted_connection_failing_removes_entry() -> None:
    hass = SimpleNamespace(
        data={
            coordinator_module.DOMAIN: {
                coordinator_module._DATA_CONNECTION_FAILING: {
                    "entry1": ("fingerprint1", "ERR_LOST_QUERY"),
                    "entry2": ("fingerprint2", "ERR_LOST_LOGIN"),
                }
            }
        }
    )
    coordinator_module.clear_persisted_connection_failing(hass, "entry1")
    assert coordinator_module.DOMAIN in hass.data
    by_entry = hass.data[coordinator_module.DOMAIN][
        coordinator_module._DATA_CONNECTION_FAILING
    ]
    assert by_entry == {"entry2": ("fingerprint2", "ERR_LOST_LOGIN")}


def test_clear_persisted_connection_failing_noop_when_absent() -> None:
    hass = SimpleNamespace(
        data={}, config=SimpleNamespace(components=set()), is_running=True
    )
    coordinator_module.clear_persisted_connection_failing(hass, "entry1")  # no raise


# ---------------------------
#   _async_update_data
# ---------------------------
def _stub_local_issue_checks(coord: TrueNASCoordinator) -> None:
    """Stub the Home Assistant-side issue checks that open every refresh."""
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()


def _stub_all_jobs(coord: TrueNASCoordinator) -> None:
    """Patch every job invoked by ``_async_update_data`` with a no-op AsyncMock."""
    for name in (
        "get_systeminfo",
        "get_interface",
        "get_systemstats",
        "get_service",
        "get_disk",
        "get_dataset",
        "get_vm",
        "get_container",
        "get_directoryservices",
        "get_cloudsync",
        "get_replication",
        "get_rsync",
        "get_snapshottask",
        "get_scrub",
        "get_app",
        "get_app_stats",
        "get_cronjob",
        "get_alerts",
        "get_certificates",
        "get_arc",
        "get_smb",
        "get_ups",
        "get_pool",
        "get_updatecheck",
        "cleanup_upgrade_snapshots",
    ):
        # __name__ set explicitly (AsyncMock's constructor doesn't honor a
        # __name__ kwarg): AsyncMock() alone reports "AsyncMock" for every
        # instance, which would collide all jobs onto one _job_failing dedup
        # key instead of the distinct bound-method names used in prod.
        job = AsyncMock()
        job.__name__ = name
        setattr(coord, name, job)


async def test_run_job_logs_error_once_then_debug_then_recovers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """First failure logs an ERROR traceback, repeat failures only log at
    DEBUG (no spam every poll), and recovery logs one INFO line -- see #134.
    """
    coord = _bare_coordinator()
    job = AsyncMock(side_effect=Exception("boom"))
    job.__name__ = "get_directoryservices"

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        assert await coord._run_job(job) is False
        assert any(
            r.levelname == "ERROR" and "get_directoryservices" in r.message
            for r in caplog.records
        )
        assert "get_directoryservices" in coord._job_failing

        caplog.clear()
        assert await coord._run_job(job) is False
        assert not any(r.levelname == "ERROR" for r in caplog.records)
        assert any(
            r.levelname == "DEBUG" and "get_directoryservices" in r.message
            for r in caplog.records
        )
        assert "get_directoryservices" in coord._job_failing

        caplog.clear()
        job.side_effect = None
        assert await coord._run_job(job) is True
        assert any(
            r.levelname == "INFO" and "recovered" in r.message for r in caplog.records
        )
        assert "get_directoryservices" not in coord._job_failing


async def test_run_job_scrubs_secrets_from_logged_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither the ERROR line + traceback nor the repeat DEBUG line leak a secret."""
    coord = _bare_coordinator()
    job = AsyncMock(side_effect=RuntimeError("failed with password=PW-SAMPLE"))
    job.__name__ = "get_cloudsync"

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        assert await coord._run_job(job) is False
        job.side_effect = RuntimeError("again with password=PW-SAMPLE")
        assert await coord._run_job(job) is False

    assert any(r.exc_info for r in caplog.records)
    assert "password=**REDACTED**" in caplog.text
    assert "PW-SAMPLE" not in caplog.text


async def test_run_job_permission_denied_logs_warning_and_is_tracked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An EACCES call error logs one WARNING without a traceback and is tracked
    in _job_permission_denied until the job fails otherwise or recovers.
    """
    coord = _bare_coordinator()
    job = AsyncMock(
        side_effect=TrueNASCallError("denied", errname="EACCES", reason="Not allowed")
    )
    job.__name__ = "get_systeminfo"

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        assert await coord._run_job(job) is False

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "get_systeminfo" in warnings[0].message
    assert "privilege" in warnings[0].message
    assert not any(r.levelname == "ERROR" or r.exc_info for r in caplog.records)
    assert coord._job_failing == {"get_systeminfo"}
    assert coord._job_permission_denied == {"get_systeminfo"}

    job.side_effect = TrueNASCallError("boom", errname="EINVAL")
    assert await coord._run_job(job) is False
    assert coord._job_permission_denied == set()

    job.side_effect = TrueNASCallError("denied", errname="EACCES")
    assert await coord._run_job(job) is False
    assert coord._job_permission_denied == {"get_systeminfo"}

    job.side_effect = None
    assert await coord._run_job(job) is True
    assert coord._job_failing == set()
    assert coord._job_permission_denied == set()


async def test_run_job_permission_denied_warning_is_deduped_and_scrubbed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A persistent EACCES warns once (then DEBUG), without leaking secrets."""
    coord = _bare_coordinator()
    job = AsyncMock(
        side_effect=TrueNASCallError("denied password=PW-SAMPLE", errname="EACCES")
    )
    job.__name__ = "get_disk"

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        for _ in range(3):
            assert await coord._run_job(job) is False

    assert sum(r.levelname == "WARNING" for r in caplog.records) == 1
    assert sum("still failing" in r.message for r in caplog.records) == 2
    assert "PW-SAMPLE" not in caplog.text
    assert coord._job_permission_denied == {"get_disk"}


async def test_run_job_warns_when_failure_turns_into_permission_denied(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A job already failing for another reason still warns once its cause
    becomes EACCES, instead of hiding the new cause in a DEBUG line.
    """
    coord = _bare_coordinator()
    job = AsyncMock(side_effect=TrueNASCallError("boom", errname="EINVAL"))
    job.__name__ = "get_disk"

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        assert await coord._run_job(job) is False
        assert any(r.levelname == "ERROR" and r.exc_info for r in caplog.records)
        assert coord._job_permission_denied == set()

        caplog.clear()
        job.side_effect = TrueNASCallError("denied", errname="EACCES")
        assert await coord._run_job(job) is False

    assert sum(r.levelname == "WARNING" for r in caplog.records) == 1
    assert not any(r.levelname == "ERROR" or r.exc_info for r in caplog.records)
    assert coord._job_permission_denied == {"get_disk"}


# ---------------------------
#   is_data_path_failing
# ---------------------------
def test_is_data_path_failing_false_when_nothing_failing() -> None:
    coord = _bare_coordinator()
    coord.state = MagicMock(stale_endpoints=frozenset())
    assert coord.is_data_path_failing("pool") is False


def test_is_data_path_failing_true_for_a_failing_job() -> None:
    """A job that keeps raising (tracked via _job_failing) marks its own
    ds key(s) failing, e.g. get_dataset -> "dataset"."""
    coord = _bare_coordinator()
    coord.state = MagicMock(stale_endpoints=frozenset())
    coord._job_failing = {"get_dataset"}
    assert coord.is_data_path_failing("dataset") is True
    assert coord.is_data_path_failing("pool") is False


def test_is_data_path_failing_covers_every_path_of_a_multi_path_job() -> None:
    """A single failing job can own more than one ds key; each is reported.

    No current job actually owns more than one key (_JOB_DATA_PATHS'
    real-world entries are all one-tuples), so this patches in a synthetic
    two-path job to exercise the ``for ... in data_paths`` branch itself
    rather than leaving it untested defense-in-depth code.
    """
    coord = _bare_coordinator()
    coord.state = MagicMock(stale_endpoints=frozenset())
    coord._job_failing = {"get_combo"}
    with patch.dict(
        coordinator_module._JOB_DATA_PATHS, {"get_combo": ("combo_a", "combo_b")}
    ):
        assert coord.is_data_path_failing("combo_a") is True
        assert coord.is_data_path_failing("combo_b") is True
    assert coord.is_data_path_failing("combo_a") is False


def test_is_data_path_failing_true_for_a_stale_endpoint() -> None:
    """A TrueNASState method that swallows a failed/malformed primary result
    (aiotruenas>=1.5.5's stale_endpoints) marks its ds key failing too, even
    though the backing job itself never raised."""
    coord = _bare_coordinator()
    coord.state = MagicMock(stale_endpoints=frozenset({"smb"}))
    assert coord.is_data_path_failing("smb") is True
    assert coord.is_data_path_failing("ups") is False


def test_is_data_path_failing_true_while_system_info_is_stale() -> None:
    """system_info comes from TrueNASSystem now: get_systeminfo() keeps the
    previous values over a malformed response and sets _system_info_stale,
    which is the signal here -- TrueNASState's stale_endpoints no longer
    covers it."""
    coord = _bare_coordinator()
    coord.state = MagicMock(stale_endpoints=frozenset({"system_info"}))
    assert coord.is_data_path_failing("system_info") is False

    coord._system_info_stale = True
    assert coord.is_data_path_failing("system_info") is True
    assert coord.is_data_path_failing("interface") is False


def test_is_data_path_failing_ignores_a_data_path_outside_the_allowlist() -> None:
    """_STALE_ENDPOINT_DATA_PATHS is an explicit allowlist, not "any name
    state.stale_endpoints returns" -- a name outside it (here "arc", which
    aiotruenas itself never reports since get_arc() always raises instead of
    swallowing a failure) must not surface via is_data_path_failing."""
    coord = _bare_coordinator()
    coord.state = MagicMock(stale_endpoints=frozenset({"arc"}))
    assert coord.is_data_path_failing("arc") is False


def test_is_data_path_failing_combines_job_and_stale_endpoint_signals() -> None:
    """Either signal alone is sufficient -- this exercises both true at once,

    not just each in isolation (see the dedicated single-signal tests for
    those).
    """
    coord = _bare_coordinator()
    coord.state = MagicMock(stale_endpoints=frozenset({"pool"}))
    coord._job_failing = {"get_pool"}
    assert coord.is_data_path_failing("pool") is True


async def test_async_update_data_get_updatecheck_failure_does_not_crash() -> None:
    """The throttled update-check call is routed through _run_job too, so a
    failure there degrades that one value instead of failing the whole
    coordinator refresh and taking every entity unavailable with it (#134).

    The throttle timestamp must NOT advance on failure: doing so would let a
    single transient error silently suppress update checks for 12h instead
    of retrying on the next poll.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord.last_updatecheck_update = datetime(1970, 1, 1, tzinfo=UTC)
    _stub_all_jobs(coord)
    coord.get_updatecheck = AsyncMock(side_effect=Exception("boom"))
    coord.get_updatecheck.__name__ = "get_updatecheck"
    coord.ds = {"system_info": {"hostname": "truenas"}}

    before = coord.last_updatecheck_update
    result = await coord._async_update_data()  # must not raise

    assert result is coord.ds
    coord.get_updatecheck.assert_awaited_once()
    assert coord.last_updatecheck_update == before


async def test_async_update_data_get_updatecheck_success_advances_throttle() -> None:
    """A successful update check does advance the throttle timestamp, so the
    next poll waits the full 12h again instead of re-checking immediately.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord.last_updatecheck_update = datetime(1970, 1, 1, tzinfo=UTC)
    _stub_all_jobs(coord)
    coord.ds = {"system_info": {"hostname": "truenas"}}

    before = coord.last_updatecheck_update
    await coord._async_update_data()

    coord.get_updatecheck.assert_awaited_once()
    assert coord.last_updatecheck_update > before


async def test_async_update_data_runs_jobs_when_connected() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord.last_updatecheck_update = datetime(1970, 1, 1, tzinfo=UTC)
    _stub_all_jobs(coord)
    coord.ds = {"foo": "bar", "system_info": {"hostname": "truenas"}}

    result = await coord._async_update_data()

    coord.get_systeminfo.assert_awaited_once()
    coord.get_interface.assert_awaited_once()
    coord.get_pool.assert_awaited_once()
    coord.get_app_stats.assert_awaited_once()
    coord.get_updatecheck.assert_awaited_once()
    assert result is coord.ds


async def test_async_update_data_updates_legacy_issue_before_rollback_clear() -> None:
    """The file check must run first: it decides whether a rollback is possible."""
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    order = MagicMock()
    order.attach_mock(AsyncMock(), "legacy")
    order.attach_mock(MagicMock(), "clear")
    coord._async_update_legacy_entry_issue = order.legacy
    coord._clear_stale_migration_rollback_issue = order.clear
    coord.last_updatecheck_update = datetime(1970, 1, 1, tzinfo=UTC)
    _stub_all_jobs(coord)
    coord.ds = {"system_info": {"hostname": "truenas"}}

    await coord._async_update_data()

    assert order.mock_calls == [call.legacy(), call.clear()]
    # Call order alone would pass for a never-awaited coroutine too.
    order.legacy.assert_awaited_once()


async def test_async_update_data_checks_legacy_issue_while_nas_unreachable() -> None:
    """The checks are Home Assistant-side: an offline NAS must not skip them."""
    coord = _bare_coordinator()
    coord._async_ensure_connected = AsyncMock(
        side_effect=coordinator_module.UpdateFailed("offline")
    )
    _stub_local_issue_checks(coord)

    with pytest.raises(coordinator_module.UpdateFailed):
        await coord._async_update_data()

    coord._async_update_legacy_entry_issue.assert_awaited_once()
    coord._clear_stale_migration_rollback_issue.assert_called_once()


def test_sync_statistics_issue_restores_from_cache_without_spook() -> None:
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder"}
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._sync_statistics_issue_before_poll()
    create_mock.assert_called_once()
    delete_mock.assert_not_called()
    assert create_mock.call_args.args[:3] == (
        coord.hass,
        DOMAIN,
        coord._statistics_issue_id(),
    )


async def test_async_update_data_restores_issue_when_legacy_check_raises() -> None:
    """Restore runs before the precheck, so a failing check cannot leave it missing."""
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder"}
    coord._async_update_legacy_entry_issue = AsyncMock(
        side_effect=OSError("filesystem")
    )
    coord._clear_stale_migration_rollback_issue = MagicMock()

    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
        pytest.raises(OSError),
    ):
        await coord._async_update_data()

    create_mock.assert_called_once()
    delete_mock.assert_not_called()


def test_sync_statistics_issue_deletes_when_ignored_without_spook() -> None:
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder"}
    coord.config_entry.options = {CONF_STATISTICS_CLEANUP_IGNORED: True}
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._sync_statistics_issue_before_poll()
    create_mock.assert_not_called()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )


def test_sync_statistics_issue_follows_spook_between_polls() -> None:
    """The same cached orphans: silent while Spook is loaded, raised once it is gone."""
    coord = _orphan_statistics_coordinator()
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord.hass.config.components = {"recorder", "spook"}
        coord._sync_statistics_issue_before_poll()
        create_mock.assert_not_called()
        delete_mock.assert_called_once()

        coord.hass.config.components = {"recorder"}
        coord._sync_statistics_issue_before_poll()
        create_mock.assert_called_once()
        assert create_mock.call_args.kwargs["translation_placeholders"] == {
            "count": "1"
        }
        assert delete_mock.call_count == 1

        coord.hass.config.components = {"recorder", "spook"}
        coord._sync_statistics_issue_before_poll()
        assert create_mock.call_count == 1
        assert delete_mock.call_count == 2


@pytest.mark.parametrize("components", [{"spook"}, {"recorder"}])
async def test_async_update_data_survives_a_failing_statistics_sync(
    components: set[str], caplog: pytest.LogCaptureFixture
) -> None:
    """A Repairs failure before the poll is logged and the poll still starts."""
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = components
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord._async_ensure_connected = AsyncMock(side_effect=OSError("stop here"))

    with (
        patch.object(
            coordinator_module.ir, "async_create_issue", side_effect=RuntimeError("ir")
        ) as create_mock,
        patch.object(
            coordinator_module.ir, "async_delete_issue", side_effect=RuntimeError("ir")
        ) as delete_mock,
        pytest.raises(OSError, match="stop here"),
    ):
        await coord._async_update_data()

    # The poll carried on past the failed Repairs call, up to the connection step.
    coord._async_update_legacy_entry_issue.assert_awaited_once()
    coord._async_ensure_connected.assert_awaited_once()
    # The Repairs call itself failed (not an earlier step), on the branch under test.
    if "spook" in components:
        delete_mock.assert_called_once()
        create_mock.assert_not_called()
    else:
        create_mock.assert_called_once()
        delete_mock.assert_not_called()
    assert "Could not sync the statistics repair" in caplog.text


def test_update_statistics_issue_logs_the_suppression_while_spook_loaded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder", "spook"}
    with (
        caplog.at_level(logging.DEBUG, logger=coordinator_module.__name__),
        patch.object(coordinator_module.ir, "async_create_issue"),
        patch.object(coordinator_module.ir, "async_delete_issue"),
    ):
        coord._update_statistics_issue()
    assert "suppressed (spook loaded)" in caplog.text


def test_sync_statistics_issue_no_cache_no_create_without_spook() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.hass.config.components = {"recorder"}
    coord.orphaned_statistics = []
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._sync_statistics_issue_before_poll()
    create_mock.assert_not_called()
    delete_mock.assert_not_called()


async def test_async_update_data_withdraws_issue_when_legacy_check_raises() -> None:
    """A failing precheck must not keep a duplicate of Spook's repair alive."""
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = {"spook"}
    coord._async_update_legacy_entry_issue = AsyncMock(
        side_effect=OSError("filesystem")
    )
    coord._clear_stale_migration_rollback_issue = MagicMock()

    with (
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
        pytest.raises(OSError),
    ):
        await coord._async_update_data()

    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )


async def test_async_update_data_withdraws_issue_while_nas_unreachable() -> None:
    """A failing poll must not leave a duplicate of Spook's repair behind."""
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = {"spook"}
    coord._async_ensure_connected = AsyncMock(
        side_effect=coordinator_module.UpdateFailed("offline")
    )
    _stub_local_issue_checks(coord)

    with (
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
        pytest.raises(coordinator_module.UpdateFailed),
    ):
        await coord._async_update_data()

    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )


async def test_async_update_data_survives_get_app_stats_failure() -> None:
    """get_app_stats now runs after the gather, on its own: a failure there
    must still be tracked for is_data_path_failing("app_stats") without
    skipping the steps that follow it or failing the whole refresh.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord.last_updatecheck_update = datetime(1970, 1, 1, tzinfo=UTC)
    _stub_all_jobs(coord)
    coord.get_app_stats.side_effect = coordinator_module.UpdateFailed("boom")
    coord.ds = {"system_info": {"hostname": "truenas"}}

    result = await coord._async_update_data()  # must not raise

    assert result is coord.ds
    assert "get_app_stats" in coord._job_failing
    coord.get_updatecheck.assert_awaited_once()
    coord.async_detect_orphaned_statistics.assert_awaited_once()


async def test_async_update_data_runs_get_app_stats_after_get_app() -> None:
    """get_app_stats skips the app.stats subscription while ds["app"] is
    empty, so it must run after get_app() has populated it -- otherwise the
    first refresh after a restart never subscribes and the app network
    sensors stay unavailable for an extra poll interval.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord.last_updatecheck_update = datetime(1970, 1, 1, tzinfo=UTC)
    _stub_all_jobs(coord)
    coord.ds = {"system_info": {"hostname": "truenas"}, "app": {}}

    async def _fake_get_app() -> None:
        # Yield first so a get_app_stats sharing the same gather would run
        # before ds["app"] is filled, as it did in production.
        await asyncio.sleep(0)
        coord.ds["app"] = {"plex": {"name": "plex"}}

    seen_apps: list[dict[str, object]] = []

    async def _fake_get_app_stats() -> None:
        seen_apps.append(dict(coord.ds["app"]))

    coord.get_app = AsyncMock(side_effect=_fake_get_app)
    coord.get_app.__name__ = "get_app"
    coord.get_app_stats = AsyncMock(side_effect=_fake_get_app_stats)
    coord.get_app_stats.__name__ = "get_app_stats"

    await coord._async_update_data()

    assert seen_apps == [{"plex": {"name": "plex"}}]


async def test_async_update_data_skips_jobs_when_disconnected() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    _stub_all_jobs(coord)

    with pytest.raises(coordinator_module.UpdateFailed):
        await coord._async_update_data()

    coord.get_systeminfo.assert_not_awaited()
    coord.get_app_stats.assert_not_awaited()
    # The clean-up deletes data: never attempt it without a connection.
    coord.cleanup_upgrade_snapshots.assert_not_awaited()


async def test_async_update_data_swallows_snapshot_cleanup_exceptions() -> None:
    """A failing clean-up must not take the whole poll (all entities) down."""
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord.last_updatecheck_update = datetime.now(UTC)
    _stub_all_jobs(coord)
    coord.cleanup_upgrade_snapshots = AsyncMock(side_effect=Exception("boom"))
    coord.cleanup_upgrade_snapshots.__name__ = "cleanup_upgrade_snapshots"
    coord.config_entry.options = {CONF_SNAPSHOT_RETENTION_DAYS: 7}
    coord.ds = {"system_info": {"hostname": "truenas"}}

    result = await coord._async_update_data()  # must not raise

    assert result is coord.ds
    coord.cleanup_upgrade_snapshots.assert_awaited_once()
    assert coord._snapshot_cleanup_task is not None
    assert await coord._snapshot_cleanup_task is False  # logged by _run_job


def _hanging_cleanup_coordinator() -> tuple[TrueNASCoordinator, AsyncMock]:
    """Pollable coordinator whose snapshot clean-up never returns."""
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord.last_updatecheck_update = datetime.now(UTC)
    _stub_all_jobs(coord)

    async def _hang() -> None:
        await asyncio.Event().wait()

    cleanup = AsyncMock(side_effect=_hang)
    cleanup.__name__ = "cleanup_upgrade_snapshots"
    coord.cleanup_upgrade_snapshots = cleanup
    coord.config_entry.options = {CONF_SNAPSHOT_RETENTION_DAYS: 7}
    coord.ds = {"system_info": {"hostname": "truenas"}}
    return coord, cleanup


async def test_async_update_data_creates_no_cleanup_task_while_it_is_off() -> None:
    """The default (retention 0) must not add a no-op task to every poll."""
    coord, cleanup = _hanging_cleanup_coordinator()
    coord.config_entry.options = {}
    coord._snapshot_cleanup_failing = True
    coord._snapshot_delete_failed = {"tank/ix-apps@ix-app-upgrade-a"}

    await coord._async_update_data()

    assert coord._snapshot_cleanup_task is None
    cleanup.assert_not_awaited()
    # The state the clean-up kept is still dropped once the option is off.
    assert not coord._snapshot_cleanup_failing
    assert not coord._snapshot_delete_failed


async def test_async_update_data_creates_no_cleanup_task_before_it_is_due() -> None:
    coord, cleanup = _hanging_cleanup_coordinator()
    coord.last_snapshot_cleanup = datetime.now(UTC)

    await coord._async_update_data()

    assert coord._snapshot_cleanup_task is None
    cleanup.assert_not_awaited()


async def test_async_update_data_does_not_wait_for_the_snapshot_cleanup() -> None:
    """A hanging clean-up delays no poll, and no second one is started."""
    coord, cleanup = _hanging_cleanup_coordinator()

    try:
        async with asyncio.timeout(5):
            assert await coord._async_update_data() is coord.ds
            first = coord._snapshot_cleanup_task
            assert await coord._async_update_data() is coord.ds

        assert first is not None
        assert not first.done()
        assert coord._snapshot_cleanup_task is first
        cleanup.assert_awaited_once()
    finally:
        await coord.stop_snapshot_cleanup()


async def test_async_update_data_starts_a_new_cleanup_after_the_last_ended() -> None:
    coord, _ = _hanging_cleanup_coordinator()
    cleanup = AsyncMock()
    cleanup.__name__ = "cleanup_upgrade_snapshots"
    coord.cleanup_upgrade_snapshots = cleanup

    await coord._async_update_data()
    await coord._async_update_data()

    assert cleanup.await_count == 2


async def test_async_update_data_starts_cleanup_despite_a_statistics_error() -> None:
    """An error in the statistics check must not starve the clean-up."""
    coord, cleanup = _hanging_cleanup_coordinator()
    coord.async_detect_orphaned_statistics = AsyncMock(side_effect=RuntimeError)

    try:
        with pytest.raises(RuntimeError):
            await coord._async_update_data()

        cleanup.assert_awaited_once()
    finally:
        await coord.stop_snapshot_cleanup()


async def test_stop_snapshot_cleanup_cancels_and_blocks_further_runs() -> None:
    coord, cleanup = _hanging_cleanup_coordinator()
    await coord._async_update_data()
    task = coord._snapshot_cleanup_task
    assert task is not None

    try:
        # Bounded: a missing cancel would otherwise hang here instead of failing.
        async with asyncio.timeout(5):
            await coord.stop_snapshot_cleanup()
        await coord._async_update_data()  # a poll still in flight during unload

        assert task.cancelled()
        assert coord._snapshot_cleanup_task is task
        cleanup.assert_awaited_once()
    finally:
        task.cancel()


async def test_stop_snapshot_cleanup_gives_up_on_a_task_that_ignores_the_cancel(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A clean-up stuck in a call must not hold up the unload."""
    monkeypatch.setattr(coordinator_module, "_SNAPSHOT_CLEANUP_STOP_TIMEOUT", 0.01)
    coord, cleanup = _hanging_cleanup_coordinator()
    release = asyncio.Event()

    async def _stubborn() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()  # keeps running after the cancel
            raise

    cleanup.side_effect = _stubborn
    await coord._async_update_data()
    task = coord._snapshot_cleanup_task
    assert task is not None

    try:
        with caplog.at_level("WARNING", logger=coordinator_module.__name__):
            await coord.stop_snapshot_cleanup()

        assert not task.done()
        assert "did not stop in time" in caplog.text
    finally:
        release.set()
        await asyncio.wait((task,))


async def test_stop_snapshot_cleanup_without_a_run_is_a_no_op() -> None:
    coord = _bare_coordinator()

    await coord.stop_snapshot_cleanup()

    assert coord._snapshot_cleanup_stopped is True


async def test_interrupted_snapshot_delete_is_logged_and_stays_cancelled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.query = AsyncMock(side_effect=asyncio.CancelledError)

    with (
        caplog.at_level("INFO", logger=coordinator_module.__name__),
        pytest.raises(asyncio.CancelledError),
    ):
        await coord._delete_upgrade_snapshot("Tank/a@ix-app-upgrade-a-1", 7)

    assert "Tank/a@ix-app-upgrade-a-1 was interrupted" in caplog.text


async def test_async_update_data_swallows_job_exceptions() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    coord.last_updatecheck_update = datetime.now(UTC)
    _stub_all_jobs(coord)
    coord.get_service = AsyncMock(side_effect=Exception("boom"))
    coord.ds = {"system_info": {"hostname": "truenas"}}

    result = await coord._async_update_data()  # must not raise

    assert result is coord.ds


async def test_async_update_data_raises_when_system_info_missing() -> None:
    """A first refresh missing system.info must not be reported as successful."""
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    _stub_all_jobs(coord)
    _stub_local_issue_checks(coord)
    coord.ds = {"system_info": {}}

    with pytest.raises(coordinator_module.UpdateFailed):
        await coord._async_update_data()

    coord.get_systeminfo.assert_awaited_once()
    coord.get_interface.assert_not_awaited()
    coord.get_pool.assert_not_awaited()


async def test_async_update_data_raises_when_hostname_is_unknown_sentinel() -> None:
    """A backfilled "unknown" hostname (ensure_vals default) must fail too.

    Distinct from test_async_update_data_raises_when_system_info_missing:
    here the "hostname" key is present -- as it always is after any
    dict-shaped reply, thanks to parse_api's ensure_vals default -- but
    carries the sentinel value that means the field was never actually
    populated by TrueNAS.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    _stub_all_jobs(coord)
    _stub_local_issue_checks(coord)
    coord.ds = {"system_info": {"hostname": "unknown"}}

    with pytest.raises(coordinator_module.UpdateFailed):
        await coord._async_update_data()

    coord.get_systeminfo.assert_awaited_once()
    coord.get_interface.assert_not_awaited()
    coord.get_pool.assert_not_awaited()


async def test_async_update_data_raises_when_hostname_is_none_or_empty() -> None:
    """A dict-shaped reply that explicitly sends "hostname": null/"" keeps that
    literal value instead of being backfilled by ensure_vals (which only
    fills in a default when the key is absent entirely) -- so it must be
    rejected on top of the "unknown" sentinel, not just equality-checked.
    """
    for bad_hostname in (None, ""):
        coord = _bare_coordinator()
        coord.api = MagicMock()
        coord.api.connected = MagicMock(return_value=True)
        coord._async_ensure_connected = AsyncMock()
        _stub_all_jobs(coord)
        _stub_local_issue_checks(coord)
        coord.ds = {"system_info": {"hostname": bad_hostname}}

        with pytest.raises(coordinator_module.UpdateFailed):
            await coord._async_update_data()

        coord.get_systeminfo.assert_awaited_once()
        coord.get_interface.assert_not_awaited()
        coord.get_pool.assert_not_awaited()


async def test_async_update_data_reports_system_info_permission_denied() -> None:
    """A system.info EACCES (e.g. the key's user lost its role after setup)
    fails the refresh with an actionable message, not the generic one.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    _stub_all_jobs(coord)
    _stub_local_issue_checks(coord)
    coord.get_systeminfo.side_effect = TrueNASCallError("denied", errname="EACCES")
    coord.ds = {"system_info": {}}

    with pytest.raises(coordinator_module.UpdateFailed) as excinfo:
        await coord._async_update_data()

    assert str(excinfo.value) == coordinator_module._SYSTEM_INFO_PERMISSION_DENIED
    coord.get_interface.assert_not_awaited()


async def test_async_update_data_keeps_generic_hostname_error_without_eacces() -> None:
    """A stale permission flag is cleared once get_systeminfo succeeds, so an
    empty hostname then reports the generic error, not the permission one.
    """
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    _stub_all_jobs(coord)
    _stub_local_issue_checks(coord)
    coord._job_failing = {"get_systeminfo"}
    coord._job_permission_denied = {"get_systeminfo"}
    coord.ds = {"system_info": {}}

    with pytest.raises(coordinator_module.UpdateFailed) as excinfo:
        await coord._async_update_data()

    message = str(excinfo.value)
    assert message.startswith("Essential system information (hostname)")
    assert "EACCES" not in message
    assert "privilege" not in message
    assert coord._job_permission_denied == set()


# ---------------------------
#   Orphaned statistics / migration rollback lifecycle
# ---------------------------
async def test_async_detect_orphaned_statistics_skips_without_recorder() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = set()
    await coord.async_detect_orphaned_statistics()
    assert coord.orphaned_statistics == []


async def test_async_detect_orphaned_statistics_handles_listing_exception() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = {"recorder"}
    with patch.object(
        coordinator_module,
        "get_instance",
        return_value=MagicMock(
            async_add_executor_job=AsyncMock(side_effect=Exception("boom"))
        ),
    ):
        await coord.async_detect_orphaned_statistics()
    assert coord.orphaned_statistics == []


def _detection_coordinator() -> tuple[TrueNASCoordinator, str]:
    """Return a coordinator wired for orphan detection plus its device slug."""
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = {"recorder"}
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.options = {}
    slug = slugify(DEFAULT_DEVICE_NAME)
    coord._device_slug = slug
    return coord, slug


@contextmanager
def _patched_detection(stat_ids: list[Any], **create_kwargs: Any) -> Iterator[Any]:
    """Patch the recorder listing and the registries; yield the create-issue mock."""
    ent_reg = MagicMock()
    ent_reg.async_get.return_value = None
    with (
        patch.object(
            coordinator_module,
            "get_instance",
            return_value=MagicMock(
                async_add_executor_job=AsyncMock(return_value=stat_ids)
            ),
        ),
        patch.object(coordinator_module.er, "async_get", return_value=ent_reg),
        patch.object(
            coordinator_module.ir, "async_create_issue", **create_kwargs
        ) as create_mock,
    ):
        yield create_mock


async def test_async_detect_orphaned_statistics_filters_matching_ids() -> None:
    """Matching ids are kept, everything else dropped — and the result is sorted."""
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = {"recorder"}
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.options = {}
    slug = slugify(DEFAULT_DEVICE_NAME)
    coord._device_slug = slug
    stat_ids = [
        {"statistic_id": f"sensor.{slug}_cpu_usage", "source": "recorder"},
        {"statistic_id": f"sensor.{slug}_arc_size", "source": "recorder"},
        {"statistic_id": "sensor.unrelated_thing", "source": "recorder"},
        "not-a-dict",
    ]
    ent_reg = MagicMock()
    ent_reg.async_get.return_value = None
    with (
        patch.object(
            coordinator_module,
            "get_instance",
            return_value=MagicMock(
                async_add_executor_job=AsyncMock(return_value=stat_ids)
            ),
        ),
        patch.object(coordinator_module.er, "async_get", return_value=ent_reg),
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
    ):
        await coord.async_detect_orphaned_statistics()

    assert coord.orphaned_statistics == [
        f"sensor.{slug}_arc_size",
        f"sensor.{slug}_cpu_usage",
    ]
    create_mock.assert_called_once()


async def test_async_detect_orphaned_statistics_survives_a_failing_repairs_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Repairs failure after detection is logged and never fails the poll."""
    coord, slug = _detection_coordinator()
    stat_ids = [{"statistic_id": f"sensor.{slug}_cpu_usage", "source": "recorder"}]
    with _patched_detection(stat_ids, side_effect=RuntimeError("ir")) as create_mock:
        await coord.async_detect_orphaned_statistics()

    create_mock.assert_called_once()
    assert coord.orphaned_statistics == [f"sensor.{slug}_cpu_usage"]
    assert "Could not update the statistics repair after the poll" in caplog.text


async def test_async_detect_orphaned_statistics_ignores_other_entrys_device() -> None:
    """Regression (#61): with two TrueNAS config entries, detection used to
    match a fixed global slug, so each entry's coordinator flagged the *other*
    entry's orphaned statistics too and both raised their own duplicate
    Repairs issue for the same global list. Each entry must only see
    statistics whose id matches its own device-name slug.
    """
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = {"recorder"}
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.options = {}
    coord._device_slug = slugify("TrueNAS nuc13")
    stat_ids = [
        {
            "statistic_id": "sensor.truenas_nuc13_certificates_cert_time_until_expiry",
            "source": "recorder",
        },
        {
            "statistic_id": "sensor.truenas_x11dpu_certificates_cert_time_until_expiry",
            "source": "recorder",
        },
    ]
    ent_reg = MagicMock()
    ent_reg.async_get.return_value = None
    with (
        patch.object(
            coordinator_module,
            "get_instance",
            return_value=MagicMock(
                async_add_executor_job=AsyncMock(return_value=stat_ids)
            ),
        ),
        patch.object(coordinator_module.er, "async_get", return_value=ent_reg),
        patch.object(coordinator_module.ir, "async_create_issue"),
    ):
        await coord.async_detect_orphaned_statistics()

    assert coord.orphaned_statistics == [
        "sensor.truenas_nuc13_certificates_cert_time_until_expiry"
    ]


async def test_async_detect_orphaned_statistics_logs_ids_on_change(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The full id list is logged once per change, not on every poll."""
    coord, slug = _detection_coordinator()
    stat_ids = [{"statistic_id": f"sensor.{slug}_cpu_usage", "source": "recorder"}]
    with (
        _patched_detection(stat_ids),
        caplog.at_level("DEBUG", logger=coordinator_module.__name__),
    ):
        await coord.async_detect_orphaned_statistics()
        assert f"sensor.{slug}_cpu_usage" in caplog.text

        caplog.clear()
        await coord.async_detect_orphaned_statistics()

    assert "Orphaned TrueNAS statistics" not in caplog.text


def test_count_statistics_with_data_counts_only_ids_with_rows() -> None:
    hass = MagicMock()
    with patch.object(
        coordinator_module,
        "get_last_statistics",
        side_effect=[{"sensor.a": [{"state": 1}]}, {}],
    ) as stats_mock:
        assert _count_statistics_with_data(hass, ["sensor.a", "sensor.b"]) == 1

    # Pinned on purpose: ``get_last_statistics`` takes a single id as a bare
    # ``str`` and builds ``{statistic_id}`` from it internally. Wrapping it in a
    # list would raise "unhashable type: 'list'", so this asserts the id is
    # never "helpfully" turned into a sequence.
    assert [call.args[2] for call in stats_mock.call_args_list] == [
        "sensor.a",
        "sensor.b",
    ]


async def test_async_count_orphans_with_data_returns_zero_without_orphans() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.orphaned_statistics = []
    assert await coord.async_count_orphans_with_data() == 0


async def test_async_count_orphans_with_data_probes_recorder() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = {"recorder"}
    coord.orphaned_statistics = ["sensor.truenas_a", "sensor.truenas_b"]
    with patch.object(
        coordinator_module,
        "get_instance",
        return_value=MagicMock(async_add_executor_job=AsyncMock(return_value=1)),
    ):
        assert await coord.async_count_orphans_with_data() == 1


async def test_async_count_orphans_with_data_assumes_all_without_recorder() -> None:
    """Without the recorder loaded the probe cannot run: assume the worst case."""
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = set()
    coord.orphaned_statistics = ["sensor.truenas_a"]
    assert await coord.async_count_orphans_with_data() == 1


async def test_async_count_orphans_with_data_falls_back_on_error() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.hass.config.components = {"recorder"}
    coord.orphaned_statistics = ["sensor.truenas_a", "sensor.truenas_b"]
    with patch.object(
        coordinator_module,
        "get_instance",
        return_value=MagicMock(
            async_add_executor_job=AsyncMock(side_effect=Exception("boom"))
        ),
    ):
        assert await coord.async_count_orphans_with_data() == 2


def test_update_statistics_issue_deletes_when_no_orphans() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.options = {}
    coord.orphaned_statistics = []
    with (
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
    ):
        coord._update_statistics_issue()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )
    create_mock.assert_not_called()


def test_update_statistics_issue_skips_creation_when_ignored() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.options = {CONF_STATISTICS_CLEANUP_IGNORED: True}
    coord.orphaned_statistics = ["sensor.truenas_x"]
    with (
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
    ):
        coord._update_statistics_issue()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )
    create_mock.assert_not_called()


def _orphan_statistics_coordinator() -> TrueNASCoordinator:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.options = {}
    coord.orphaned_statistics = ["sensor.truenas_x"]
    return coord


def test_statistics_issue_silent_while_spook_loaded() -> None:
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder", "spook"}
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._update_statistics_issue()
    create_mock.assert_not_called()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )


def test_statistics_issue_silent_while_spook_loaded_and_ignored() -> None:
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder", "spook"}
    coord.config_entry.options = {CONF_STATISTICS_CLEANUP_IGNORED: True}
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._update_statistics_issue()
    create_mock.assert_not_called()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )


def test_sync_statistics_issue_before_poll_removes_issue_without_orphans() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.hass.config.components = {"spook"}
    with patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock:
        coord._sync_statistics_issue_before_poll()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )


def test_sync_statistics_issue_before_poll_noop_without_spook() -> None:
    coord = _bare_coordinator()
    coord.hass = MagicMock()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.hass.config.components = {"recorder"}
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._sync_statistics_issue_before_poll()
    create_mock.assert_not_called()
    delete_mock.assert_not_called()


def test_withdraw_statistics_issue_if_spook_deletes_with_spook_loaded() -> None:
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"spook"}
    with patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock:
        coord.withdraw_statistics_issue_if_spook()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )


def test_withdraw_statistics_issue_if_spook_noop_without_spook_direct() -> None:
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder"}
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord.withdraw_statistics_issue_if_spook()
    create_mock.assert_not_called()
    delete_mock.assert_not_called()


def test_statistics_issue_raised_without_spook() -> None:
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder"}
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._update_statistics_issue()
    create_mock.assert_called_once()
    assert create_mock.call_args.args[:3] == (
        coord.hass,
        DOMAIN,
        coord._statistics_issue_id(),
    )
    delete_mock.assert_not_called()


def test_statistics_issue_not_raised_by_a_refresh_after_the_entry_was_removed() -> None:
    """A refresh still running when the entry is removed must not bring it back."""
    coord = _orphan_statistics_coordinator()
    coord.hass.config.components = {"recorder"}
    coord.hass.config_entries.async_get_entry.return_value = None
    with (
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        coord._update_statistics_issue()
    coord.hass.config_entries.async_get_entry.assert_called_once_with("entry1")
    create_mock.assert_not_called()
    delete_mock.assert_called_once_with(
        coord.hass, DOMAIN, coord._statistics_issue_id()
    )


def _stub_with_config_entry_id(
    hass: object, domain: str, issue_id: str, *, config_entry_id: str | None = None
) -> None:
    """Stand-in for an HA release that accepts config_entry_id."""


def _stub_without_config_entry_id(
    hass: object, domain: str, issue_id: str, *, is_fixable: bool
) -> None:
    """Stand-in for an HA release that does not accept config_entry_id."""


def test_supports_config_entry_id_detects_keyword() -> None:
    assert coordinator_module._supports_config_entry_id(_stub_with_config_entry_id)
    assert not coordinator_module._supports_config_entry_id(
        _stub_without_config_entry_id
    )


def test_statistics_issue_ties_config_entry_id_on_supported_ha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coordinator_module, "_ISSUE_SUPPORTS_CONFIG_ENTRY_ID", True)
    coord = _orphan_statistics_coordinator()
    with patch.object(coordinator_module.ir, "async_create_issue") as create_mock:
        coord._update_statistics_issue()
    create_mock.assert_called_once()
    assert create_mock.call_args.kwargs["config_entry_id"] == "entry1"
    assert create_mock.call_args.args[2] == coord._statistics_issue_id()


def test_statistics_issue_omits_config_entry_id_on_older_ha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coordinator_module, "_ISSUE_SUPPORTS_CONFIG_ENTRY_ID", False)
    coord = _orphan_statistics_coordinator()
    # autospec: a leaked config_entry_id would raise TypeError on HA 2026.10.4.
    with patch.object(
        coordinator_module.ir, "async_create_issue", autospec=True
    ) as create_mock:
        coord._update_statistics_issue()
    create_mock.assert_called_once()
    assert "config_entry_id" not in create_mock.call_args.kwargs


async def test_legacy_entry_issue_never_tied_to_config_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coordinator_module, "_ISSUE_SUPPORTS_CONFIG_ENTRY_ID", True)
    coord = _legacy_issue_coordinator(_OLD_NAS)
    with (
        patch.object(
            coordinator_module,
            "async_legacy_code_installed",
            AsyncMock(return_value=False),
        ),
        patch.object(
            coordinator_module,
            "async_legacy_integration_resolvable",
            AsyncMock(return_value=False),
        ),
        patch.object(coordinator_module.ir, "async_create_issue") as create_mock,
    ):
        await coord._async_update_legacy_entry_issue()
    create_mock.assert_called_once()
    assert "config_entry_id" not in create_mock.call_args.kwargs


def test_raise_migration_rollback_issue_noop_when_not_possible() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.data = {}
    coord.hass = MagicMock()
    with patch.object(coordinator_module.ir, "async_create_issue") as create_mock:
        coord.raise_migration_rollback_issue()
    create_mock.assert_not_called()


def test_raise_migration_rollback_issue_creates_when_possible() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.data = {
        MIGRATION_LEGACY_ENTRY_ID: "legacy-1",
        MIGRATION_RECORDS: [1, 2],
    }
    coord.hass = MagicMock()
    coord.hass.config_entries.async_get_entry.return_value = MagicMock()
    with patch.object(coordinator_module.ir, "async_create_issue") as create_mock:
        coord.raise_migration_rollback_issue()
    create_mock.assert_called_once()


def test_raise_migration_rollback_issue_never_tied_to_config_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coordinator_module, "_ISSUE_SUPPORTS_CONFIG_ENTRY_ID", True)
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.data = {
        MIGRATION_LEGACY_ENTRY_ID: "legacy-1",
        MIGRATION_RECORDS: [1, 2],
    }
    coord.hass = MagicMock()
    coord.hass.config_entries.async_get_entry.return_value = MagicMock()
    with patch.object(coordinator_module.ir, "async_create_issue") as create_mock:
        coord.raise_migration_rollback_issue()
    create_mock.assert_called_once()
    assert "config_entry_id" not in create_mock.call_args.kwargs


def test_clear_stale_migration_rollback_issue_inert_for_legacy_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coordinator_module, "DOMAIN", LEGACY_DOMAIN)
    coord = _bare_coordinator()
    with patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock:
        coord._clear_stale_migration_rollback_issue()
    delete_mock.assert_not_called()


def test_clear_stale_migration_rollback_issue_deletes_when_rollback_impossible() -> (
    None
):
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.config_entry.data = {}
    coord.hass = MagicMock()
    with patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock:
        coord._clear_stale_migration_rollback_issue()
    delete_mock.assert_called_once()


async def test_async_clear_orphaned_statistics_noop_when_empty() -> None:
    coord = _bare_coordinator()
    coord.orphaned_statistics = []
    coord.hass = MagicMock()
    await coord.async_clear_orphaned_statistics()
    coord.hass.assert_not_called() if callable(coord.hass) else None


async def test_async_clear_orphaned_statistics_clears_and_refreshes() -> None:
    coord = _bare_coordinator()
    coord.orphaned_statistics = ["sensor.truenas_x"]
    coord.hass = MagicMock()
    coord.config_entry = MagicMock()
    coord.config_entry.entry_id = "entry1"
    coord.ds = {"foo": "bar"}
    coord.async_set_updated_data = MagicMock()
    instance_mock = MagicMock()
    instance_mock.async_clear_statistics = MagicMock()
    with (
        patch.object(coordinator_module, "get_instance", return_value=instance_mock),
        patch.object(coordinator_module.ir, "async_delete_issue") as delete_mock,
    ):
        await coord.async_clear_orphaned_statistics()

    instance_mock.async_clear_statistics.assert_called_once_with(["sensor.truenas_x"])
    assert coord.orphaned_statistics == []
    delete_mock.assert_called_once()
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


# ---------------------------
#   get_systeminfo / _handle_update_job
# ---------------------------
# get_systeminfo maps aiotruenas TrueNASSystem's SystemInfo onto the
# ds["system_info"] keys the former TrueNASState endpoint produced (parsing
# itself is tested in aiotruenas), carries the update-job fields and drives
# the update-job/version-parsing pipeline.
def _system_info(**overrides: object) -> SystemInfo:
    values: dict[str, object] = {
        "hostname": "nas1",
        "version": "TrueNAS-SCALE-25.04.1",
        "manufacturer": "Supermicro",
        "product": "X11",
        "serial": "S123",
        "physical_memory": 34359738368,
        "boot_time": None,
        "uptime_seconds": 100.0,
        "load_1m": 0.123,
        "load_5m": 0.456,
        "load_15m": 0.789,
        "is_virtual": False,
    } | overrides
    return SystemInfo(**values)  # type: ignore[arg-type]


def _systeminfo_coordinator(
    system_info: SystemInfo | BaseException, *, connected: bool = True
) -> TrueNASCoordinator:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {}, "interface": {}}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=connected)
    coord.state = MagicMock()
    coord.system = MagicMock()
    if isinstance(system_info, BaseException):
        coord.system.get_system_info = AsyncMock(side_effect=system_info)
    else:
        coord.system.get_system_info = AsyncMock(return_value=system_info)
    coord._handle_update_job = AsyncMock()
    return coord


async def test_get_systeminfo_delegates_and_runs_pipeline() -> None:
    coord = _systeminfo_coordinator(_system_info())

    await coord.get_systeminfo()

    assert coord.ds["system_info"]["hostname"] == "nas1"
    assert coord.ds["system_info"]["update_version"] == "TrueNAS-SCALE-25.04.1"
    assert coord._version == (25, 4)
    assert coord._system_info == _system_info()
    coord._handle_update_job.assert_awaited_once()


async def test_get_systeminfo_writes_only_device_info_onto_ds() -> None:
    """Same keys and values as TrueNASState's endpoint for the device info;
    the system sensors' readings stay out of ds (they read system_data)."""
    coord = _systeminfo_coordinator(_system_info())

    await coord.get_systeminfo()

    assert coord.ds["system_info"] == {
        "version": "TrueNAS-SCALE-25.04.1",
        "hostname": "nas1",
        "system_serial": "S123",
        "system_product": "X11",
        "system_manufacturer": "Supermicro",
        "update_available": False,
        "update_progress": 0,
        "update_jobid": 0,
        "update_state": "unknown",
        "update_version": "TrueNAS-SCALE-25.04.1",
    }


async def test_get_systeminfo_maps_missing_fields_to_resting_values() -> None:
    coord = _systeminfo_coordinator(
        _system_info(
            hostname=None,
            version=None,
            manufacturer=None,
            product=None,
            serial=None,
        )
    )

    await coord.get_systeminfo()

    info = coord.ds["system_info"]
    assert info["hostname"] == "unknown"
    assert info["version"] == "unknown"
    assert info["system_serial"] == "unknown"
    assert info["system_product"] == "unknown"
    assert info["system_manufacturer"] == "unknown"


async def test_get_systeminfo_retains_known_stats_inputs() -> None:
    """A later system.info without hardware/memory data keeps the snapshot's
    is_virtual and physical_memory, so get_systemstats does not start asking
    a VM for cputemp or lose the memory usage percent."""
    coord = _systeminfo_coordinator(
        _system_info(is_virtual=None, physical_memory=None, hostname="nas2")
    )
    coord._system_info = _system_info(is_virtual=True)

    await coord.get_systeminfo()

    assert coord._system_info is not None
    assert coord._system_info.hostname == "nas2"
    assert coord._system_info.is_virtual is True
    assert coord._system_info.physical_memory == 34359738368


async def test_get_systeminfo_adopts_reported_stats_inputs() -> None:
    coord = _systeminfo_coordinator(
        _system_info(is_virtual=False, physical_memory=1024)
    )
    coord._system_info = _system_info(is_virtual=True)

    await coord.get_systeminfo()

    assert coord._system_info == _system_info(is_virtual=False, physical_memory=1024)


def test_truenas_state_still_caches_version_in_private_attribute() -> None:
    """_sync_state_version() writes TrueNASState._version; pin that the
    installed aiotruenas still has it, so a rename cannot silently create a
    new attribute and leave get_container() on a stale version."""
    assert hasattr(TrueNASState(MagicMock()), "_version")


async def test_get_systeminfo_keeps_values_and_marks_stale_on_malformed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A malformed system.info keeps the previous snapshot (warning once) and
    marks system_info stale until a valid response recovers it, as the former
    TrueNASState endpoint did."""
    coord = _systeminfo_coordinator(TrueNASMalformedResponseError("bad"))
    coord._system_info = _system_info()
    coord.ds["system_info"] = {"hostname": "nas1", "version": "25.04.1"}

    with caplog.at_level(logging.INFO, logger=coordinator_module.__name__):
        await coord.get_systeminfo()
        assert "Malformed 'system.info' response" in caplog.text
        assert coord.ds["system_info"]["hostname"] == "nas1"
        assert coord._system_info == _system_info()
        assert coord.is_data_path_failing("system_info") is True

        caplog.clear()
        await coord.get_systeminfo()
        assert "Malformed" not in caplog.text

        coord.system.get_system_info = AsyncMock(
            return_value=_system_info(hostname="nas2")
        )
        await coord.get_systeminfo()

    assert "'system.info' response recovered" in caplog.text
    assert coord.ds["system_info"]["hostname"] == "nas2"
    assert coord.is_data_path_failing("system_info") is False


async def test_get_systeminfo_propagates_call_errors() -> None:
    """Only a malformed response is kept; any other error reaches _run_job
    (permission-denied tracking, job-failing unavailability)."""
    coord = _systeminfo_coordinator(TrueNASCallError("denied", errname="EACCES"))

    with pytest.raises(TrueNASCallError):
        await coord.get_systeminfo()

    assert coord._system_info_stale is False


async def test_get_systeminfo_hands_parsed_version_to_state() -> None:
    """TrueNASState.get_container() picks its API by the cached version;
    get_systeminfo keeps that cache current (e.g. after an upgrade to 26)."""
    coord = _systeminfo_coordinator(_system_info(version="TrueNAS-26.04.0"))
    coord.state._version = (25, 10)

    await coord.get_systeminfo()

    assert coord.state._version == (26, 4)


async def test_get_systeminfo_keeps_state_version_while_version_unknown() -> None:
    coord = _systeminfo_coordinator(_system_info(version=None))
    coord.state._version = (25, 10)

    await coord.get_systeminfo()

    assert coord.state._version == (25, 10)


async def test_get_systeminfo_keeps_last_known_version_on_missing_version(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _systeminfo_coordinator(_system_info(version=None))
    coord._version = (25, 10)

    with caplog.at_level(logging.WARNING):
        await coord.get_systeminfo()

    assert coord._version == (25, 10)
    assert coord.supports_container_api() is False
    assert "keeping the last known version 25.10" in caplog.text


async def test_get_systeminfo_carries_forward_update_fields() -> None:
    """An in-progress system-update job's tracking state must survive across
    a poll: get_systeminfo updates ds["system_info"] in place and never
    touches these HA-specific fields."""
    coord = _systeminfo_coordinator(_system_info())
    coord.ds["system_info"] = {
        "update_available": True,
        "update_progress": 42,
        "update_jobid": 5,
        "update_state": "RUNNING",
        "update_version": "25.04.2",
    }

    await coord.get_systeminfo()

    assert coord.ds["system_info"]["update_available"] is True
    assert coord.ds["system_info"]["update_progress"] == 42
    assert coord.ds["system_info"]["update_jobid"] == 5
    assert coord.ds["system_info"]["update_state"] == "RUNNING"
    assert coord.ds["system_info"]["update_version"] == "25.04.2"


async def test_get_systeminfo_defaults_carried_fields_on_first_run() -> None:
    coord = _systeminfo_coordinator(_system_info(version="25.04.1"))

    await coord.get_systeminfo()

    assert coord.ds["system_info"]["update_available"] is False
    assert coord.ds["system_info"]["update_jobid"] == 0


async def test_get_systeminfo_returns_early_when_disconnected_after_parse() -> None:
    coord = _systeminfo_coordinator(_system_info(version="25.04.1"), connected=False)

    await coord.get_systeminfo()

    coord._handle_update_job.assert_not_awaited()


async def test_get_systeminfo_returns_early_disconnected_after_update_job() -> None:
    coord = _systeminfo_coordinator(_system_info(version="25.04.1"))
    # Connected for the pre-update-job check, disconnected right after.
    coord.api.connected = MagicMock(side_effect=[True, False])
    coord._parse_version = MagicMock()

    await coord.get_systeminfo()

    coord._handle_update_job.assert_awaited_once()
    coord._parse_version.assert_not_called()


async def test_handle_update_job_noop_without_jobid() -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"update_jobid": 0}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock()
    await coord._handle_update_job()
    coord.api.query.assert_not_awaited()


async def test_handle_update_job_keeps_progress_while_running() -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"update_jobid": 5, "update_available": True}}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.query = AsyncMock(
        return_value={"progress": {"percent": 42}, "state": "RUNNING"}
    )
    await coord._handle_update_job()
    assert coord.ds["system_info"]["update_progress"] == 42
    assert coord.ds["system_info"]["update_state"] == "RUNNING"


async def test_handle_update_job_resets_when_finished() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "system_info": {
            "update_jobid": 5,
            "update_available": False,
            "version": "25.04.1",
        }
    }
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.query = AsyncMock(
        return_value={"progress": {"percent": 100}, "state": "SUCCESS"}
    )
    await coord._handle_update_job()
    assert coord.ds["system_info"]["update_progress"] == 0
    assert coord.ds["system_info"]["update_jobid"] == 0
    assert coord.ds["system_info"]["update_state"] == "unknown"


async def test_handle_update_job_returns_early_when_disconnected() -> None:
    coord = _bare_coordinator()
    coord.ds = {"system_info": {"update_jobid": 5}}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.query = AsyncMock(return_value=None)
    await coord._handle_update_job()
    assert coord.ds["system_info"]["update_jobid"] == 5


# ---------------------------
#   get_interface
# ---------------------------
# get_interface maps aiotruenas TrueNASSystem's NetworkInterface records
# onto the ds["interface"] keys and resting values the former TrueNASState
# endpoint produced; interface.query parsing itself is tested in aiotruenas.
def _interface(**overrides: object) -> NetworkInterface:
    values: dict[str, object] = {
        "id": "eth0",
        "name": "eth0",
        "description": "uplink",
        "mtu": 1500,
        "link_state": "LINK_STATE_UP",
        "link_up": True,
        "active_media_type": "Ethernet",
        "active_media_subtype": "10000Mb/s Other",
        "link_address": "aa:bb:cc:dd:ee:ff",
    } | overrides
    return NetworkInterface(**values)  # type: ignore[arg-type]


def _interface_coordinator(
    result: dict[str, NetworkInterface] | BaseException,
) -> TrueNASCoordinator:
    coord = _bare_coordinator()
    coord.ds = {"interface": {}}
    coord.system = MagicMock()
    if isinstance(result, BaseException):
        coord.system.get_network_interfaces = AsyncMock(side_effect=result)
    else:
        coord.system.get_network_interfaces = AsyncMock(return_value=result)
    return coord


async def test_get_interface_maps_interfaces_onto_legacy_keys() -> None:
    coord = _interface_coordinator({"eth0": _interface()})

    await coord.get_interface()

    assert coord.ds["interface"] == {
        "eth0": {
            "id": "eth0",
            "name": "eth0",
            "description": "uplink",
            "mtu": 1500,
            "link_state": "LINK_STATE_UP",
            "active_media_type": "Ethernet",
            "active_media_subtype": "10000Mb/s Other",
            "link_address": "aa:bb:cc:dd:ee:ff",
            "link_up": True,
        }
    }


async def test_get_interface_maps_blank_fields_to_former_values() -> None:
    """TrueNAS sends the text keys blank when unset (aiotruenas: None); the
    former TrueNASState endpoint passed them through as "" and an unknown
    MTU as None."""
    coord = _interface_coordinator(
        {
            "eth0": _interface(),
            "eth1": _interface(
                id="eth1",
                name=None,
                description=None,
                mtu=None,
                link_state=None,
                link_up=None,
                active_media_type=None,
                active_media_subtype=None,
                link_address=None,
            ),
        }
    )

    await coord.get_interface()

    assert coord.ds["interface"]["eth0"]["description"] == "uplink"
    assert coord.ds["interface"]["eth1"] == {
        "id": "eth1",
        "name": "",
        "description": "",
        "mtu": None,
        "link_state": "",
        "active_media_type": "",
        "active_media_subtype": "",
        "link_address": "",
        "link_up": False,
    }


async def test_get_interface_keeps_traffic_and_drops_removed_interfaces() -> None:
    """An interface still reported keeps its entry dict; one TrueNAS no
    longer reports is dropped."""
    coord = _interface_coordinator(
        {"eth0": _interface(link_state="LINK_STATE_DOWN", link_up=False)}
    )
    eth0 = {"id": "eth0", "link_up": True}
    coord.ds["interface"] = {"eth0": eth0, "eth9": {"id": "eth9"}}

    await coord.get_interface()

    assert set(coord.ds["interface"]) == {"eth0"}
    assert coord.ds["interface"]["eth0"] is eth0
    assert eth0["link_up"] is False
    assert eth0["link_state"] == "LINK_STATE_DOWN"


async def test_get_interface_and_systemstats_keep_traffic_out_of_ds() -> None:
    """Throughput lives in system_data only; the ds["interface"] entries
    get_interface builds carry no rx/tx across polls."""
    coord = _interface_coordinator({"eth0": _interface()})
    coord.ds["system_info"] = {}
    coord._system_info = _system_info()
    coord.system.get_system_stats = AsyncMock(return_value=_stats())

    await coord.get_interface()
    await coord.get_systemstats()
    await coord.get_interface()

    assert "rx" not in coord.ds["interface"]["eth0"]
    assert "tx" not in coord.ds["interface"]["eth0"]
    assert coord.system_data.stats is not None
    assert coord.system_data.stats.interfaces == {
        "eth0": InterfaceTraffic(rx_kbps=8192.0, tx_kbps=81.92)
    }


async def test_get_interface_empty_result_on_first_poll() -> None:
    """Without earlier interfaces an empty result simply stays empty."""
    coord = _interface_coordinator({})

    await coord.get_interface()

    assert coord.ds["interface"] == {}
    assert coord.is_data_path_failing("interface") is False


def _integration_records(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.truenas_ce")
    ]


async def test_get_interface_empty_result_keeps_previous_and_marks_stale(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After earlier interfaces, an empty result means its entries were
    unusable: the previous entries are kept and marked stale (warning once),
    as TrueNASState did for a list without usable entries, until a usable
    result recovers them."""
    coord = _interface_coordinator({})
    eth0 = {"id": "eth0", "rx": 1, "tx": 1}
    previous = {"eth0": eth0}
    coord.ds["interface"] = previous

    with caplog.at_level(logging.INFO, logger=coordinator_module.__name__):
        await coord.get_interface()
        assert coord.ds["interface"] is previous
        assert coord.is_data_path_failing("interface") is True
        records = _integration_records(caplog)
        assert [(r.levelno, r.getMessage()) for r in records] == [
            (logging.WARNING, coordinator_module._INTERFACE_QUERY_NO_USABLE_ENTRY)
        ]
        assert not any(r.exc_info for r in records)

        caplog.clear()
        await coord.get_interface()
        assert _integration_records(caplog) == []

        coord.system.get_network_interfaces = AsyncMock(
            return_value={"eth0": _interface()}
        )
        await coord.get_interface()

    assert [(r.levelno, r.getMessage()) for r in _integration_records(caplog)] == [
        (logging.INFO, coordinator_module._INTERFACE_QUERY_RECOVERED)
    ]
    assert coord.ds["interface"]["eth0"] is eth0
    assert eth0["rx"] == 1
    assert eth0["description"] == "uplink"
    assert coord.is_data_path_failing("interface") is False


async def test_get_interface_malformed_keeps_previous_and_marks_stale(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A malformed interface.query keeps the previous entries (warning once)
    and marks interface stale until a valid response recovers it, then warns
    again on the next malformed response, as the former TrueNASState endpoint
    did."""
    coord = _interface_coordinator(TrueNASMalformedResponseError("bad"))
    previous = {"eth0": {"id": "eth0", "name": "eth0", "rx": 1.0, "tx": 2.0}}
    coord.ds["interface"] = previous
    malformed = (
        logging.WARNING,
        coordinator_module._INTERFACE_QUERY_MALFORMED % "bad",
    )

    with caplog.at_level(logging.INFO, logger=coordinator_module.__name__):
        await coord.get_interface()
        assert coord.ds["interface"] is previous
        assert coord.is_data_path_failing("interface") is True
        assert coord.is_data_path_failing("system_info") is False
        assert [(r.levelno, r.getMessage()) for r in _integration_records(caplog)] == [
            malformed
        ]

        caplog.clear()
        await coord.get_interface()
        assert _integration_records(caplog) == []

        coord.system.get_network_interfaces = AsyncMock(
            return_value={"eth0": _interface()}
        )
        await coord.get_interface()
        assert [(r.levelno, r.getMessage()) for r in _integration_records(caplog)] == [
            (logging.INFO, coordinator_module._INTERFACE_QUERY_RECOVERED)
        ]
        assert coord.ds["interface"]["eth0"]["rx"] == 1.0
        assert coord.ds["interface"]["eth0"]["description"] == "uplink"
        assert coord.is_data_path_failing("interface") is False

        caplog.clear()
        coord.system.get_network_interfaces = AsyncMock(
            side_effect=TrueNASMalformedResponseError("bad")
        )
        await coord.get_interface()
        records = _integration_records(caplog)
        assert [(r.levelno, r.getMessage()) for r in records] == [malformed]
        assert not any(r.exc_info for r in records)


async def test_get_interface_malformed_on_first_poll() -> None:
    coord = _interface_coordinator(TrueNASMalformedResponseError("bad"))

    await coord.get_interface()

    assert coord.ds["interface"] == {}
    assert coord.is_data_path_failing("interface") is True


async def test_get_interface_call_errors_fail_the_job() -> None:
    """Only a malformed response is kept by get_interface itself; any other
    error reaches _run_job, which marks interface failing."""
    coord = _interface_coordinator(TrueNASCallError("denied", errname="EACCES"))
    previous = {"eth0": {"id": "eth0"}}
    coord.ds["interface"] = previous

    with pytest.raises(TrueNASCallError):
        await coord.get_interface()
    assert coord._interface_stale is False

    assert await coord._run_job(coord.get_interface) is False
    assert coord.ds["interface"] is previous
    assert coord.is_data_path_failing("interface") is True


def test_is_data_path_failing_ignores_stale_interface_from_state() -> None:
    """interface comes from TrueNASSystem now: TrueNASState's stale_endpoints
    no longer covers it, only get_interface()'s own _interface_stale does."""
    coord = _bare_coordinator()
    coord.state = MagicMock(stale_endpoints=frozenset({"interface"}))
    assert coord.is_data_path_failing("interface") is False


# ---------------------------
#   get_systemstats
# ---------------------------
# get_systemstats stores aiotruenas TrueNASSystem's partial-mode SystemStats
# in system_data (see the system_data tests below) and reports stale graphs;
# graph fetching/parsing itself is tested in aiotruenas.
def _stats(**overrides: object) -> SystemStats:
    values: dict[str, object] = {
        "cpu_usage_percent": 12.3456,
        "cpu_temperature": 47.25,
        "memory_available": 8589934592,
        "memory_usage_percent": 74.6,
        "arc_size": 4294967296,
        "interfaces": {"eth0": InterfaceTraffic(rx_kbps=8192.0, tx_kbps=81.92)},
    } | overrides
    return SystemStats(**values)  # type: ignore[arg-type]


def _systemstats_coordinator(
    stats: SystemStats | BaseException,
) -> TrueNASCoordinator:
    coord = _bare_coordinator()
    coord.ds = {
        "system_info": {"hostname": "nas1"},
        "interface": {"eth0": {"id": "eth0"}},
    }
    coord._system_info = _system_info()
    coord.system = MagicMock()
    if isinstance(stats, BaseException):
        coord.system.get_system_stats = AsyncMock(side_effect=stats)
    else:
        coord.system.get_system_stats = AsyncMock(return_value=stats)
    return coord


async def test_get_systemstats_stores_readings_in_system_data_only() -> None:
    coord = _systemstats_coordinator(_stats())
    before = copy.deepcopy(coord.ds)

    await coord.get_systemstats()

    coord.system.get_system_stats.assert_awaited_once_with(
        coord._system_info, partial=True
    )
    assert coord.system_data.stats == _stats()
    assert coord.ds == before
    assert coord._systemstats_stale_graphs_logged == frozenset()


async def test_get_systemstats_keeps_values_of_a_failed_graph(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A graph reported in failed_graphs is logged with its error."""
    coord = _systemstats_coordinator(
        _stats(
            cpu_usage_percent=None,
            interfaces={},
            failed_graphs={
                "cpu": TrueNASCallError("no", errname="EFAULT"),
                "interface": TrueNASMalformedResponseError("bad"),
            },
        )
    )

    with caplog.at_level(logging.WARNING, logger=coordinator_module.__name__):
        await coord.get_systemstats()

    assert coord._systemstats_stale_graphs_logged == {"cpu", "interface"}
    assert "cpu (" in caplog.text
    assert "interface (" in caplog.text
    assert "no usable reading" not in caplog.text


async def test_get_systemstats_reports_a_graph_without_reading(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A graph that answered without a reading counts as stale, as with
    TrueNASState; memory_usage_percent alone does not make memory stale."""
    coord = _systemstats_coordinator(
        _stats(arc_size=None, cpu_temperature=None, memory_usage_percent=None)
    )

    with caplog.at_level(logging.WARNING, logger=coordinator_module.__name__):
        await coord.get_systemstats()

    assert coord._systemstats_stale_graphs_logged == {"arcsize", "cputemp"}
    assert "arcsize (no usable reading)" in caplog.text


@pytest.mark.parametrize(
    ("overrides", "stale"),
    [
        ({"cpu_usage_percent": None}, {"cpu"}),
        ({"memory_available": None}, {"memory"}),
        (
            {"interfaces": {"eth0": InterfaceTraffic(rx_kbps=None, tx_kbps=None)}},
            {"interface"},
        ),
    ],
)
async def test_get_systemstats_reports_each_graph_without_reading(
    overrides: dict[str, object], stale: set[str]
) -> None:
    """A known interface reported without rx and tx has no reading either."""
    coord = _systemstats_coordinator(_stats(**overrides))

    await coord.get_systemstats()

    assert coord._systemstats_stale_graphs_logged == stale


async def test_get_systemstats_does_not_expect_cputemp_on_a_vm() -> None:
    coord = _systemstats_coordinator(_stats(cpu_temperature=None))
    coord._system_info = _system_info(is_virtual=True)

    await coord.get_systemstats()

    assert coord._systemstats_stale_graphs_logged == frozenset()


async def test_get_systemstats_reports_interface_without_matching_reading() -> None:
    coord = _systemstats_coordinator(
        _stats(interfaces={"eth9": InterfaceTraffic(rx_kbps=1.0, tx_kbps=1.0)})
    )

    await coord.get_systemstats()

    assert "eth9" not in coord.ds["interface"]
    assert coord._systemstats_stale_graphs_logged == {"interface"}


async def test_get_systemstats_partial_interface_match_is_not_stale() -> None:
    """One direction of one reported interface with a reading is enough for
    the interface graph not to be stale."""
    coord = _systemstats_coordinator(
        _stats(
            interfaces={
                "eth0": InterfaceTraffic(rx_kbps=8192.0, tx_kbps=None),
                "eth9": InterfaceTraffic(rx_kbps=1.0, tx_kbps=1.0),
            }
        )
    )
    coord.ds["interface"]["eth1"] = {"id": "eth1"}

    await coord.get_systemstats()

    assert coord._systemstats_stale_graphs_logged == frozenset()


@pytest.mark.parametrize(
    "stats",
    [
        _stats(interfaces={}),
        _stats(
            interfaces={},
            failed_graphs={"interface": TrueNASMalformedResponseError("bad")},
        ),
        TrueNASConnectionError("gone"),
    ],
)
async def test_get_systemstats_skips_interface_without_known_interfaces(
    stats: SystemStats | BaseException, caplog: pytest.LogCaptureFixture
) -> None:
    """Without ds["interface"] entries there is nothing to attribute
    throughput to: the interface graph is neither stale nor recovered."""
    coord = _systemstats_coordinator(stats)
    coord.ds["interface"] = {}
    coord._systemstats_stale_graphs_logged = frozenset({"interface"})

    with caplog.at_level(logging.INFO, logger=coordinator_module.__name__):
        await coord.get_systemstats()

    assert "interface" not in coord._systemstats_stale_graphs_logged
    assert "interface" not in caplog.text


async def test_get_systemstats_without_system_info_queries_cputemp() -> None:
    """Before the first valid system.info there is no snapshot: aiotruenas
    then queries cputemp too, so a missing reading counts as stale."""
    coord = _systemstats_coordinator(_stats(cpu_temperature=None))
    coord._system_info = None

    await coord.get_systemstats()

    coord.system.get_system_stats.assert_awaited_once_with(None, partial=True)
    assert coord._systemstats_stale_graphs_logged == {"cputemp"}


@pytest.mark.parametrize(
    ("is_virtual", "expected"),
    [(True, False), (False, True), (None, True)],
)
def test_systemstats_graphs_skips_cputemp_only_on_a_vm(
    is_virtual: bool | None, expected: bool
) -> None:
    graphs = coordinator_module._systemstats_graphs(_system_info(is_virtual=is_virtual))
    assert ("cputemp" in graphs) is expected
    assert "cputemp" in coordinator_module._systemstats_graphs(None)


async def test_get_systemstats_keeps_everything_when_the_call_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A connection-wide error fails the whole stats call: every queried
    graph keeps its values and is reported, like the per-graph handling of
    the former TrueNASState endpoint -- the poll's other jobs still run."""
    coord = _systemstats_coordinator(TrueNASConnectionError("gone"))
    before = copy.deepcopy(coord.ds)

    with caplog.at_level(logging.WARNING, logger=coordinator_module.__name__):
        await coord.get_systemstats()

    assert coord.ds == before
    assert coord._systemstats_stale_graphs_logged == {
        "cpu",
        "cputemp",
        "memory",
        "arcsize",
        "interface",
    }
    assert "gone" in caplog.text


async def test_get_systemstats_propagates_cancellation() -> None:
    coord = _systemstats_coordinator(asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await coord.get_systemstats()


# ---------------------------
#   system_data (typed snapshot read by the sensors' value_fn)
# ---------------------------
def test_system_data_is_empty_before_the_first_poll() -> None:
    assert _bare_coordinator().system_data == TrueNASData()


async def test_system_data_holds_the_polled_snapshots() -> None:
    coord = _interface_coordinator({"eth0": _interface()})
    coord.ds["system_info"] = {}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.system.get_system_info = AsyncMock(return_value=_system_info())
    coord.system.get_system_stats = AsyncMock(return_value=_stats())

    await coord.get_systeminfo()
    await coord.get_interface()
    await coord.get_systemstats()

    assert coord.system_data == TrueNASData(
        info=_system_info(),
        interfaces={"eth0": _interface()},
        stats=_stats(),
    )


async def test_system_data_keeps_readings_of_a_failed_graph() -> None:
    """A failed graph leaves its fields None; system_data keeps the previous
    reading for them, as ds does, and takes every other new reading."""
    coord = _systemstats_coordinator(
        _stats(
            cpu_usage_percent=None,
            arc_size=1,
            interfaces={},
            failed_graphs={"cpu": TrueNASCallError("no", errname="EFAULT")},
        )
    )
    coord._system_stats = _stats()

    await coord.get_systemstats()

    stats = coord.system_data.stats
    assert stats is not None
    assert stats.cpu_usage_percent == 12.3456
    assert stats.arc_size == 1
    assert stats.interfaces == _stats().interfaces
    assert stats.failed_graphs.keys() == {"cpu"}


async def test_system_data_keeps_the_stats_when_the_call_fails() -> None:
    coord = _systemstats_coordinator(TrueNASConnectionError("gone"))
    coord._system_stats = _stats()

    await coord.get_systemstats()

    assert coord.system_data.stats == _stats()


async def test_system_data_merges_interface_traffic_per_interface() -> None:
    """A missing rx or tx reading keeps the previous one; an interface
    without any reading this poll keeps its previous traffic; a new one
    takes its first reading."""
    coord = _systemstats_coordinator(
        _stats(
            interfaces={
                "eth0": InterfaceTraffic(rx_kbps=None, tx_kbps=5.0),
                "eth2": InterfaceTraffic(rx_kbps=7.0, tx_kbps=None),
            }
        )
    )
    coord.ds["interface"]["eth1"] = {"rx": 0, "tx": 0}
    coord.ds["interface"]["eth2"] = {"rx": 0, "tx": 0}
    coord._system_stats = _stats(
        interfaces={
            "eth0": InterfaceTraffic(rx_kbps=1.0, tx_kbps=2.0),
            "eth1": InterfaceTraffic(rx_kbps=3.0, tx_kbps=4.0),
        }
    )

    await coord.get_systemstats()

    stats = coord.system_data.stats
    assert stats is not None
    assert stats.interfaces == {
        "eth0": InterfaceTraffic(rx_kbps=1.0, tx_kbps=5.0),
        "eth1": InterfaceTraffic(rx_kbps=3.0, tx_kbps=4.0),
        "eth2": InterfaceTraffic(rx_kbps=7.0, tx_kbps=None),
    }


async def test_system_data_drops_traffic_of_interfaces_truenas_dropped() -> None:
    """Like ds["interface"], the snapshot keeps no throughput for an
    interface interface.query no longer reports."""
    coord = _systemstats_coordinator(_stats(interfaces={}))
    coord._system_stats = _stats(
        interfaces={
            "eth0": InterfaceTraffic(rx_kbps=1.0, tx_kbps=2.0),
            "eth1": InterfaceTraffic(rx_kbps=3.0, tx_kbps=4.0),
        }
    )

    await coord.get_systemstats()

    stats = coord.system_data.stats
    assert stats is not None
    assert stats.interfaces == {"eth0": InterfaceTraffic(rx_kbps=1.0, tx_kbps=2.0)}


@pytest.mark.parametrize(
    "previous",
    [None, _stats(interfaces={"veth0": InterfaceTraffic(rx_kbps=9.0, tx_kbps=9.0)})],
    ids=["first_poll", "later_poll"],
)
async def test_system_data_ignores_traffic_of_interfaces_truenas_does_not_report(
    previous: SystemStats | None,
) -> None:
    """Like ds["interface"], the snapshot skips a netdata interface that
    interface.query does not report, so a later interface with that id does
    not start from its old reading."""
    coord = _systemstats_coordinator(
        _stats(
            interfaces={
                "eth0": InterfaceTraffic(rx_kbps=1.0, tx_kbps=2.0),
                "veth0": InterfaceTraffic(rx_kbps=None, tx_kbps=4.0),
            }
        )
    )
    coord._system_stats = previous

    await coord.get_systemstats()

    stats = coord.system_data.stats
    assert stats is not None
    assert stats.interfaces == {"eth0": InterfaceTraffic(rx_kbps=1.0, tx_kbps=2.0)}


async def test_system_data_treats_zero_physical_memory_as_missing() -> None:
    coord = _systeminfo_coordinator(_system_info(physical_memory=0), connected=False)
    coord._system_info = _system_info(physical_memory=1024)

    await coord.get_systeminfo()

    info = coord.system_data.info
    assert info is not None
    assert info.physical_memory == 1024


async def test_system_data_treats_zero_physical_memory_as_missing_on_first_poll() -> (
    None
):
    coord = _systeminfo_coordinator(_system_info(physical_memory=0), connected=False)

    await coord.get_systeminfo()

    info = coord.system_data.info
    assert info is not None
    assert info.physical_memory is None


async def test_system_data_keeps_system_info_values_not_reported() -> None:
    boot_time = datetime(2026, 11, 1, tzinfo=UTC)
    coord = _systeminfo_coordinator(
        _system_info(load_1m=None, load_5m=0.5, boot_time=None), connected=False
    )
    coord._system_info = _system_info(load_1m=0.1, boot_time=boot_time)

    await coord.get_systeminfo()

    info = coord.system_data.info
    assert info is not None
    assert info.load_1m == 0.1
    assert info.load_5m == 0.5
    assert info.boot_time == boot_time


async def test_system_data_keeps_interfaces_while_stale() -> None:
    coord = _interface_coordinator(TrueNASMalformedResponseError("bad"))
    coord._network_interfaces = {"eth0": _interface()}

    await coord.get_interface()

    assert coord.system_data.interfaces == {"eth0": _interface()}


async def test_log_systemstats_staleness_warns_once_then_silent_then_recovers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """New-stale graphs warn once, stay silent while still stale, then log an
    info once recovered -- and warn again if they go stale a second time."""
    coord = _bare_coordinator()

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        coord._log_systemstats_staleness({"cpu": None})
        assert "cpu (no usable reading)" in caplog.text
        assert "failed" in caplog.text

        caplog.clear()
        coord._log_systemstats_staleness({"cpu": None})
        assert caplog.text == ""

        caplog.clear()
        coord._log_systemstats_staleness({})
        assert "cpu" in caplog.text
        assert "recovered" in caplog.text

        caplog.clear()
        coord._log_systemstats_staleness({"cpu": TrueNASMalformedResponseError("x")})
        assert "cpu (x)" in caplog.text
        assert "failed" in caplog.text


# ---------------------------
#   get_service
# ---------------------------
# The running/display_name derivation these tests used to exercise directly
# now lives in and is tested by aiotruenas's own TrueNASState.get_service().
# _refresh_service just delegates and assigns the result, so this only needs
# to lock in that plumbing.
async def test_refresh_service_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {"service": {}}
    coord.state = MagicMock()
    coord.state.get_service = AsyncMock(
        return_value={1: {"running": True, "display_name": "SMB"}}
    )
    await coord._refresh_service()
    assert coord.ds["service"]["1"]["running"] is True
    assert coord.ds["service"]["1"]["display_name"] == "SMB"


# ---------------------------
#   generic push-subscription helpers (_ensure_push_subscription et al.)
# ---------------------------
async def test_ensure_push_subscription_noop_when_not_connected() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.api.subscribe_events = AsyncMock()
    state = _PushSourceState()

    await coord._ensure_push_subscription(state, "svc.query", AsyncMock(), label="svc")

    coord.api.subscribe_events.assert_not_awaited()
    assert state.sub_id is None


async def test_ensure_push_subscription_subscribes_once() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    state = _PushSourceState()

    await coord._ensure_push_subscription(state, "svc.query", AsyncMock(), label="svc")

    coord.api.subscribe_events.assert_awaited_once_with("svc.query")
    assert state.sub_id == "sub-1"
    assert state.consumer is not None
    await state.consumer.stop()


async def test_ensure_push_subscription_noop_when_already_active() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.is_subscribed = AsyncMock(return_value=True)
    coord.api.subscribe_events = AsyncMock()
    state = _PushSourceState()
    state.sub_id = "sub-existing"
    state.event = "svc.query"

    await coord._ensure_push_subscription(state, "svc.query", AsyncMock(), label="svc")

    coord.api.subscribe_events.assert_not_awaited()
    assert state.sub_id == "sub-existing"


async def test_ensure_push_subscription_resubscribes_when_stale() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.is_subscribed = AsyncMock(return_value=False)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", asyncio.Queue()))
    state = _PushSourceState()
    state.sub_id = "sub-stale"

    await coord._ensure_push_subscription(state, "svc.query", AsyncMock(), label="svc")

    coord.api.subscribe_events.assert_awaited_once_with("svc.query")
    assert state.sub_id == "sub-new"
    await state.consumer.stop()


async def test_ensure_push_subscription_resubscribes_when_topic_changes() -> None:
    """A source's event topic changing (e.g. mid-session API upgrade) must
    tear down the old subscription and establish a new one for the new
    topic, not silently keep listening on the old one (#101 review)."""
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.is_subscribed = AsyncMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-new", asyncio.Queue()))
    state = _PushSourceState()
    state.sub_id = "sub-old"
    state.event = "virt.instance.query"

    await coord._ensure_push_subscription(
        state, "container.query", AsyncMock(), label="container"
    )

    coord.api.subscribe_events.assert_awaited_once_with("container.query")
    assert state.sub_id == "sub-new"
    assert state.event == "container.query"
    await state.consumer.stop()


async def test_ensure_push_subscription_handles_subscribe_failure() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(side_effect=Exception("subscribe failed"))
    state = _PushSourceState()

    await coord._ensure_push_subscription(state, "svc.query", AsyncMock(), label="svc")

    assert state.sub_id is None
    assert state.consumer is None


async def test_ensure_push_subscription_handles_no_sub_id_returned() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=(None, None))
    state = _PushSourceState()

    await coord._ensure_push_subscription(state, "svc.query", AsyncMock(), label="svc")

    assert state.sub_id is None


async def test_ensure_push_subscription_respects_breaker_cooldown() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock()
    state = _PushSourceState()
    for _ in range(3):  # default config trips after 3 consecutive breaches
        state.breaker.record_batch(9999)

    await coord._ensure_push_subscription(state, "svc.query", AsyncMock(), label="svc")

    coord.api.subscribe_events.assert_not_awaited()
    assert state.sub_id is None


async def test_stop_push_subscription_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    state = _PushSourceState()
    await coord._ensure_push_subscription(state, "svc.query", AsyncMock(), label="svc")

    await coord._stop_push_subscription(state)

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert state.sub_id is None
    assert state.consumer is None


async def test_stop_push_subscription_noop_when_not_subscribed() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()
    state = _PushSourceState()

    await coord._stop_push_subscription(state)

    coord.api.unsubscribe_events.assert_not_awaited()
    assert state.sub_id is None


# ---------------------------
#   get_service push subscription wiring
# ---------------------------
async def test_get_service_ensures_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"service": {}}
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_service = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_service()

    coord.api.subscribe_events.assert_awaited_once_with("service.query")
    assert coord._service_push.sub_id == "sub-1"
    await coord._service_push.consumer.stop()


async def test_on_service_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"service": {}}
    coord.state = MagicMock()
    coord.state.get_service = AsyncMock(
        return_value={1: {"running": True, "display_name": "SSH"}}
    )
    coord.async_set_updated_data = MagicMock()

    await coord._on_service_push([{"msg": "changed"}])

    assert coord.ds["service"]["1"]["running"] is True
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


async def test_refresh_locked_serializes_concurrent_refreshes() -> None:
    """A slower poll refresh must not clobber a faster, later-started push
    refresh of the same source once it has already applied its result
    (#101 review: push vs. poll race on ``self.ds``)."""
    coord = _bare_coordinator()
    state = _PushSourceState()
    order: list[str] = []

    async def slow_refresh() -> None:
        order.append("slow-start")
        await asyncio.sleep(0.02)
        order.append("slow-end")

    async def fast_refresh() -> None:
        order.append("fast-start")
        order.append("fast-end")

    slow_task = asyncio.create_task(coord._refresh_locked(state, slow_refresh))
    await asyncio.sleep(0)  # let slow_refresh acquire the lock and start
    fast_task = asyncio.create_task(coord._refresh_locked(state, fast_refresh))

    await asyncio.gather(slow_task, fast_task)

    # fast_refresh must wait for slow_refresh to fully finish, not interleave.
    assert order == ["slow-start", "slow-end", "fast-start", "fast-end"]


async def test_stop_service_push_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_push_subscription(
        coord._service_push,
        coord._SERVICE_EVENT,
        coord._on_service_push,
        label="service",
    )

    await coord.stop_service_push()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._service_push.sub_id is None


# ---------------------------
#   get_cloudsync / get_replication / get_rsync push subscription wiring
# ---------------------------
async def test_get_cloudsync_ensures_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cloudsync": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_CLOUDSYNC]}
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_cloudsync = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_cloudsync()

    coord.api.subscribe_events.assert_awaited_once_with("cloudsync.query")
    assert coord._cloudsync_push.sub_id == "sub-1"
    await coord._cloudsync_push.consumer.stop()


async def test_on_cloudsync_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cloudsync": {}}
    coord.state = MagicMock()
    coord.state.get_cloudsync = AsyncMock(
        return_value={"cs1": {"id": "cs1", "description": "backup"}}
    )
    coord.async_set_updated_data = MagicMock()

    await coord._on_cloudsync_push([{"msg": "changed"}])

    assert "cs1" in coord.ds["cloudsync"]
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


async def test_stop_cloudsync_push_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_push_subscription(
        coord._cloudsync_push,
        coord._CLOUDSYNC_EVENT,
        coord._on_cloudsync_push,
        label="cloudsync",
    )

    await coord.stop_cloudsync_push()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._cloudsync_push.sub_id is None


async def test_get_replication_ensures_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"replication": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_REPLICATION]}
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_replication = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_replication()

    coord.api.subscribe_events.assert_awaited_once_with("replication.query")
    assert coord._replication_push.sub_id == "sub-1"
    await coord._replication_push.consumer.stop()


async def test_on_replication_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"replication": {}}
    coord.state = MagicMock()
    coord.state.get_replication = AsyncMock(
        return_value={1: {"id": 1, "name": "repl1", "state": "RUNNING"}}
    )
    coord.async_set_updated_data = MagicMock()

    await coord._on_replication_push([{"msg": "changed"}])

    assert coord.ds["replication"]["1"]["state"] == "RUNNING"
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


async def test_stop_replication_push_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_push_subscription(
        coord._replication_push,
        coord._REPLICATION_EVENT,
        coord._on_replication_push,
        label="replication",
    )

    await coord.stop_replication_push()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._replication_push.sub_id is None


async def test_get_rsync_ensures_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"rsynctask": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_RSYNC]}
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_rsync = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_rsync()

    coord.api.subscribe_events.assert_awaited_once_with("rsynctask.query")
    assert coord._rsync_push.sub_id == "sub-1"
    await coord._rsync_push.consumer.stop()


async def test_on_rsync_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"rsynctask": {}}
    coord.state = MagicMock()
    coord.state.get_rsync = AsyncMock(return_value={1: {"id": 1, "path": "/mnt/tank"}})
    coord.async_set_updated_data = MagicMock()

    await coord._on_rsync_push([{"msg": "changed"}])

    assert "1" in coord.ds["rsynctask"]
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


async def test_stop_rsync_push_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_push_subscription(
        coord._rsync_push,
        coord._RSYNC_EVENT,
        coord._on_rsync_push,
        label="rsync",
    )

    await coord.stop_rsync_push()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._rsync_push.sub_id is None


# ---------------------------
#   get_pool
# ---------------------------
# The pool capacity/mountpoint-matching/boot-pool-merge/topology-error-
# aggregation logic these tests used to exercise directly now lives in and is
# tested by aiotruenas's own TrueNASState.get_pool() (see
# tests/test_domain_state.py in that repo). _refresh_pool just delegates and
# assigns the result, so these tests only need to lock in that plumbing.
async def test_refresh_pool_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {"pool": {}}
    coord.state = MagicMock()
    coord.state.get_pool = AsyncMock(
        return_value={"g1": {"name": "tank", "available": 40, "total": 100}}
    )
    await coord._refresh_pool()
    assert coord.ds["pool"]["g1"]["available"] == 40
    assert coord.ds["pool"]["g1"]["total"] == 100


# ---------------------------
#   get_pool push subscription wiring
# ---------------------------
async def test_get_pool_ensures_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"pool": {}}
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_pool = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_pool()

    coord.api.subscribe_events.assert_awaited_once_with("pool.query")
    assert coord._pool_push.sub_id == "sub-1"
    await coord._pool_push.consumer.stop()


async def test_on_pool_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"pool": {}}
    coord.state = MagicMock()
    coord.state.get_pool = AsyncMock(
        return_value={"g1": {"name": "tank", "available": 40}}
    )
    coord.async_set_updated_data = MagicMock()

    await coord._on_pool_push([{"msg": "changed"}])

    assert coord.ds["pool"]["g1"]["available"] == 40
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


async def test_stop_pool_push_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_push_subscription(
        coord._pool_push,
        coord._POOL_EVENT,
        coord._on_pool_push,
        label="pool",
    )

    await coord.stop_pool_push()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._pool_push.sub_id is None


# ---------------------------
#   get_dataset
# ---------------------------
async def test_get_dataset_empty_when_group_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"dataset": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.state = MagicMock()
    coord.state.get_dataset = AsyncMock()
    await coord.get_dataset()
    assert coord.ds["dataset"] == {}
    coord.state.get_dataset.assert_not_awaited()


async def test_get_dataset_returns_empty_when_none_found() -> None:
    coord = _bare_coordinator()
    coord.ds = {"dataset": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_DATASETS]}
    coord.state = MagicMock()
    coord.state.get_dataset = AsyncMock(return_value={})
    await coord.get_dataset()
    assert coord.ds["dataset"] == {}


async def test_get_dataset_parses_when_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"dataset": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_DATASETS]}
    coord.state = MagicMock()
    coord.state.get_dataset = AsyncMock(
        return_value={"tank": {"id": "tank", "type": "FILESYSTEM", "name": "tank"}}
    )
    await coord.get_dataset()
    assert "tank" in coord.ds["dataset"]


# ---------------------------
#   get_disk
# ---------------------------
# The disk.query normalization and netdata/API-fallback temperature-
# enrichment logic these tests used to exercise directly now lives in and is
# tested by aiotruenas's own TrueNASState.get_disk() (see
# tests/test_domain_state.py in that repo). get_disk just delegates and
# assigns the result, so this only needs to lock in that plumbing.
async def test_get_disk_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {"disk": {}}
    coord.state = MagicMock()
    coord.state.get_disk = AsyncMock(
        return_value={"disk1": {"name": "sda", "temperature": 35.0}}
    )
    await coord.get_disk()
    assert coord.ds["disk"]["disk1"]["temperature"] == 35.0


# ---------------------------
#   get_vm
# ---------------------------
# The memory/running derivation these tests used to exercise directly now
# lives in and is tested by aiotruenas's own TrueNASState.get_vm().
# _refresh_vm just delegates and assigns the result, so this only needs to
# lock in that plumbing.
async def test_get_vm_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"vm": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    await coord.get_vm()
    assert coord.ds["vm"] == {}


async def test_refresh_vm_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {"vm": {}}
    coord.state = MagicMock()
    coord.state.get_vm = AsyncMock(return_value={1: {"memory": 2, "running": True}})
    await coord._refresh_vm()
    assert coord.ds["vm"]["1"]["memory"] == 2
    assert coord.ds["vm"]["1"]["running"] is True


# ---------------------------
#   get_vm push subscription wiring
# ---------------------------
async def test_get_vm_ensures_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"vm": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_VMS]}
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_vm = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_vm()

    coord.api.subscribe_events.assert_awaited_once_with("vm.query")
    assert coord._vm_push.sub_id == "sub-1"
    await coord._vm_push.consumer.stop()


async def test_on_vm_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"vm": {}}
    coord.state = MagicMock()
    coord.state.get_vm = AsyncMock(return_value={1: {"running": True}})
    coord.async_set_updated_data = MagicMock()

    await coord._on_vm_push([{"msg": "changed"}])

    assert coord.ds["vm"]["1"]["running"] is True
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


async def test_stop_vm_push_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_push_subscription(
        coord._vm_push,
        coord._VM_EVENT,
        coord._on_vm_push,
        label="vm",
    )

    await coord.stop_vm_push()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._vm_push.sub_id is None


async def test_get_vm_not_monitored_stops_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"vm": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()
    coord._vm_push.sub_id = "sub-1"

    await coord.get_vm()

    assert coord.ds["vm"] == {}
    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._vm_push.sub_id is None


# ---------------------------
#   get_container
# ---------------------------
# The legacy-vs-v26 dispatch, field normalization and cpu/memory/ip_address
# derivation these tests used to exercise directly now live in and are
# tested by aiotruenas's own TrueNASState.get_container(). _refresh_container
# just delegates and assigns the result, so this only needs to lock in that
# plumbing.
async def test_refresh_container_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {"container": {}}
    coord.state = MagicMock()
    coord.state.get_container = AsyncMock(
        return_value={"c1": {"cpu": 1, "memory": 1, "running": True}}
    )
    await coord._refresh_container()
    assert coord.ds["container"]["c1"]["cpu"] == 1
    assert coord.ds["container"]["c1"]["running"] is True


def test_supports_container_api_from_26() -> None:
    coord = _bare_coordinator()
    coord._version = (25, 10)
    assert coord.supports_container_api() is False
    coord._version = (26, 0)
    assert coord.supports_container_api() is True


def test_supports_service_control_from_26() -> None:
    coord = _bare_coordinator()
    coord._version = (25, 10)
    assert coord.supports_service_control() is False
    coord._version = (26, 0)
    assert coord.supports_service_control() is True


async def test_get_container_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"container": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    await coord.get_container()
    assert coord.ds["container"] == {}


# ---------------------------
#   get_container push subscription wiring
# ---------------------------
async def test_get_container_ensures_push_subscription_legacy_topic() -> None:
    coord = _bare_coordinator()
    coord.ds = {"container": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_CONTAINERS]}
    coord._version = (25, 10)
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_container = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_container()

    coord.api.subscribe_events.assert_awaited_once_with("virt.instance.query")
    assert coord._container_push.sub_id == "sub-1"
    await coord._container_push.consumer.stop()


async def test_get_container_ensures_push_subscription_v26_topic() -> None:
    coord = _bare_coordinator()
    coord.ds = {"container": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_CONTAINERS]}
    coord._version = (26, 0)
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_container = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_container()

    coord.api.subscribe_events.assert_awaited_once_with("container.query")
    assert coord._container_push.sub_id == "sub-1"
    await coord._container_push.consumer.stop()


async def test_get_container_unknown_version_uses_legacy_topic() -> None:
    coord = _bare_coordinator()
    coord.ds = {"container": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_CONTAINERS]}
    coord._version = None
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_container = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))

    await coord.get_container()

    coord.api.subscribe_events.assert_awaited_once_with("virt.instance.query")
    await coord._container_push.consumer.stop()


async def test_on_container_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"container": {}}
    coord._version = (25, 10)
    coord.state = MagicMock()
    coord.state.get_container = AsyncMock(return_value={"c1": {"running": True}})
    coord.async_set_updated_data = MagicMock()

    await coord._on_container_push([{"msg": "changed"}])

    assert coord.ds["container"]["c1"]["running"] is True
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


async def test_stop_container_push_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_push_subscription(
        coord._container_push,
        "virt.instance.query",
        coord._on_container_push,
        label="container",
    )

    await coord.stop_container_push()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._container_push.sub_id is None


async def test_get_container_not_monitored_stops_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"container": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()
    coord._container_push.sub_id = "sub-1"

    await coord.get_container()

    assert coord.ds["container"] == {}
    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._container_push.sub_id is None


# ---------------------------
#   get_directoryservices
# ---------------------------
async def test_get_directoryservices_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"directoryservices": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.api.query = AsyncMock()
    await coord.get_directoryservices()
    assert coord.ds["directoryservices"] == {}


async def test_refresh_directoryservices_delegates_to_state() -> None:
    """The config+status merge, empty-when-unconfigured and healthy
    derivation these tests used to exercise directly now live in and are
    tested by aiotruenas's own TrueNASState.get_directoryservices().
    get_directoryservices just gates on the monitored group and delegates,
    so this only needs to lock in that plumbing."""
    coord = _bare_coordinator()
    coord.ds = {"directoryservices": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {
        CONF_MONITORED_GROUPS: [MONITOR_GROUP_DIRECTORY_SERVICES]
    }
    coord.state = MagicMock()
    coord.state.get_directoryservices = AsyncMock(return_value={1: {"healthy": True}})
    await coord.get_directoryservices()
    assert coord.ds["directoryservices"]["1"]["healthy"] is True


# ---------------------------
#   get_certificates
# ---------------------------
async def test_get_certificates_computes_days_until_expiry() -> None:
    coord = _bare_coordinator()
    coord.ds = {}
    coord.api = MagicMock()
    future = datetime.now(UTC) + timedelta(days=10)
    coord.api.query = AsyncMock(
        return_value=[
            {
                "id": 1,
                "name": "cert1",
                "cert_type": "CERTIFICATE",
                "until": future.strftime("%c"),
            }
        ]
    )
    await coord.get_certificates()
    assert coord.ds["certificate"]["cert1"]["days_until_expiry"] in (9, 10)


async def test_get_certificates_none_expiry_when_until_missing() -> None:
    coord = _bare_coordinator()
    coord.ds = {}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=[{"id": 1, "name": "cert1"}])
    await coord.get_certificates()
    assert coord.ds["certificate"]["cert1"]["days_until_expiry"] is None


async def test_get_certificates_keyed_by_common_name_when_present() -> None:
    coord = _bare_coordinator()
    coord.ds = {}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[
            {
                "id": 1,
                "name": "letsencrypt-2026-08-27-172301",
                "common": "nas.example.com",
            }
        ]
    )
    await coord.get_certificates()
    cert = coord.ds["certificate"].get("nas.example.com")
    assert cert is not None
    assert cert["name"] == "letsencrypt-2026-08-27-172301"


async def test_get_certificates_falls_back_to_name_when_common_empty() -> None:
    coord = _bare_coordinator()
    coord.ds = {}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=[{"id": 1, "name": "cert1", "common": ""}])
    await coord.get_certificates()
    assert "cert1" in coord.ds["certificate"]


async def test_get_certificates_falls_back_to_name_on_shared_common() -> None:
    """Two certificates sharing a common name must not collapse into one.

    Keying both by the shared ``common`` would make the second entry
    overwrite the first under the same dict key, silently dropping one
    certificate's sensors -- see ``_assign_certificate_identities``.
    """
    coord = _bare_coordinator()
    coord.ds = {}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[
            {"id": 1, "name": "cert-a", "common": "shared.example.com"},
            {"id": 2, "name": "cert-b", "common": "shared.example.com"},
        ]
    )
    await coord.get_certificates()
    assert set(coord.ds["certificate"].keys()) == {"cert-a", "cert-b"}


async def test_get_certificates_keeps_name_fallback_once_common_has_collided() -> None:
    """A common name that collided once must not flip back to identity later.

    If cert-b (sharing cert-a's common) disappears on the next poll, cert-a's
    common becomes unique again. Without persisting the collision, cert-a's
    identity would flip from ``name`` back to ``common``, changing its dict
    key/unique_id and orphaning its own recorder statistics -- the exact
    failure this migration exists to prevent (Sourcery finding on an earlier
    version of ``_assign_certificate_identities``).
    """
    coord = _bare_coordinator()
    coord.ds = {}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[
            {"id": 1, "name": "cert-a", "common": "shared.example.com"},
            {"id": 2, "name": "cert-b", "common": "shared.example.com"},
        ]
    )
    await coord.get_certificates()
    assert set(coord.ds["certificate"].keys()) == {"cert-a", "cert-b"}

    coord.api.query = AsyncMock(
        return_value=[
            {"id": 1, "name": "cert-a", "common": "shared.example.com"},
        ]
    )
    await coord.get_certificates()
    assert set(coord.ds["certificate"].keys()) == {"cert-a"}


async def test_get_certificates_survives_name_rotation_with_stable_common() -> None:
    """A rotating ACME-style tool renaming the cert on every renewal (#113).

    Keeping ``common`` stable across polls must keep the same dict key/entity
    (rather than orphaning the previous name-keyed entry), even though the
    underlying ``id``/``name`` change on every run.
    """
    coord = _bare_coordinator()
    coord.ds = {}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[
            {
                "id": 1,
                "name": "letsencrypt-2026-08-27-090000",
                "common": "nas.example.com",
            }
        ]
    )
    await coord.get_certificates()
    coord.api.query = AsyncMock(
        return_value=[
            {
                "id": 2,
                "name": "letsencrypt-2026-11-27-090000",
                "common": "nas.example.com",
            }
        ]
    )
    await coord.get_certificates()
    assert list(coord.ds["certificate"].keys()) == ["nas.example.com"]
    assert coord.ds["certificate"]["nas.example.com"]["name"] == (
        "letsencrypt-2026-11-27-090000"
    )
    assert coord.ds["certificate"]["nas.example.com"]["id"] == 2


# ---------------------------
#   get_arc
# ---------------------------
# The netdata-graph parsing these tests used to exercise directly now lives
# in and is tested by aiotruenas's own TrueNASState.get_arc(). get_arc just
# delegates and assigns the result, so this only needs to lock in that
# plumbing.
async def test_get_arc_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {}
    coord.state = MagicMock()
    coord.state.get_arc = AsyncMock(return_value={"data_hit_percent": 90.0})
    await coord.get_arc()
    assert coord.ds["arc"]["data_hit_percent"] == 90.0


# ---------------------------
#   get_ups
# ---------------------------
# The graph-discovery/parsing these tests used to exercise directly now
# lives in and is tested by aiotruenas's own TrueNASState.get_ups(). get_ups
# just gates on the monitored group and delegates, so this only needs to
# lock in that plumbing.
async def test_get_ups_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"ups": {"stale": 1}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    await coord.get_ups()
    assert coord.ds["ups"] == {}


async def test_get_ups_delegates_to_state_when_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"ups": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_UPS]}
    coord.state = MagicMock()
    coord.state.get_ups = AsyncMock(return_value={"battery_charge": 80.0})
    await coord.get_ups()
    assert coord.ds["ups"]["battery_charge"] == 80.0


# ---------------------------
#   get_cloudsync / get_replication / get_rsync / get_snapshottask / get_scrub
# ---------------------------
async def test_get_cloudsync_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cloudsync": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    await coord.get_cloudsync()
    assert coord.ds["cloudsync"] == {}


async def test_get_cloudsync_parses_when_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cloudsync": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_CLOUDSYNC]}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.state = MagicMock()
    coord.state.get_cloudsync = AsyncMock(
        return_value={"cs1": {"id": "cs1", "description": "backup"}}
    )
    await coord.get_cloudsync()
    assert "cs1" in coord.ds["cloudsync"]


async def test_get_cloudsync_not_monitored_stops_active_push() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cloudsync": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()
    consumer = MagicMock()
    consumer.stop = AsyncMock()
    coord._cloudsync_push.sub_id = "sub-1"
    coord._cloudsync_push.consumer = consumer

    await coord.get_cloudsync()

    assert coord.ds["cloudsync"] == {}
    consumer.stop.assert_awaited_once()
    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._cloudsync_push.sub_id is None


async def test_refresh_replication_delegates_to_state() -> None:
    """The job-state-fallback logic this test used to exercise directly now
    lives in and is tested by aiotruenas's own TrueNASState.get_replication().
    _refresh_replication just delegates and assigns the result, so this only
    needs to lock in that plumbing."""
    coord = _bare_coordinator()
    coord.ds = {"replication": {}}
    coord.state = MagicMock()
    coord.state.get_replication = AsyncMock(
        return_value={1: {"id": 1, "name": "repl1", "state": "RUNNING"}}
    )
    await coord._refresh_replication()
    assert coord.ds["replication"]["1"]["state"] == "RUNNING"


async def test_get_replication_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"replication": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.api.query = AsyncMock()
    await coord.get_replication()
    assert coord.ds["replication"] == {}


async def test_get_replication_not_monitored_stops_active_push() -> None:
    coord = _bare_coordinator()
    coord.ds = {"replication": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()
    consumer = MagicMock()
    consumer.stop = AsyncMock()
    coord._replication_push.sub_id = "sub-1"
    coord._replication_push.consumer = consumer

    await coord.get_replication()

    assert coord.ds["replication"] == {}
    consumer.stop.assert_awaited_once()
    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._replication_push.sub_id is None


async def test_get_rsync_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"rsynctask": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.api.query = AsyncMock()
    await coord.get_rsync()
    assert coord.ds["rsynctask"] == {}


async def test_get_rsync_not_monitored_stops_active_push() -> None:
    coord = _bare_coordinator()
    coord.ds = {"rsynctask": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock()
    consumer = MagicMock()
    consumer.stop = AsyncMock()
    coord._rsync_push.sub_id = "sub-1"
    coord._rsync_push.consumer = consumer

    await coord.get_rsync()

    assert coord.ds["rsynctask"] == {}
    consumer.stop.assert_awaited_once()
    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._rsync_push.sub_id is None


async def test_get_rsync_parses_when_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"rsynctask": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_RSYNC]}
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord.state = MagicMock()
    coord.state.get_rsync = AsyncMock(return_value={1: {"id": 1, "path": "/mnt/tank"}})
    await coord.get_rsync()
    assert "1" in coord.ds["rsynctask"]


async def test_get_snapshottask_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"snapshottask": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    await coord.get_snapshottask()
    assert coord.ds["snapshottask"] == {}


async def test_get_snapshottask_delegates_to_state_when_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"snapshottask": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_SNAPSHOTS]}
    schedule = {"minute": "0", "hour": "*", "dom": "*", "month": "*", "dow": "*"}
    coord.state = MagicMock()
    coord.state.get_snapshottask = AsyncMock(
        return_value={1: {"dataset": "tank/data", "schedule": schedule}}
    )
    await coord.get_snapshottask()
    assert "1" in coord.ds["snapshottask"]
    assert coord.ds["snapshottask"]["1"]["schedule"] == schedule


async def test_get_scrub_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {"scrub": {}}
    coord.state = MagicMock()
    coord.state.get_scrub = AsyncMock(return_value={1: {"pool_name": "tank"}})
    await coord.get_scrub()
    assert "1" in coord.ds["scrub"]


# ---------------------------
#   get_app / app update job tracking
# ---------------------------
# The running/update_available derivation (catalog upgrade_available vs.
# custom-app image_updates_available fallback) these tests used to exercise
# directly now lives in and is tested by aiotruenas's own
# TrueNASState.get_app(). _refresh_app just delegates and assigns the
# result, so this only needs to lock in that plumbing.
async def test_refresh_app_delegates_to_state() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {}}
    coord.state = MagicMock()
    coord.state.get_app = AsyncMock(
        return_value={"app1": {"running": True, "update_available": True}}
    )
    coord._refresh_app_update_jobs = AsyncMock()
    await coord._refresh_app()
    assert coord.ds["app"]["app1"]["running"] is True
    assert coord.ds["app"]["app1"]["update_available"] is True
    assert coord.ds["app"]["app1"]["update_jobid"] == 0


async def test_refresh_app_carries_forward_update_job_tracking() -> None:
    """An in-progress upgrade job's tracking state must survive across a
    poll, even though TrueNASState.get_app() returns a freshly-built dict
    that never carries these HA-specific fields (#101-style regression:
    losing update_jobid would strand the update entity 'in progress'
    forever)."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {
            "app1": {
                "update_jobid": 5,
                "update_progress": 42,
                "update_state": "RUNNING",
                "update_description": "Pulling image",
                "update_ended_jobid": 3,
            }
        }
    }
    coord.state = MagicMock()
    coord.state.get_app = AsyncMock(
        return_value={"app1": {"running": True}, "app2": {"running": True}}
    )
    coord._refresh_app_update_jobs = AsyncMock()
    await coord._refresh_app()
    assert coord.ds["app"]["app1"]["update_jobid"] == 5
    assert coord.ds["app"]["app1"]["update_progress"] == 42
    assert coord.ds["app"]["app1"]["update_state"] == "RUNNING"
    assert coord.ds["app"]["app1"]["update_ended_jobid"] == 3
    assert coord.ds["app"]["app2"]["update_ended_jobid"] == 0


# ---------------------------
#   get_app push subscription wiring
# ---------------------------
async def test_get_app_ensures_push_subscription() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {}}
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.state = MagicMock()
    coord.state.get_app = AsyncMock(return_value={})
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord._refresh_app_update_jobs = AsyncMock()

    await coord.get_app()

    coord.api.subscribe_events.assert_awaited_once_with("app.query")
    assert coord._app_push.sub_id == "sub-1"
    await coord._app_push.consumer.stop()


async def test_on_app_push_refreshes_and_notifies() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {}}
    coord.state = MagicMock()
    coord.state.get_app = AsyncMock(return_value={"app1": {"running": True}})
    coord._refresh_app_update_jobs = AsyncMock()
    coord.async_set_updated_data = MagicMock()

    await coord._on_app_push([{"msg": "changed"}])

    assert coord.ds["app"]["app1"]["running"] is True
    coord.async_set_updated_data.assert_called_once_with(coord.ds)


def _coordinator_with_app(state: str) -> TrueNASCoordinator:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"state": state, "status": state.lower()}}}
    coord.state = MagicMock()
    coord.state.get_app = AsyncMock(side_effect=lambda: {"app1": {"state": state}})
    coord._refresh_app_update_jobs = AsyncMock()
    coord.async_update_listeners = MagicMock()
    return coord


@pytest.mark.parametrize(
    ("state", "status"),
    [("RUNNING", "running"), ("CRASHED", "crashed"), (None, "unknown")],
)
async def test_refresh_app_derives_a_lowercase_status(
    state: str | None, status: str
) -> None:
    coord = _coordinator_with_app("STOPPED")
    coord.state.get_app = AsyncMock(return_value={"app1": {"state": state}})

    await coord._refresh_app()

    assert coord.ds["app"]["app1"]["status"] == status


async def test_app_transition_is_shown_at_once_and_survives_a_refresh() -> None:
    coord = _coordinator_with_app("RUNNING")

    coord.begin_app_transition("app1", "STOPPING")

    assert coord.ds["app"]["app1"]["state"] == "STOPPING"
    assert coord.ds["app"]["app1"]["status"] == "stopping"
    coord.async_update_listeners.assert_called_once_with()
    await coord._refresh_app()
    assert coord.ds["app"]["app1"]["state"] == "STOPPING"
    assert coord.ds["app"]["app1"]["status"] == "stopping"


async def test_ended_app_transition_lets_the_truenas_state_through() -> None:
    coord = _coordinator_with_app("STOPPED")
    coord.begin_app_transition("app1", "DEPLOYING")

    coord.end_app_transition("app1", "DEPLOYING")
    await coord._refresh_app()

    assert coord.ds["app"]["app1"]["status"] == "stopped"


async def test_ending_an_older_app_transition_keeps_the_newer_one() -> None:
    coord = _coordinator_with_app("STOPPED")
    coord.begin_app_transition("app1", "DEPLOYING")
    coord.begin_app_transition("app1", "STOPPING")

    coord.end_app_transition("app1", "DEPLOYING")
    await coord._refresh_app()

    assert coord.ds["app"]["app1"]["status"] == "stopping"


def test_ending_an_app_transition_restores_the_reported_state_at_once() -> None:
    """Without a refresh in between, e.g. because app.query failed."""
    coord = _coordinator_with_app("STOPPED")
    coord.begin_app_transition("app1", "DEPLOYING")
    coord.async_update_listeners.reset_mock()

    coord.end_app_transition("app1", "DEPLOYING")

    assert coord.ds["app"]["app1"]["state"] == "STOPPED"
    assert coord.ds["app"]["app1"]["status"] == "stopped"
    assert coord.app_transition("app1") is None
    coord.async_update_listeners.assert_called_once_with()


@pytest.mark.parametrize(
    ("second", "ended", "shown"),
    [
        ("DEPLOYING", "DEPLOYING", "DEPLOYING"),
        ("STOPPING", "STOPPING", "DEPLOYING"),
    ],
)
def test_app_shows_the_job_that_is_still_running(
    second: str, ended: str, shown: str
) -> None:
    coord = _coordinator_with_app("STOPPED")
    coord.begin_app_transition("app1", "DEPLOYING")
    coord.begin_app_transition("app1", second)
    assert coord.ds["app"]["app1"]["state"] == second

    coord.end_app_transition("app1", ended)

    assert coord.ds["app"]["app1"]["state"] == shown


def test_app_transition_for_an_unknown_app_notifies_nobody() -> None:
    coord = _coordinator_with_app("RUNNING")

    coord.begin_app_transition("gone", "STOPPING")

    assert "gone" not in coord.ds["app"]
    coord.async_update_listeners.assert_not_called()


async def test_stop_app_push_unsubscribes_and_clears() -> None:
    coord = _bare_coordinator()
    coord.hass = _hass_with_background_tasks()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", asyncio.Queue()))
    coord.api.unsubscribe_events = AsyncMock()
    await coord._ensure_push_subscription(
        coord._app_push,
        coord._APP_EVENT,
        coord._on_app_push,
        label="app",
    )

    await coord.stop_app_push()

    coord.api.unsubscribe_events.assert_awaited_once_with("sub-1")
    assert coord._app_push.sub_id is None


async def test_refresh_app_update_job_mirrors_running_progress() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 5}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[
            {
                "id": 5,
                "state": "RUNNING",
                "progress": {"percent": 42, "description": "Pulling image"},
            }
        ]
    )
    job = await coord.async_refresh_app_update_job("app1")
    assert job is not None
    assert job["state"] == "RUNNING"
    coord.api.query.assert_awaited_once_with("core.get_jobs", params=[[["id", "=", 5]]])
    app = coord.ds["app"]["app1"]
    assert app["update_jobid"] == 5
    assert app["update_state"] == "RUNNING"
    assert app["update_progress"] == 42
    assert app["update_description"] == "Pulling image"


async def test_refresh_app_update_job_resets_when_finished() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 5, "update_progress": 90}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[{"id": 5, "state": "SUCCESS", "progress": {"percent": 100}}]
    )
    job = await coord.async_refresh_app_update_job("app1")
    assert job is not None
    assert job["state"] == "SUCCESS"
    app = coord.ds["app"]["app1"]
    assert app["update_jobid"] == 0
    assert app["update_state"] == "SUCCESS"
    assert app["update_ended_jobid"] == 5
    # Final progress stays visible for troubleshooting.
    assert app["update_progress"] == 100


async def test_refresh_app_update_job_keeps_waiting_job_active() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 7}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[
            {
                "id": 7,
                "state": "WAITING",
                "progress": {"percent": 0, "description": "Queued"},
            }
        ]
    )
    job = await coord.async_refresh_app_update_job("app1")
    assert job is not None
    assert job["state"] == "WAITING"
    app = coord.ds["app"]["app1"]
    assert app["update_jobid"] == 7
    assert app["update_state"] == "WAITING"
    assert app["update_progress"] == 0
    assert app["update_description"] == "Queued"


async def test_refresh_app_update_job_failed_keeps_final_progress() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 5}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[
            {
                "id": 5,
                "state": "FAILED",
                "error": "pull failed",
                "progress": {"percent": 40, "description": "Pulling image"},
            }
        ]
    )
    job = await coord.async_refresh_app_update_job("app1")
    assert job is not None
    assert job["state"] == "FAILED"
    app = coord.ds["app"]["app1"]
    assert app["update_jobid"] == 0
    assert app["update_state"] == "FAILED"
    assert app["update_ended_jobid"] == 5
    assert app["update_progress"] == 40
    assert app["update_description"] == "Pulling image"


async def test_refresh_app_update_job_resets_when_job_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 5}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=[])
    assert await coord.async_refresh_app_update_job("app1") is None
    app = coord.ds["app"]["app1"]
    assert app["update_jobid"] == 0
    assert app["update_ended_jobid"] == 5
    assert app["update_state"] == "unknown"
    assert [(r.levelno, r.getMessage(), r.exc_info) for r in caplog.records] == [
        (
            logging.WARNING,
            "Upgrade job 5 for app app1 no longer exists on truenas.local; "
            "stopped tracking",
            None,
        )
    ]


async def test_refresh_app_update_job_keeps_job_on_api_error() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 5, "update_progress": 30}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=None)
    assert await coord.async_refresh_app_update_job("app1") is None
    assert coord.ds["app"]["app1"]["update_jobid"] == 5
    assert coord.ds["app"]["app1"]["update_progress"] == 30


async def test_refresh_app_update_job_skips_without_jobid() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 0}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock()
    assert await coord.async_refresh_app_update_job("app1") is None
    assert await coord.async_refresh_app_update_job("missing") is None
    coord.api.query.assert_not_awaited()


async def test_refresh_app_update_jobs_polls_every_tracked_app() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app": {
            "app1": {"update_jobid": 5},
            "app2": {"update_jobid": 0},
            "app3": {"update_jobid": 6},
        }
    }
    coord._adopt_running_app_upgrade_jobs = AsyncMock()
    coord.async_refresh_app_update_job = AsyncMock()
    await coord._refresh_app_update_jobs()
    assert sorted(
        c.args[0] for c in coord.async_refresh_app_update_job.await_args_list
    ) == ["app1", "app3"]


_APP_UPGRADE_JOBS_FILTER = [
    [["method", "=", "app.upgrade"], ["state", "in", ["RUNNING", "WAITING"]]]
]


def _upgrade_job(job_id: int, app: object, state: str = "RUNNING") -> dict:
    return {"id": job_id, "method": "app.upgrade", "state": state, "arguments": [app]}


async def test_adopt_running_app_upgrade_jobs_tracks_jobs_after_restart(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An upgrade that outlived an HA restart is tracked again (#166 leftover)."""
    coord = _bare_coordinator()
    coord.ds = {
        "app": {
            "app1": {"update_jobid": 0, "update_state": "unknown"},
            "app2": {"update_jobid": 0, "update_state": "unknown"},
            "app3": {"update_jobid": 4, "update_state": "RUNNING"},
        }
    }
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[
            _upgrade_job(11, "app1"),
            _upgrade_job(12, "app2", state="WAITING"),
            _upgrade_job(4, "app3"),  # already tracked
            _upgrade_job(15, "app2", state="SUCCESS"),
            {**_upgrade_job(16, "app2"), "method": "app.stop"},
            _upgrade_job(17, None),
            {"id": 18, "method": "app.upgrade", "state": "RUNNING"},
            "not a job",
        ]
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.truenas_ce")

    await coord._adopt_running_app_upgrade_jobs()

    coord.api.query.assert_awaited_once_with(
        "core.get_jobs", params=_APP_UPGRADE_JOBS_FILTER
    )
    assert coord._app_upgrade_jobs_adopted is True
    apps = coord.ds["app"]
    assert apps["app1"] == {
        "update_jobid": 11,
        "update_adopted_jobid": 11,
        "update_state": "RUNNING",
    }
    assert apps["app2"] == {
        "update_jobid": 12,
        "update_adopted_jobid": 12,
        "update_state": "WAITING",
    }
    assert apps["app3"] == {"update_jobid": 4, "update_state": "RUNNING"}
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.DEBUG,
            "Tracking upgrade job 11 for app app1 on truenas.local that was "
            "already running",
        ),
        (
            logging.DEBUG,
            "Tracking upgrade job 12 for app app2 on truenas.local that was "
            "already running",
        ),
    ]


async def test_adopt_running_app_upgrade_jobs_adopts_queued_job_later() -> None:
    """A second upgrade of a tracked app is adopted once the first one ended."""
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 11, "update_state": "RUNNING"}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[_upgrade_job(11, "app1"), _upgrade_job(12, "app1", "WAITING")]
    )

    await coord._adopt_running_app_upgrade_jobs()

    assert coord._app_upgrade_jobs_adopted is False
    assert coord.ds["app"]["app1"] == {"update_jobid": 11, "update_state": "RUNNING"}

    coord.ds["app"]["app1"]["update_jobid"] = 0
    coord.api.query.return_value = [_upgrade_job(12, "app1")]
    await coord._adopt_running_app_upgrade_jobs()

    assert coord._app_upgrade_jobs_adopted is True
    assert coord.ds["app"]["app1"]["update_jobid"] == 12
    assert coord.ds["app"]["app1"]["update_adopted_jobid"] == 12


async def test_adopt_running_app_upgrade_jobs_retries_until_app_is_known(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A job whose app is missing from the app data is adopted on a later poll."""
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 0, "update_state": "unknown"}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(
        return_value=[_upgrade_job(11, "app1"), _upgrade_job(14, "app2")]
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.truenas_ce")

    await coord._adopt_running_app_upgrade_jobs()

    assert coord._app_upgrade_jobs_adopted is False
    assert (
        logging.DEBUG,
        "Upgrade job 14 for app app2 on truenas.local is running, but the app is "
        "not known yet; retrying on the next poll",
    ) in [(r.levelno, r.getMessage()) for r in caplog.records]
    assert coord.ds["app"]["app1"]["update_jobid"] == 11

    coord.ds["app"]["app2"] = {"update_jobid": 0, "update_state": "unknown"}
    await coord._adopt_running_app_upgrade_jobs()

    assert coord._app_upgrade_jobs_adopted is True
    assert coord.ds["app"]["app1"] == {
        "update_jobid": 11,
        "update_adopted_jobid": 11,
        "update_state": "RUNNING",
    }
    assert coord.ds["app"]["app2"] == {
        "update_jobid": 14,
        "update_adopted_jobid": 14,
        "update_state": "RUNNING",
    }


async def test_adopt_running_app_upgrade_jobs_retries_after_api_error() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 0}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=None)

    await coord._adopt_running_app_upgrade_jobs()

    assert coord._app_upgrade_jobs_adopted is False
    assert coord.ds["app"]["app1"]["update_jobid"] == 0


async def test_refresh_app_update_jobs_adopts_running_jobs_once() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"app1": {"update_jobid": 0}}}
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=[])
    coord.async_refresh_app_update_job = AsyncMock()

    await coord._refresh_app_update_jobs()
    await coord._refresh_app_update_jobs()

    coord.api.query.assert_awaited_once_with(
        "core.get_jobs", params=_APP_UPGRADE_JOBS_FILTER
    )


async def test_refresh_app_update_job_skips_job_finished_by_concurrent_pass(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Entity loop and coordinator poll may query the same job concurrently;
    only the pass that still tracks it records the end, so a failure is
    logged once (#166 leftover)."""
    coord = _bare_coordinator()
    vals = {"update_jobid": 5, "update_state": "RUNNING", "update_progress": 40}
    coord.ds = {"app": {"app1": vals}}
    failed = {"id": 5, "state": "FAILED", "error": "pull failed"}

    async def _query(method: str, params: object = None) -> list:
        # The other pass finished the job while this query was in flight.
        vals["update_jobid"] = 0
        vals["update_state"] = "FAILED"
        return [failed]

    coord.api = MagicMock()
    coord.api.query = AsyncMock(side_effect=_query)

    assert await coord.async_refresh_app_update_job("app1") is failed
    assert vals == {"update_jobid": 0, "update_state": "FAILED", "update_progress": 40}
    assert caplog.records == []


async def test_refresh_app_update_job_records_end_on_replaced_app_dict(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A poll that replaced ``ds["app"]`` mid-query must get the final state."""
    coord = _bare_coordinator()
    stale = {"update_jobid": 5, "update_state": "RUNNING"}
    fresh = {"update_jobid": 5, "update_state": "RUNNING"}
    coord.ds = {"app": {"app1": stale}}

    async def _query(method: str, params: object = None) -> list:
        coord.ds["app"] = {"app1": fresh}
        return [{"id": 5, "state": "FAILED", "error": "pull failed"}]

    coord.api = MagicMock()
    coord.api.query = AsyncMock(side_effect=_query)

    await coord.async_refresh_app_update_job("app1")

    assert fresh["update_jobid"] == 0
    assert fresh["update_state"] == "FAILED"
    assert stale == {"update_jobid": 5, "update_state": "RUNNING"}
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.ERROR,
            "Upgrade job 5 for app app1 on truenas.local finished with state "
            "FAILED: pull failed",
        )
    ]


# ---------------------------
#   app.stats subscription helpers
# ---------------------------
def test_get_app_identifier_prefers_name() -> None:
    coord = _bare_coordinator()
    assert coord._get_app_identifier({"name": "app1", "app_name": "legacy"}) == "app1"


def test_get_app_identifier_falls_back_to_app_name() -> None:
    coord = _bare_coordinator()
    assert coord._get_app_identifier({"app_name": "legacy"}) == "legacy"


def test_get_app_identifier_returns_none_when_missing() -> None:
    coord = _bare_coordinator()
    assert coord._get_app_identifier({}) is None


def test_resolve_app_stats_event_name_uses_poll_interval() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_POLL_INTERVAL: 30}
    assert coord._resolve_app_stats_event_name() == 'app.stats:{"interval": 30}'


def test_resolve_app_stats_event_name_falls_back_on_invalid_value() -> None:
    coord = _bare_coordinator()
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_POLL_INTERVAL: "bad"}
    assert (
        coord._resolve_app_stats_event_name()
        == f'app.stats:{{"interval": {DEFAULT_POLL_INTERVAL}}}'
    )


async def test_stop_app_stats_if_active_stops_when_subscribed() -> None:
    coord = _bare_coordinator()
    coord._app_stats_sub_id = "sub-1"
    coord.stop_app_stats = AsyncMock()
    await coord._stop_app_stats_if_active()
    coord.stop_app_stats.assert_awaited_once_with(force=True)


async def test_stop_app_stats_if_active_noop_when_not_subscribed() -> None:
    coord = _bare_coordinator()
    coord._app_stats_sub_id = None
    coord.stop_app_stats = AsyncMock()
    await coord._stop_app_stats_if_active()
    coord.stop_app_stats.assert_not_awaited()


async def test_maybe_teardown_changed_app_stats_subscription_stops_on_change() -> None:
    coord = _bare_coordinator()
    coord._app_stats_event_name = "old"
    coord.stop_app_stats = AsyncMock()
    await coord._maybe_teardown_changed_app_stats_subscription("new")
    coord.stop_app_stats.assert_awaited_once_with(force=True)


async def test_maybe_clear_inactive_app_stats_subscription_clears_when_inactive() -> (
    None
):
    coord = _bare_coordinator()
    coord._app_stats_sub_id = "sub-1"
    coord.api = MagicMock()
    coord.api.is_subscribed = AsyncMock(return_value=False)
    await coord._maybe_clear_inactive_app_stats_subscription()
    assert coord._app_stats_sub_id is None


async def test_subscribe_to_app_stats_handles_missing_sub_id() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.subscribe_events = AsyncMock(return_value=(None, None))
    await coord._subscribe_to_app_stats("event")
    assert coord._app_stats_sub_id is None
    assert coord._app_stats_subscribe_error == "no sub_id/queue returned"


async def test_subscribe_to_app_stats_handles_exception() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    boom = Exception("boom")
    coord.api.subscribe_events = AsyncMock(side_effect=boom)
    await coord._subscribe_to_app_stats("event")  # must not raise
    assert coord._app_stats_sub_id is None
    assert coord._app_stats_subscribe_error is boom


async def test_subscribe_to_app_stats_clears_error_on_success() -> None:
    """A stale error from a previous failed attempt must not leak into a

    later, successful subscription's state.
    """
    coord = _bare_coordinator()
    coord._app_stats_subscribe_error = Exception("stale")
    coord.api = MagicMock()
    coord.api.subscribe_events = AsyncMock(return_value=("sub-1", MagicMock()))
    await coord._subscribe_to_app_stats("event")
    assert coord._app_stats_subscribe_error is None


async def test_stop_app_stats_unsubscribe_exception_still_clears_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord.api.unsubscribe_events = AsyncMock(side_effect=Exception("boom"))
    coord._app_stats_sub_id = "sub-1"
    with caplog.at_level("DEBUG"):
        await coord.stop_app_stats()
    assert coord._app_stats_sub_id is None


async def test_stop_app_stats_not_connected_no_force_is_noop() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=False)
    coord._app_stats_sub_id = "sub-1"
    coord._app_stats_event_name = "event"
    await coord.stop_app_stats(force=False)
    assert coord._app_stats_sub_id == "sub-1"


def test_coerce_float_handles_invalid_values() -> None:
    coord = _bare_coordinator()
    assert coord._coerce_float(None) is None
    assert coord._coerce_float("bad") is None
    assert coord._coerce_float("3.5") == pytest.approx(3.5)


def test_collect_current_app_names_uses_identifier() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"a": {"name": "app1"}, "b": "not-a-dict"}}
    assert coord._collect_current_app_names() == {"app1"}


def test_get_known_app_names_returns_names_when_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app": {"a": {"name": "plex"}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: [MONITOR_GROUP_CONTAINERS]}
    assert coord.get_known_app_names() == {"plex"}


def test_get_known_app_names_empty_when_containers_not_monitored() -> None:
    """Regression guard: unlike get_app_stats(), get_app() (populating
    ds["app"]) has no monitor-group gate of its own -- get_known_app_names()
    must re-check MONITOR_GROUP_CONTAINERS itself, or a disabled "Containers"
    group would leak eagerly-discovered app_stats sensors.
    """
    coord = _bare_coordinator()
    coord.ds = {"app": {"a": {"name": "plex"}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    assert coord.get_known_app_names() == set()


def test_prune_stale_app_stats_removes_missing_entries() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app_stats": {"app1": {}, "stale": {}}}
    coord._prune_stale_app_stats({"app1"})
    assert coord.ds["app_stats"] == {"app1": {}}


# ---------------------------
#   get_cronjob
# ---------------------------
async def test_get_cronjob_empty_when_not_monitored() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cronjob": {"stale": {}}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {CONF_MONITORED_GROUPS: []}
    coord.api = MagicMock()
    await coord.get_cronjob()
    assert coord.ds["cronjob"] == {}


# display_name derivation now lives in and is tested by aiotruenas's own
# TrueNASState.get_cronjob(); the "skip disabled" filter below stays local
# (an HA options-flow behavior), so these tests mock the delegated result
# and lock in only the filtering plumbing.
async def test_get_cronjob_skips_disabled_by_default_behavior() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cronjob": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {
        CONF_MONITORED_GROUPS: [MONITOR_GROUP_CRONJOBS],
        CONF_BEHAVIORS: [BEHAVIOR_SKIP_DISABLED_CRONJOBS],
    }
    coord.state = MagicMock()
    coord.state.get_cronjob = AsyncMock(
        return_value={
            1: {"enabled": True, "display_name": "Job A"},
            2: {"enabled": False, "display_name": "Job B"},
        }
    )
    await coord.get_cronjob()
    assert "1" in coord.ds["cronjob"]
    assert "2" not in coord.ds["cronjob"]
    assert coord.ds["cronjob"]["1"]["display_name"] == "Job A"


async def test_get_cronjob_keeps_disabled_when_behavior_off() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cronjob": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {
        CONF_MONITORED_GROUPS: [MONITOR_GROUP_CRONJOBS],
        CONF_BEHAVIORS: [],
    }
    coord.state = MagicMock()
    coord.state.get_cronjob = AsyncMock(
        return_value={2: {"enabled": False, "display_name": "ls"}}
    )
    await coord.get_cronjob()
    assert coord.ds["cronjob"]["2"]["display_name"] == "ls"


async def test_get_cronjob_falls_back_to_legacy_option_when_behaviors_absent() -> None:
    coord = _bare_coordinator()
    coord.ds = {"cronjob": {}}
    coord.config_entry = MagicMock()
    coord.config_entry.options = {
        CONF_MONITORED_GROUPS: [MONITOR_GROUP_CRONJOBS],
        "cronjob_skip_disabled": False,
    }
    coord.config_entry.data = {}
    coord.state = MagicMock()
    coord.state.get_cronjob = AsyncMock(
        return_value={3: {"enabled": False, "display_name": "Cronjob 3"}}
    )
    await coord.get_cronjob()
    assert coord.ds["cronjob"]["3"]["display_name"] == "Cronjob 3"


# ---------------------------
#   app.stats: stopped apps keep their network interfaces
# ---------------------------
def _stats_entry(name: str, networks: list[dict] | None) -> dict:
    entry: dict = {"app_name": name, "cpu_usage": 0, "memory": 0}
    if networks is not None:
        entry["networks"] = networks
    return entry


def test_upsert_app_stats_keeps_known_interfaces_when_app_stops() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app_stats": {
            "plex": {
                "app_name": "plex",
                "networks": [
                    {"interface_name": "eth0", "rx_bytes": 10, "tx_bytes": 20}
                ],
            }
        }
    }
    coord._upsert_app_stats_entry(_stats_entry("plex", []))
    assert coord.ds["app_stats"]["plex"]["networks"] == [
        {"interface_name": "eth0", "rx_bytes": None, "tx_bytes": None, "stale": True}
    ]


def test_upsert_app_stats_no_interfaces_without_prior_knowledge() -> None:
    coord = _bare_coordinator()
    coord.ds = {"app_stats": {}}
    coord._upsert_app_stats_entry(_stats_entry("plex", []))
    assert coord.ds["app_stats"]["plex"]["networks"] == []


def test_upsert_app_stats_live_interfaces_replace_stale_ones() -> None:
    coord = _bare_coordinator()
    coord.ds = {
        "app_stats": {
            "plex": {
                "app_name": "plex",
                "networks": [
                    {
                        "interface_name": "eth0",
                        "rx_bytes": None,
                        "tx_bytes": None,
                        "stale": True,
                    }
                ],
            }
        }
    }
    coord._upsert_app_stats_entry(
        _stats_entry("plex", [{"interface_name": "eth0", "rx_bytes": 5, "tx_bytes": 6}])
    )
    assert coord.ds["app_stats"]["plex"]["networks"] == [
        {"interface_name": "eth0", "rx_bytes": 5, "tx_bytes": 6}
    ]


# ---------------------------
#   app-upgrade snapshot clean-up
# ---------------------------
_DAY_SECONDS = 86400
_OLD_UPGRADE = "Tank/app@ix-app-upgrade-app-1.0.0"
_OLD_UPGRADE_2 = "Tank/app/db@ix-app-upgrade-app-1.0.0"
_YOUNG_UPGRADE = "Tank/app@ix-app-upgrade-app-1.1.0"
_UPGRADE_FILTER = [["snapshot_name", "^", "ix-app-upgrade-"]]


def _snap(name: str, age_days: float, **extra: object) -> dict[str, object]:
    """Build a pool.snapshot.query entry created ``age_days`` ago."""
    created = datetime.now(UTC).timestamp() - age_days * _DAY_SECONDS
    return {
        "name": name,
        "properties": {"creation": {"rawvalue": str(int(created))}},
        "holds": {},  # TrueNAS reports {} for a snapshot without holds
        **extra,
    }


def test_expired_upgrade_snapshots_selects_only_old_upgrade_snapshots() -> None:
    """Everything that is not an old ix-app-upgrade snapshot must survive."""
    snapshots: list[object] = [
        _snap(_OLD_UPGRADE, 20),
        _snap(_YOUNG_UPGRADE, 3),
        # Not TrueNAS' upgrade snapshots: scheduled and hand-made ones.
        _snap("Tank/app@auto-2026-01-01_04-00", 99),
        _snap("Tank/app@my-ix-app-upgrade-keep", 99),
        # The prefix only in the dataset part, not in the snapshot name.
        _snap("Tank/ix-app-upgrade-x@manual", 99),
        # Held by a user: not ours to delete.
        _snap("Tank/held@ix-app-upgrade-app-0.9", 99, holds={"keep": 1}),
        # Age unknown: never deleted.
        {"name": "Tank/noage@ix-app-upgrade-app-0.9"},
        {
            "name": "Tank/badage@ix-app-upgrade-app-0.9",
            "properties": {"creation": {"rawvalue": "n/a"}},
        },
        {"name": "Tank/noprops@ix-app-upgrade-app-0.9", "properties": None},
        {
            "name": "Tank/nocreation@ix-app-upgrade-app-0.9",
            "properties": {"creation": "x"},
        },
        {"name": "no-at-sign-ix-app-upgrade-"},
        {"name": None},
        "not-a-mapping",
    ]
    cutoff = datetime.now(UTC).timestamp() - 14 * _DAY_SECONDS

    assert coordinator_module._expired_upgrade_snapshots(snapshots, cutoff) == [
        _OLD_UPGRADE
    ]


def test_expired_upgrade_snapshots_handles_real_shapes_and_the_cutoff() -> None:
    """A snapshot without holds ({} / []), an int rawvalue; cutoff is exclusive."""
    cutoff = 1_700_000_000

    def snap(name: str, raw: object, **extra: object) -> dict[str, object]:
        return {"name": name, "properties": {"creation": {"rawvalue": raw}}, **extra}

    snapshots = [
        snap("Tank/a@ix-app-upgrade-a-1", "1699999999", holds={}),
        snap("Tank/b@ix-app-upgrade-b-1", 1699999998, holds=[]),
        snap("Tank/c@ix-app-upgrade-c-1", str(cutoff), holds={}),  # on the cutoff
        snap("Tank/d@ix-app-upgrade-d-1", str(cutoff + 1), holds={}),
    ]

    assert coordinator_module._expired_upgrade_snapshots(snapshots, cutoff) == [
        "Tank/a@ix-app-upgrade-a-1",
        "Tank/b@ix-app-upgrade-b-1",
    ]


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(True, id="bool"),  # int(True) == 1 would look ancient
        pytest.param(False, id="false"),
        pytest.param(float("inf"), id="infinity"),  # int() raises OverflowError
        pytest.param(float("nan"), id="nan"),
        # int() would truncate these to an old, deletable epoch.
        pytest.param(1.5, id="fractional-float"),
        pytest.param(1_700_000_000.5, id="fractional-recent-float"),
        pytest.param("1.5", id="fractional-text"),
        pytest.param(0, id="epoch-zero"),  # not "created in 1970"
        pytest.param("-1", id="negative"),
        pytest.param("n/a", id="text"),
        pytest.param(None, id="null"),
    ],
)
def test_expired_upgrade_snapshots_skips_unusable_creation_times(raw: object) -> None:
    """A creation time that is not a real number counts as an unknown age."""
    snapshots = [
        {
            "name": "Tank/a@ix-app-upgrade-a-1",
            "holds": {},
            "properties": {"creation": {"rawvalue": raw}},
        },
        _snap(_OLD_UPGRADE, 20),
    ]
    cutoff = datetime.now(UTC).timestamp() - 14 * _DAY_SECONDS

    # The unusable ones are skipped without aborting; the valid one still goes.
    assert coordinator_module._expired_upgrade_snapshots(snapshots, cutoff) == [
        _OLD_UPGRADE
    ]


@pytest.mark.parametrize(
    "holds",
    [
        pytest.param(None, id="null"),
        pytest.param("keep", id="string"),
        pytest.param(1, id="number"),
        # Falsy but not "no holds": the old truthiness check would have deleted.
        pytest.param(0, id="zero"),
        pytest.param("", id="empty-string"),
        pytest.param(False, id="false"),
        pytest.param({"keep": 1}, id="hold-mapping"),
        pytest.param(["keep"], id="hold-list"),
    ],
)
def test_expired_upgrade_snapshots_skips_unknown_or_set_holds(holds: object) -> None:
    """A snapshot is deleted only when its holds are known and empty."""
    snapshots = [_snap("Tank/a@ix-app-upgrade-a-1", 99, holds=holds)]
    now = datetime.now(UTC).timestamp()

    assert coordinator_module._expired_upgrade_snapshots(snapshots, now) == []


def test_expired_upgrade_snapshots_skips_a_missing_holds_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without hold information (extra not honoured) nothing may be deleted,
    and the debug log says why (otherwise the option would silently do nothing).
    """
    snapshot = _snap("Tank/a@ix-app-upgrade-a-1", 99)
    del snapshot["holds"]
    now = datetime.now(UTC).timestamp()

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        assert coordinator_module._expired_upgrade_snapshots([snapshot], now) == []

    assert [(r.levelno, r.getMessage()) for r in _cleanup_records(caplog)] == [
        (
            logging.DEBUG,
            "Not deleting app upgrade snapshot Tank/a@ix-app-upgrade-a-1: hold "
            "information is missing or malformed",
        )
    ]


@pytest.mark.parametrize("bad", [None, {}, "x", 3])
def test_expired_upgrade_snapshots_ignores_non_list_result(bad: object) -> None:
    assert coordinator_module._expired_upgrade_snapshots(bad, 0) == []


def _cleanup_coordinator(
    retention: object,
    snapshots: object,
    delete_results: dict[str, object] | None = None,
) -> TrueNASCoordinator:
    """Coordinator whose API serves ``snapshots`` and records the deletes."""
    coord = _bare_coordinator()
    coord.config_entry.options = {CONF_SNAPSHOT_RETENTION_DAYS: retention}
    coord.api = MagicMock()
    coord.api.error = ""
    results = delete_results or {}

    async def _query(service: str, params: object = None) -> object:
        if service == "pool.snapshot.query":
            return snapshots
        assert service == "pool.snapshot.delete"
        assert isinstance(params, list)
        result = results.get(params[0], True)
        if isinstance(result, BaseException):
            raise result
        return result

    coord.api.query = AsyncMock(side_effect=_query)
    return coord


def _deleted(coord: TrueNASCoordinator) -> list[str]:
    return [
        c.args[1][0]
        for c in coord.api.query.await_args_list
        if c.args[0] == "pool.snapshot.delete"
    ]


async def test_cleanup_upgrade_snapshots_is_off_by_default() -> None:
    """Retention 0 (the default) must not even query TrueNAS."""
    coord = _cleanup_coordinator(0, [_snap(_OLD_UPGRADE, 99)])
    coord.config_entry.options = {}  # option never set

    await coord.cleanup_upgrade_snapshots()

    coord.api.query.assert_not_awaited()
    assert coord.last_snapshot_cleanup == datetime(1970, 1, 1, tzinfo=UTC)


async def test_cleanup_upgrade_snapshots_deletes_only_expired() -> None:
    coord = _cleanup_coordinator(
        14.0,  # the options form stores a number; tolerate a float
        [_snap(_OLD_UPGRADE, 20), _snap(_OLD_UPGRADE_2, 15), _snap(_YOUNG_UPGRADE, 3)],
    )

    await coord.cleanup_upgrade_snapshots()

    query_call = coord.api.query.await_args_list[0]
    assert query_call.args[0] == "pool.snapshot.query"
    assert query_call.args[1][0] == _UPGRADE_FILTER
    # Without these extras TrueNAS returns neither creation time nor holds, every
    # age would be "unknown" and nothing would ever be deleted.
    assert query_call.args[1][1] == {
        "extra": {"properties": ["creation"], "holds": True}
    }
    assert _deleted(coord) == [_OLD_UPGRADE, _OLD_UPGRADE_2]
    assert coord.last_snapshot_cleanup > datetime(1970, 1, 1, tzinfo=UTC)


async def test_cleanup_upgrade_snapshots_runs_at_most_once_a_day() -> None:
    coord = _cleanup_coordinator(14, [_snap(_OLD_UPGRADE, 20)])
    coord.last_snapshot_cleanup = datetime.now(UTC) - timedelta(hours=23)

    await coord.cleanup_upgrade_snapshots()
    coord.api.query.assert_not_awaited()

    coord.last_snapshot_cleanup = datetime.now(UTC) - timedelta(hours=25)
    await coord.cleanup_upgrade_snapshots()
    assert _deleted(coord) == [_OLD_UPGRADE]


def _next_attempt_in(coord: TrueNASCoordinator) -> timedelta:
    """How long until the clean-up is due again, given its throttle timestamp."""
    return (
        coord.last_snapshot_cleanup
        + coordinator_module._SNAPSHOT_CLEANUP_INTERVAL
        - datetime.now(UTC)
    )


def _assert_waits_a_full_day(coord: TrueNASCoordinator) -> None:
    """A completed run was stamped just now, so the next one is ~24 h away.

    Bounded on both sides: a stamp left at its initial 1970 value is far below
    the lower bound, one scheduled further out than a day is above the upper.
    """
    assert timedelta(hours=23, minutes=59) < _next_attempt_in(coord)
    assert _next_attempt_in(coord) <= timedelta(hours=24)


def _cleanup_records(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    """Records of the coordinator logger only (the test loop logs elsewhere)."""
    return [r for r in caplog.records if r.name == coordinator_module.__name__]


@pytest.mark.parametrize(
    ("bad", "error", "shown"),
    [
        (None, "Not authorized", "Not authorized"),
        ({}, "Not authorized", "Not authorized"),
        ("err", "Not authorized", "Not authorized"),
        (None, "", "unknown error"),
    ],
)
async def test_cleanup_upgrade_snapshots_failed_query_retries_hourly(
    bad: object, error: str, shown: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed listing deletes nothing, is retried in ~1 h (not on every 60 s
    poll, which would repeat api.query's own error log) and warns once.
    """
    coord = _cleanup_coordinator(14, bad)
    coord.api.error = error

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        await coord.cleanup_upgrade_snapshots()
        assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)
        # Not due yet: the next poll must not query again.
        await coord.cleanup_upgrade_snapshots()
        # Due again, fails again: still only the one warning.
        coord.last_snapshot_cleanup = datetime.now(UTC) - timedelta(hours=25)
        await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == []
    assert coord.api.query.await_count == 2
    assert [
        (r.levelno, r.getMessage(), r.exc_info) for r in _cleanup_records(caplog)
    ] == [
        (
            logging.WARNING,
            f"TrueNAS {coord.host} could not list app upgrade snapshots, "
            f"retrying hourly: {shown}",
            None,
        )
    ]


async def test_cleanup_upgrade_snapshots_warns_again_after_a_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _cleanup_coordinator(14, None)
    with caplog.at_level("WARNING", logger=coordinator_module.__name__):
        await coord.cleanup_upgrade_snapshots()  # fails -> warning 1
        assert len(_cleanup_records(caplog)) == 1
        coord.last_snapshot_cleanup = datetime.now(UTC) - timedelta(hours=25)
        coord.api.query = AsyncMock(return_value=[])
        await coord.cleanup_upgrade_snapshots()  # recovers
        assert len(_cleanup_records(caplog)) == 1
        coord.api.query = AsyncMock(return_value=None)
        coord.last_snapshot_cleanup = datetime.now(UTC) - timedelta(hours=25)
        await coord.cleanup_upgrade_snapshots()  # fails again -> warning 2

    assert len(_cleanup_records(caplog)) == 2


def test_cleanup_upgrade_snapshots_limits_match_the_readme() -> None:
    """The README promises these numbers, the other tests only follow them."""
    assert coordinator_module._SNAPSHOT_DELETE_LIMIT == 20
    assert coordinator_module._SNAPSHOT_DELETE_BUDGET == pytest.approx(30)
    assert coordinator_module._SNAPSHOT_CLEANUP_INTERVAL == timedelta(hours=24)
    assert coordinator_module._SNAPSHOT_CLEANUP_RETRY == timedelta(hours=1)


@pytest.mark.parametrize("snapshots", [[], [_snap(_YOUNG_UPGRADE, 3)]])
async def test_cleanup_upgrade_snapshots_nothing_due_waits_a_full_day(
    snapshots: list[object],
) -> None:
    coord = _cleanup_coordinator(14, snapshots)

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == []
    _assert_waits_a_full_day(coord)


async def test_cleanup_upgrade_snapshots_caps_deletions_per_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A big backlog is worked off in slices so one poll is never held up."""
    caplog.set_level(logging.DEBUG, logger=coordinator_module.__name__)
    limit = coordinator_module._SNAPSHOT_DELETE_LIMIT
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(limit + 5)]
    served = [_snap(n, 30) for n in names]
    coord = _cleanup_coordinator(14, served)

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:limit]
    # The hourly continuation leaves a trace in the debug log.
    assert (
        f"TrueNAS {coord.host}: {limit + 5} expired app upgrade snapshots, "
        f"deleting {limit} now, the rest follows hourly"
    ) in [r.getMessage() for r in _cleanup_records(caplog)]
    # The rest follows in an hour, not after a full day.
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)

    # An hour later the remaining five are picked up (TrueNAS no longer lists
    # the ones just deleted).
    del served[:limit]
    coord.last_snapshot_cleanup -= timedelta(hours=1, minutes=1)
    coord.api.query.reset_mock()
    await coord.cleanup_upgrade_snapshots()
    assert _deleted(coord) == names[limit:]
    _assert_waits_a_full_day(coord)


async def test_cleanup_upgrade_snapshots_exactly_the_cap_is_a_full_run() -> None:
    """The cap only defers when MORE than the limit is due."""
    limit = coordinator_module._SNAPSHOT_DELETE_LIMIT
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(limit)]
    coord = _cleanup_coordinator(14, [_snap(n, 30) for n in names])

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names
    _assert_waits_a_full_day(coord)


async def test_cleanup_upgrade_snapshots_failed_deletes_do_not_block_backlog() -> None:
    """Undeletable snapshots at the head of a big backlog must not eat the cap
    on every hourly retry: they are skipped until the next full run.
    """
    limit = coordinator_module._SNAPSHOT_DELETE_LIMIT
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(limit + 5)]
    stuck = set(names[:limit])  # the first full slice can never be deleted
    served = [_snap(n, 30) for n in names]
    coord = _cleanup_coordinator(14, served, delete_results=dict.fromkeys(stuck))

    await coord.cleanup_upgrade_snapshots()
    assert _deleted(coord) == names[:limit]
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)

    # Hourly retry: the stuck ones are still listed but skipped, so the other
    # five are reached (and that run is a full one -> a day until the next).
    coord.last_snapshot_cleanup -= timedelta(hours=1, minutes=1)
    coord.api.query.reset_mock()
    await coord.cleanup_upgrade_snapshots()
    assert _deleted(coord) == names[limit:]
    _assert_waits_a_full_day(coord)

    # The next full run tries the stuck ones again.
    coord.last_snapshot_cleanup -= timedelta(hours=25)
    coord.api.query.reset_mock()
    await coord.cleanup_upgrade_snapshots()
    assert set(_deleted(coord)) >= stuck


async def test_cleanup_upgrade_snapshots_raising_delete_does_not_stop_the_rest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exception from one delete is logged with its traceback, counted as a
    failure for this backlog, and the remaining snapshots are still deleted.
    """
    coord = _cleanup_coordinator(
        14,
        [_snap(_OLD_UPGRADE, 20), _snap(_OLD_UPGRADE_2, 20)],
        delete_results={_OLD_UPGRADE: RuntimeError("boom")},
    )

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == [_OLD_UPGRADE, _OLD_UPGRADE_2]
    warnings = [r for r in _cleanup_records(caplog) if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings] == [
        f"TrueNAS {coord.host} failed deleting app upgrade snapshot {_OLD_UPGRADE}"
    ]
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is RuntimeError
    # The run itself was complete: next attempt in a day, failure forgotten.
    _assert_waits_a_full_day(coord)
    assert coord._snapshot_delete_failed == set()


def _slow_deletes(
    coord: TrueNASCoordinator, monkeypatch: pytest.MonkeyPatch
) -> dict[str, float]:
    """Make every delete take longer than the whole time budget.

    The fake clock advances by ``clock["step"]`` seconds on each delete (set it
    to 0 for instant deletes), so the tests do not depend on how often the code
    reads the clock. The module's ``time`` is replaced, not ``time.monotonic``
    itself: the event loop uses that.
    """
    clock = {"now": 0.0, "step": coordinator_module._SNAPSHOT_DELETE_BUDGET + 1}
    monkeypatch.setattr(
        coordinator_module, "time", SimpleNamespace(monotonic=lambda: clock["now"])
    )
    inner = coord.api.query.side_effect

    async def _query(service: str, params: object = None) -> object:
        if service == "pool.snapshot.delete":
            clock["now"] += clock["step"]
        return await inner(service, params)

    coord.api.query = AsyncMock(side_effect=_query)
    return clock


async def test_cleanup_upgrade_snapshots_stops_when_the_time_budget_is_used_up(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Slow deletions must not hold a poll up: the run stops at the budget and
    the rest follows with the hourly retry instead of a day later.
    """
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(3)]
    served = [_snap(n, 30) for n in names]
    coord = _cleanup_coordinator(14, served)
    clock = _slow_deletes(coord, monkeypatch)

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:1]
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)
    assert [
        r.getMessage() for r in _cleanup_records(caplog) if r.levelno == logging.DEBUG
    ] == [
        f"TrueNAS {coord.host}: snapshot clean-up stopped (time budget used up), "
        "2 snapshot(s) left, retrying hourly"
    ]

    # An hour later (TrueNAS no longer lists the deleted one) the rest is done.
    clock["step"] = 0.0
    del served[:1]
    coord.last_snapshot_cleanup -= timedelta(hours=1, minutes=1)
    coord.api.query.reset_mock()
    await coord.cleanup_upgrade_snapshots()
    assert _deleted(coord) == names[1:]
    _assert_waits_a_full_day(coord)


@pytest.mark.parametrize(
    "failure",
    [pytest.param(None, id="reported"), pytest.param(RuntimeError("x"), id="raised")],
)
async def test_cleanup_upgrade_snapshots_budget_keeps_failures_for_the_backlog(
    failure: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run cut short by the budget is not a full run: failed names (reported
    or raised) are kept so the hourly retry does not hit them again first.
    """
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(3)]
    coord = _cleanup_coordinator(
        14, [_snap(n, 30) for n in names], delete_results={names[0]: failure}
    )
    clock = _slow_deletes(coord, monkeypatch)

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:1]
    assert coord._snapshot_delete_failed == {names[0]}
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)

    # Hourly retry: the failed one is still listed but skipped.
    clock["step"] = 0.0
    coord.last_snapshot_cleanup -= timedelta(hours=1, minutes=1)
    coord.api.query.reset_mock()
    await coord.cleanup_upgrade_snapshots()
    assert _deleted(coord) == names[1:]
    assert coord._snapshot_delete_failed == set()


async def test_cleanup_upgrade_snapshots_cap_and_budget_defer_once_and_keep_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More than the cap is due AND the budget runs out: still one hourly
    retry, and the failed name is remembered (not cleared as for a full run).
    """
    limit = coordinator_module._SNAPSHOT_DELETE_LIMIT
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(limit + 1)]
    coord = _cleanup_coordinator(
        14, [_snap(n, 30) for n in names], delete_results={names[0]: None}
    )
    _slow_deletes(coord, monkeypatch)

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:1]
    assert coord._snapshot_delete_failed == {names[0]}
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_budget_includes_a_slow_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing that eats the whole budget still allows one delete per run.

    The budget counts the listing, so the rest waits for the hourly retry; the
    one guaranteed delete keeps a slow TrueNAS from starving the clean-up.
    """
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(2)]
    coord = _cleanup_coordinator(14, [_snap(n, 30) for n in names])
    clock = _slow_deletes(coord, monkeypatch)
    inner = coord.api.query.side_effect

    async def _query(service: str, params: object = None) -> object:
        if service == "pool.snapshot.query":
            clock["now"] += coordinator_module._SNAPSHOT_DELETE_BUDGET + 1
        return await inner(service, params)

    coord.api.query = AsyncMock(side_effect=_query)

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:1]
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


@pytest.mark.parametrize(
    ("trigger", "new_retention", "deleted_count"),
    [
        pytest.param("pool.snapshot.query", 60, 0, id="longer-while-listing"),
        pytest.param("pool.snapshot.query", 0, 0, id="off-while-listing"),
        pytest.param("pool.snapshot.delete", 60, 1, id="longer-mid-batch"),
        pytest.param("pool.snapshot.delete", 0, 1, id="off-mid-batch"),
    ],
)
async def test_cleanup_upgrade_snapshots_stops_when_the_retention_changes(
    trigger: str, new_retention: int, deleted_count: int
) -> None:
    """Saving another retention while a run is in flight ends that run: its
    cutoff came from the old value, and deleting under it is irreversible.
    """
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(3)]
    coord = _cleanup_coordinator(14, [_snap(n, 30) for n in names])
    inner = coord.api.query.side_effect

    async def _query(service: str, params: object = None) -> object:
        result = await inner(service, params)
        if service == trigger:
            coord.config_entry.options = {CONF_SNAPSHOT_RETENTION_DAYS: new_retention}
        return result

    coord.api.query = AsyncMock(side_effect=_query)

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:deleted_count]
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


@pytest.mark.parametrize(
    ("trigger", "deleted_count"),
    [
        pytest.param("pool.snapshot.query", 0, id="stopped-while-listing"),
        pytest.param("pool.snapshot.delete", 1, id="stopped-mid-batch"),
    ],
)
async def test_cleanup_upgrade_snapshots_stops_once_the_cleanup_is_stopped(
    trigger: str, deleted_count: int
) -> None:
    """A call that swallowed the cancellation and returned must not let the
    run go on deleting after unload: the stop flag is checked before every
    deletion.
    """
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(3)]
    coord = _cleanup_coordinator(14, [_snap(n, 30) for n in names])
    inner = coord.api.query.side_effect

    async def _query(service: str, params: object = None) -> object:
        result = await inner(service, params)
        if service == trigger:
            await coord.stop_snapshot_cleanup()
        return result

    coord.api.query = AsyncMock(side_effect=_query)

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:deleted_count]
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_stops_when_the_connection_is_lost() -> None:
    """After a failed delete on a dead connection the rest is deferred instead
    of every further call trying to reconnect.
    """
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(3)]
    coord = _cleanup_coordinator(
        14, [_snap(n, 30) for n in names], delete_results={names[0]: None}
    )
    coord.api.connected = MagicMock(side_effect=[True, False])

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:1]
    # The failure came from the dead connection, not from the snapshot.
    assert coord._snapshot_delete_failed == set()
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_last_delete_on_a_lost_connection_retries() -> (
    None
):
    """A delete of the last (or only) name that loses the connection leaves no
    later check to catch it: the run must still count as unfinished, so the
    snapshot is retried within the hour and not marked as undeletable.
    """
    coord = _cleanup_coordinator(
        14, [_snap(_OLD_UPGRADE, 20)], delete_results={_OLD_UPGRADE: None}
    )
    coord.api.connected = MagicMock(side_effect=[True, False])

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == [_OLD_UPGRADE]
    assert coord._snapshot_delete_failed == set()
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_raised_delete_on_lost_connection_retries() -> (
    None
):
    """Same for a delete that raises while the connection drops."""
    coord = _cleanup_coordinator(
        14, [_snap(_OLD_UPGRADE, 20)], delete_results={_OLD_UPGRADE: OSError("gone")}
    )
    coord.api.connected = MagicMock(side_effect=[True, False])

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == [_OLD_UPGRADE]
    assert coord._snapshot_delete_failed == set()
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_retries_delete_lost_with_connection() -> None:
    """The retry is the point of not marking the name failed: once the
    connection is back, the next run deletes it.
    """
    results: dict[str, object] = {_OLD_UPGRADE: None}
    coord = _cleanup_coordinator(14, [_snap(_OLD_UPGRADE, 20)], delete_results=results)
    coord.api.connected = MagicMock(side_effect=[True, False])
    await coord.cleanup_upgrade_snapshots()

    results.clear()  # the delete works now
    coord.api.connected = MagicMock(return_value=True)
    coord.last_snapshot_cleanup -= timedelta(hours=2)
    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == [_OLD_UPGRADE, _OLD_UPGRADE]
    _assert_waits_a_full_day(coord)


async def test_cleanup_upgrade_snapshots_connection_lost_after_the_last_delete() -> (
    None
):
    """Only a failed delete is blamed on a dead connection: when the last one
    succeeded, the run is complete and the next one a day away.
    """
    coord = _cleanup_coordinator(14, [_snap(_OLD_UPGRADE, 20)])
    coord.api.connected = MagicMock(side_effect=[True, False])

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == [_OLD_UPGRADE]
    assert coord._snapshot_delete_failed == set()
    _assert_waits_a_full_day(coord)


async def test_cleanup_upgrade_snapshots_connection_lost_between_two_deletes() -> None:
    """A lost connection after a successful delete stops before the next one."""
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(3)]
    coord = _cleanup_coordinator(14, [_snap(n, 30) for n in names])
    coord.api.connected = MagicMock(side_effect=[True, False])

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:1]
    assert coord._snapshot_delete_failed == set()
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_keeps_earlier_failures_on_lost_conn() -> None:
    """A real failure before the connection dropped stays marked; only the
    delete that died with the connection is left out.
    """
    names = [f"Tank/a{i}@ix-app-upgrade-a-{i}" for i in range(3)]
    coord = _cleanup_coordinator(
        14,
        [_snap(n, 30) for n in names],
        delete_results={names[0]: None, names[1]: None},
    )
    # stop check + failure check for name 0, then the same pair for name 1
    coord.api.connected = MagicMock(side_effect=[True, True, True, False])

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == names[:2]
    assert coord._snapshot_delete_failed == {names[0]}
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_does_not_swallow_cancellation() -> None:
    """Cancelling the poll must propagate and must not count as a failed delete."""
    coord = _cleanup_coordinator(
        14,
        [_snap(_OLD_UPGRADE, 20)],
        delete_results={_OLD_UPGRADE: asyncio.CancelledError()},
    )

    with pytest.raises(asyncio.CancelledError):
        await coord.cleanup_upgrade_snapshots()

    assert coord._snapshot_delete_failed == set()
    # The run stopped partway: it is due again within the hour, not in 24 h.
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_unexpected_listing_error_retries_hourly() -> (
    None
):
    """An error escaping the listing must not make every poll retry it."""
    coord = _cleanup_coordinator(14, [])
    coord.api.query = AsyncMock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        await coord.cleanup_upgrade_snapshots()

    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_unexpected_error_after_listing_retries_hourly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error escaping the evaluation leaves the clean-up due within the hour."""
    coord = _cleanup_coordinator(14, [_snap(_OLD_UPGRADE, 20)])
    monkeypatch.setattr(
        coordinator_module,
        "_expired_upgrade_snapshots",
        MagicMock(side_effect=RuntimeError("boom")),
    )

    with pytest.raises(RuntimeError):
        await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == []
    assert timedelta(minutes=59) < _next_attempt_in(coord) <= timedelta(hours=1)


async def test_cleanup_upgrade_snapshots_switching_off_forgets_failed_names() -> None:
    """Turning the option off and on again starts with a clean slate."""
    coord = _cleanup_coordinator(0, [_snap(_OLD_UPGRADE, 20)])
    coord._snapshot_delete_failed.add(_OLD_UPGRADE)

    await coord.cleanup_upgrade_snapshots()

    assert coord._snapshot_delete_failed == set()


async def test_cleanup_upgrade_snapshots_uses_the_clamped_retention() -> None:
    """An absurd retention is capped at 365 days for the cutoff as well."""
    old, recent = "Tank/o@ix-app-upgrade-o-1", "Tank/r@ix-app-upgrade-r-1"
    coord = _cleanup_coordinator(10**9, [_snap(old, 400), _snap(recent, 300)])

    await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == [old]


async def test_cleanup_upgrade_snapshots_logs_each_delete_and_failed_delete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One undeletable snapshot (no role, clone depends on it) must neither
    raise nor stop the others; it is reported, the others are logged by name.
    """
    coord = _cleanup_coordinator(
        14,
        [_snap(_OLD_UPGRADE, 20), _snap(_OLD_UPGRADE_2, 20)],
        delete_results={_OLD_UPGRADE: None},
    )
    coord.api.error = ""  # no error text: the fallback wording is used

    with caplog.at_level("DEBUG", logger=coordinator_module.__name__):
        await coord.cleanup_upgrade_snapshots()

    assert _deleted(coord) == [_OLD_UPGRADE, _OLD_UPGRADE_2]
    assert [
        (r.levelno, r.getMessage(), r.exc_info) for r in _cleanup_records(caplog)
    ] == [
        (
            logging.WARNING,
            f"TrueNAS {coord.host} could not delete app upgrade snapshot "
            f"{_OLD_UPGRADE}: unknown error",
            None,
        ),
        (
            logging.INFO,
            f"TrueNAS {coord.host} deleted app upgrade snapshot "
            f"{_OLD_UPGRADE_2} (older than 14 day(s))",
            None,
        ),
    ]
    # A full run completed: the next one is a day away.
    _assert_waits_a_full_day(coord)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (14, 14),
        (14.0, 14),
        ("14", 14),
        (0, 0),
        (-5, 0),
        ("abc", 0),
        (None, 0),
        (float("inf"), 0),
        # int() would truncate a fractional value to an earlier cutoff.
        (1.5, 0),
        ("1.5", 0),
        (30.0, 30),
        (10**9, 365),
        # bool is an int subclass: a stray True must not mean "one day".
        (True, 0),
        (False, 0),
    ],
)
def test_snapshot_retention_days_is_forgiving(raw: object, expected: int) -> None:
    coord = _bare_coordinator()
    coord.config_entry.options = {CONF_SNAPSHOT_RETENTION_DAYS: raw}
    assert coord._snapshot_retention_days() == expected


async def test_async_update_data_runs_snapshot_cleanup_when_connected() -> None:
    coord = _bare_coordinator()
    coord.api = MagicMock()
    coord.api.connected = MagicMock(return_value=True)
    coord._async_ensure_connected = AsyncMock()
    coord.async_detect_orphaned_statistics = AsyncMock()
    coord._async_update_legacy_entry_issue = AsyncMock()
    coord._clear_stale_migration_rollback_issue = MagicMock()
    _stub_all_jobs(coord)
    coord.config_entry.options = {CONF_SNAPSHOT_RETENTION_DAYS: 7}
    coord.ds = {"system_info": {"hostname": "truenas"}}

    await coord._async_update_data()

    coord.cleanup_upgrade_snapshots.assert_awaited_once()
