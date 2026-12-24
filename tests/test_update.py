"""Unit tests for update.py."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _fakes import make_coordinator
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.truenas_ce.const import APP_UPDATE_LATE_WATCH_TIMEOUT
from custom_components.truenas_ce.update import (
    _JOB_OUTCOME_UNKNOWN,
    TrueNASAppUpdate,
    TrueNASUpdate,
    _app_release_notes,
    _http_url,
    _Restart,
    summarize_job_error,
)
from custom_components.truenas_ce.update_types import TrueNASUpdateEntityDescription

_SYSTEM_DESC = TrueNASUpdateEntityDescription(
    key="system_update", name=None, data_path="system_info", title="TrueNAS"
)
_APP_DESC = TrueNASUpdateEntityDescription(key="app_update", name=None, data_path="app")


@pytest.fixture(autouse=True)
def notifications():
    """Stub persistent notifications; the fake coordinator has no real hass."""
    with patch("custom_components.truenas_ce.update.persistent_notification") as notify:
        yield notify


def _make_system_update(data: dict | None = None) -> TrueNASUpdate:
    coordinator = make_coordinator(data={"system_info": {**data} if data else {}})
    return TrueNASUpdate(coordinator, _SYSTEM_DESC)


def _make_app_update(data: dict | None = None) -> TrueNASAppUpdate:
    coordinator = make_coordinator(data={"app": {"a1": (data or {})}})
    return TrueNASAppUpdate(coordinator, _APP_DESC, "a1")


def test_system_update_installed_and_latest_version() -> None:
    update = _make_system_update({"version": "25.10.4", "update_version": "25.10.5"})
    assert update.installed_version == "25.10.4"
    assert update.latest_version == "25.10.5"


def test_system_update_in_progress_and_percentage() -> None:
    update = _make_system_update({"update_state": "RUNNING", "update_progress": 42})
    assert update.in_progress is True
    assert update.update_percentage == 42


def test_system_update_not_running_has_no_percentage() -> None:
    update = _make_system_update({"update_state": "IDLE"})
    assert update.in_progress is False
    assert update.update_percentage is None


async def test_system_update_async_install_success() -> None:
    update = _make_system_update({})
    update.coordinator.supports_update_run.return_value = False
    update.coordinator.api.query.return_value = 555
    await update.async_install(version=None, backup=False)
    update.coordinator.api.query.assert_awaited_once_with(
        "update.update", {"reboot": True}
    )
    assert update._data["update_jobid"] == 555
    update.coordinator.async_refresh.assert_awaited_once()


async def test_system_update_async_install_uses_update_run_on_2510_plus() -> None:
    update = _make_system_update({})
    update.coordinator.supports_update_run.return_value = True
    update.coordinator.api.query.return_value = 555
    await update.async_install(version=None, backup=False)
    update.coordinator.api.query.assert_awaited_once_with(
        "update.run", {"reboot": True}
    )
    assert update._data["update_jobid"] == 555


async def test_system_update_async_install_failure_raises() -> None:
    update = _make_system_update({})
    update.coordinator.api.query.return_value = None
    update.coordinator.api.error = "job rejected"
    with pytest.raises(HomeAssistantError) as exc_info:
        await update.async_install(version=None, backup=False)
    assert exc_info.value.translation_key == "system_update_failed"
    assert exc_info.value.translation_placeholders == {
        "host": update.coordinator.host,
        "error": "job rejected",
    }


async def test_system_update_options_updated_is_noop() -> None:
    update = _make_system_update({})
    await update.options_updated()


def test_app_update_installed_version() -> None:
    update = _make_app_update({"version": "1.2.3"})
    assert update.installed_version == "1.2.3"


def test_app_update_latest_version_no_update_available() -> None:
    update = _make_app_update({"version": "1.2.3", "update_available": False})
    assert update.latest_version == "1.2.3"


def test_app_update_latest_version_unknown_catalog_shows_image_update() -> None:
    update = _make_app_update(
        {"version": "1.2.3", "update_available": True, "latest_version": "unknown"}
    )
    assert update.latest_version == "1.2.3 (image update)"


def test_app_update_latest_version_unknown_no_installed_shows_image_update() -> None:
    update = _make_app_update({"update_available": True, "latest_version": "unknown"})
    assert update.latest_version == "image update"


def test_app_update_latest_version_same_as_installed_shows_image_update() -> None:
    update = _make_app_update(
        {"version": "1.2.3", "update_available": True, "latest_version": "1.2.3"}
    )
    assert update.latest_version == "1.2.3 (image update)"


def test_app_update_latest_version_real_catalog_version() -> None:
    update = _make_app_update(
        {"version": "1.2.3", "update_available": True, "latest_version": "1.3.0"}
    )
    assert update.latest_version == "1.3.0"


def test_app_update_title_and_in_progress() -> None:
    update = _make_app_update({"name": "Plex", "update_jobid": 42})
    assert update.title == "Plex"
    assert update.in_progress is True


async def test_app_update_async_install_not_running_raises_validation_error() -> None:
    update = _make_app_update({"id": "a1"})
    update.coordinator.data["app"] = {"a1": {"state": "STOPPED"}}
    with pytest.raises(ServiceValidationError) as exc_info:
        await update.async_install(version=None, backup=False)
    assert exc_info.value.translation_key == "app_update_not_running"
    assert exc_info.value.translation_placeholders == {"app": "a1", "state": "STOPPED"}
    update.coordinator.api.query.assert_not_awaited()


async def test_app_update_async_install_success() -> None:
    update = _make_app_update({"id": "a1"})
    update.coordinator.data["app"] = {"a1": {"state": "RUNNING"}}
    update.coordinator.api.query.return_value = 99
    update.async_write_ha_state = MagicMock()
    update._async_track_upgrade_job = AsyncMock(return_value={"state": "SUCCESS"})
    await update.async_install(version=None, backup=False)
    update.coordinator.api.query.assert_awaited_once_with(
        "app.upgrade",
        [
            "a1",
            {
                "app_version": "latest",
                "snapshot_hostpaths": False,
            },
        ],
    )
    assert update._data["update_jobid"] == 99
    assert update._data["update_progress"] == 0
    update.async_write_ha_state.assert_called_once()
    update._async_track_upgrade_job.assert_awaited_once()
    update.coordinator.async_request_refresh.assert_awaited_once()


async def test_app_update_async_install_with_backup() -> None:
    update = _make_app_update({"id": "a1"})
    update.coordinator.data["app"] = {"a1": {"state": "RUNNING"}}
    update.coordinator.api.query.return_value = 99
    update.async_write_ha_state = MagicMock()
    update._async_track_upgrade_job = AsyncMock(return_value={"state": "SUCCESS"})
    await update.async_install(version=None, backup=True)
    update.coordinator.api.query.assert_awaited_once_with(
        "app.upgrade",
        [
            "a1",
            {
                "app_version": "latest",
                "snapshot_hostpaths": True,
            },
        ],
    )


async def test_app_update_async_install_failure_raises() -> None:
    update = _make_app_update({"id": "a1"})
    update.coordinator.data["app"] = {"a1": {"state": "RUNNING"}}
    update.coordinator.api.query.return_value = None
    update.coordinator.api.error = "upgrade failed"
    with pytest.raises(HomeAssistantError) as exc_info:
        await update.async_install(version=None, backup=False)
    assert exc_info.value.translation_key == "app_update_failed"
    assert exc_info.value.translation_placeholders == {
        "app": "a1",
        "host": update.coordinator.host,
        "error": "upgrade failed",
    }


async def test_app_update_async_install_matches_int_id_against_str_keyed_app_map() -> (
    None
):
    """The ``id`` field copied into entity data can still be int-typed (e.g.
    TrueNAS returns a numeric app id), while ``coordinator.data["app"]`` is
    str-keyed end to end -- the RUNNING-state lookup must convert, not miss."""
    update = _make_app_update({"id": 5})
    update.coordinator.data["app"] = {"5": {"state": "RUNNING"}}
    update.coordinator.api.query.return_value = 99
    update.async_write_ha_state = MagicMock()
    update._async_track_upgrade_job = AsyncMock(return_value={"state": "SUCCESS"})
    await update.async_install(version=None, backup=False)
    update.coordinator.api.query.assert_awaited_once_with(
        "app.upgrade",
        [
            5,
            {
                "app_version": "latest",
                "snapshot_hostpaths": False,
            },
        ],
    )


# ---------------------------
#   App update job progress tracking
# ---------------------------
def test_app_update_supports_progress_and_backup_features() -> None:
    from homeassistant.components.update import UpdateEntityFeature

    update = _make_app_update({})
    assert update.supported_features & UpdateEntityFeature.PROGRESS
    assert update.supported_features & UpdateEntityFeature.BACKUP


def test_app_update_percentage_while_running() -> None:
    update = _make_app_update({"update_jobid": 7, "update_progress": 55})
    assert update.in_progress is True
    assert update.update_percentage == 55


def test_app_update_percentage_none_when_idle() -> None:
    update = _make_app_update({"update_jobid": 0, "update_progress": 55})
    assert update.in_progress is False
    assert update.update_percentage is None


def _install_ready_update(job_states: list[dict]) -> TrueNASAppUpdate:
    """App update whose coordinator reports the given job snapshots in order."""
    update = _make_app_update({"id": "a1"})
    update.coordinator.data["app"] = {"a1": update._data}
    update._data["state"] = "RUNNING"
    update.coordinator.api.query.return_value = 99
    update.async_write_ha_state = MagicMock()

    snapshots = iter(job_states)

    async def _refresh(uid: str) -> dict | None:
        assert uid == "a1"
        job = next(snapshots)
        if job is None:
            # Coordinator could not find the job any more and stopped tracking.
            update._data["update_jobid"] = 0
            return None
        update._data["update_state"] = job["state"]
        update._data["update_progress"] = job.get("progress", {}).get("percent", 0)
        if job["state"] not in ("RUNNING", "WAITING"):
            update._data["update_ended_jobid"] = 99
            update._data["update_jobid"] = 0
        return job

    update.coordinator.async_refresh_app_update_job = AsyncMock(side_effect=_refresh)
    return update


async def test_app_update_async_install_tracks_job_with_int_id_converted_to_str() -> (
    None
):
    """``async_refresh_app_update_job`` takes a str uid (matching the str-keyed
    ``self.ds["app"]``); the entity must convert its raw ``id`` field before
    calling it, even when that field is still int-typed at the API level."""
    update = _make_app_update({"id": 5})
    update.coordinator.data["app"] = {"5": update._data}
    update._data["state"] = "RUNNING"
    update.coordinator.api.query.return_value = 99
    update.async_write_ha_state = MagicMock()
    update.coordinator.async_refresh_app_update_job = AsyncMock(
        return_value={"state": "SUCCESS", "progress": {"percent": 100}}
    )
    with patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()):
        await update.async_install(version=None, backup=False)

    update.coordinator.async_refresh_app_update_job.assert_awaited_once_with("5")


async def test_app_update_async_install_tracks_job_until_success() -> None:
    update = _install_ready_update(
        [
            {"state": "RUNNING", "progress": {"percent": 10}},
            {"state": "RUNNING", "progress": {"percent": 80}},
            {"state": "SUCCESS", "progress": {"percent": 100}},
        ]
    )
    with patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()):
        await update.async_install(version=None, backup=False)

    update.coordinator.api.query.assert_awaited_once_with(
        "app.upgrade",
        [
            "a1",
            {
                "app_version": "latest",
                "snapshot_hostpaths": False,
            },
        ],
    )
    assert update.coordinator.async_refresh_app_update_job.await_count == 3
    # State is pushed after job start and after every job poll.
    assert update.async_write_ha_state.call_count >= 4
    assert update._data["update_jobid"] == 0
    assert update.in_progress is False
    update.coordinator.async_request_refresh.assert_awaited()


async def test_app_update_async_install_keeps_polling_while_waiting() -> None:
    update = _install_ready_update(
        [
            {"state": "WAITING", "progress": {"percent": 0}},
            {"state": "RUNNING", "progress": {"percent": 50}},
            {"state": "SUCCESS", "progress": {"percent": 100}},
        ]
    )
    with patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()):
        await update.async_install(version=None, backup=False)

    assert update.coordinator.async_refresh_app_update_job.await_count == 3
    assert update.in_progress is False


async def test_app_update_async_install_gives_up_after_timeout() -> None:
    # Job never leaves RUNNING; monotonic() jumps past the deadline on the
    # third poll (first call sets the deadline, then one call per poll).
    update = _install_ready_update(
        [{"state": "RUNNING", "progress": {"percent": 10}}] * 3
    )
    create_task = _capture_background_task(update)
    with (
        patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()),
        patch("custom_components.truenas_ce.update.APP_UPDATE_JOB_TIMEOUT", 100),
        patch(
            "custom_components.truenas_ce.update.monotonic",
            side_effect=[0, 50, 99, 100],
        ),
    ):
        await update.async_install(version=None, backup=False)

    assert update.coordinator.async_refresh_app_update_job.await_count == 3
    # Job is left for the coordinator poll to track: still marked in progress.
    assert update._data["update_jobid"] == 99
    assert update.in_progress is True
    assert update.async_write_ha_state.call_count == 4
    update.coordinator.async_request_refresh.assert_awaited_once()
    # A background watch takes over so a late outcome is still reported.
    create_task.assert_called_once()
    create_task.call_args.args[1].close()


def _capture_background_task(update: TrueNASAppUpdate) -> MagicMock:
    """Stub the config entry's background-task hook (fake entry lacks it)."""
    create_task = MagicMock()
    update.coordinator.config_entry.async_create_background_task = create_task
    return create_task


async def _run_late_watch(update: TrueNASAppUpdate, final_state: str) -> None:
    """Run the late-upgrade watch while the coordinator finishes the job."""
    update._data["update_jobid"] = 99
    listeners: list = []
    unsubscribe = MagicMock()

    def _add_listener(listener) -> MagicMock:
        listeners.append(listener)
        return unsubscribe

    update.coordinator.async_add_listener = _add_listener
    watch = asyncio.create_task(update._async_watch_late_upgrade(99))
    await asyncio.sleep(0)
    assert not watch.done()  # still waiting while the job runs

    # A later coordinator poll sees the job end and stops tracking it.
    update._data["update_state"] = final_state
    update._data["update_ended_jobid"] = 99
    update._data["update_jobid"] = 0
    for listener in listeners:
        listener()
    await watch
    unsubscribe.assert_called_once()


async def test_app_update_async_install_raises_when_job_fails() -> None:
    update = _install_ready_update(
        [
            {"state": "RUNNING", "progress": {"percent": 10}},
            {"state": "FAILED", "error": "image pull failed"},
        ]
    )
    with (
        patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()),
        pytest.raises(HomeAssistantError) as exc_info,
    ):
        await update.async_install(version=None, backup=False)

    assert exc_info.value.translation_key == "app_update_job_failed"
    assert exc_info.value.translation_placeholders == {
        "app": "a1",
        "host": update.coordinator.host,
        "error": "image pull failed",
    }
    assert update._data["update_jobid"] == 0


_MIGRATION_ERROR = (
    "[EFAULT] Failed to execute 'remove_deprecated_volumes' migration: "
    "Traceback (most recent call last):\n"
    '  File "/mnt/.ix-apps/app_configs/code-server/versions/1.1.40/migrations/'
    'remove_deprecated_volumes", line 10, in migrate\n'
    "    raise Exception(\n"
    "Exception: The deprecated storages have been removed. Before upgrading: "
    "edit the application.\n"
)
_MIGRATION_REASON = (
    "[EFAULT] Failed to execute 'remove_deprecated_volumes' migration: "
    "The deprecated storages have been removed. Before upgrading: "
    "edit the application."
)


def test_summarize_job_error_extracts_traceback_reason() -> None:
    assert summarize_job_error(_MIGRATION_ERROR) == _MIGRATION_REASON


def test_summarize_job_error_joins_multiline_exception_message() -> None:
    error = (
        "Traceback (most recent call last):\n"
        '  File "x", line 1\n'
        "middlewared.service_exception.CallError: first line\n"
        "second line\n"
    )
    assert summarize_job_error(error) == "first line second line"


def test_summarize_job_error_passes_plain_errors_through() -> None:
    assert summarize_job_error("  image pull failed \n") == "image pull failed"
    assert summarize_job_error(None) == ""


def test_summarize_job_error_without_exception_line_uses_last_line() -> None:
    error = "Job failed: Traceback (most recent call last):\n  weird tail\n"
    assert summarize_job_error(error) == "Job failed: weird tail"


def test_summarize_job_error_ignores_non_exception_colon_lines() -> None:
    error = (
        "Traceback (most recent call last):\n"
        "ValueError: real reason\n"
        "note: File x, SomeError: not an exception line\n"
    )
    assert summarize_job_error(error) == (
        "real reason note: File x, SomeError: not an exception line"
    )


_FAILED_JOB = {"state": "FAILED", "error": _MIGRATION_ERROR}


def _failing_update(
    instance: object,
    start_result: object = 7,
    job_snapshots: list | None = None,
    start_job: dict | None = None,
) -> TrueNASAppUpdate:
    """App update whose upgrade job fails with the migration traceback."""
    update = _install_ready_update(job_snapshots or [_FAILED_JOB])
    update._data.update({"name": "code-server", "latest_version": "1.1.40"})

    async def _query(method: str, params: list | None = None) -> object:
        if method == "core.get_jobs" and params[0][0][2] != 99:
            return [start_job or {"id": 7, "state": "SUCCESS"}]
        return {
            "app.upgrade": 99,
            "app.get_instance": instance,
            "app.start": start_result,
            "core.get_jobs": [_FAILED_JOB],
        }[method]

    update.coordinator.api.query = AsyncMock(side_effect=_query)
    return update


async def _install_expecting_failure(update: TrueNASAppUpdate) -> HomeAssistantError:
    with (
        patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()),
        pytest.raises(HomeAssistantError) as exc_info,
    ):
        await update.async_install(version=None, backup=False)
    return exc_info.value


async def test_failed_upgrade_restarts_stopped_app_and_notifies(
    notifications: MagicMock,
) -> None:
    update = _failing_update({"state": "STOPPED"})
    err = await _install_expecting_failure(update)

    assert err.translation_key == "app_update_job_failed"
    assert err.translation_placeholders["error"] == _MIGRATION_REASON
    update.coordinator.api.query.assert_any_await("app.start", ["a1"])
    notifications.async_create.assert_called_once()
    args, kwargs = notifications.async_create.call_args
    message = args[1]
    assert _MIGRATION_REASON in message
    assert "Traceback" not in message
    assert "1.1.40" in message
    assert "has been started again" in message
    assert kwargs["title"] == "TrueNAS app update failed: code-server"
    assert kwargs["notification_id"] == "truenas_ce_app_update_failed_TrueNAS_a1"


async def test_failed_upgrade_does_not_restart_running_app(
    notifications: MagicMock,
) -> None:
    update = _failing_update({"state": "RUNNING"})
    await _install_expecting_failure(update)

    methods = [c.args[0] for c in update.coordinator.api.query.await_args_list]
    assert "app.start" not in methods
    assert "still running" in notifications.async_create.call_args.args[1]


async def test_failed_upgrade_reports_failed_restart(
    notifications: MagicMock,
) -> None:
    update = _failing_update({"state": "STOPPED"}, start_result=None)
    update.coordinator.api.error = "start refused"
    await _install_expecting_failure(update)

    assert "start it manually" in notifications.async_create.call_args.args[1]


async def test_failed_upgrade_leaves_transitioning_app_alone(
    notifications: MagicMock,
) -> None:
    update = _failing_update({"state": "DEPLOYING"})
    await _install_expecting_failure(update)

    methods = [c.args[0] for c in update.coordinator.api.query.await_args_list]
    assert "app.start" not in methods
    assert "currently DEPLOYING" in notifications.async_create.call_args.args[1]


async def test_failed_upgrade_seen_first_by_coordinator_is_not_lost(
    notifications: MagicMock,
) -> None:
    """The coordinator's poll/push pass can observe the final job state first
    and clear ``update_jobid``; the entity must still fetch the outcome."""
    update = _failing_update({"state": "STOPPED"}, job_snapshots=[None])
    err = await _install_expecting_failure(update)

    assert err.translation_placeholders["error"] == _MIGRATION_REASON
    update.coordinator.api.query.assert_any_await(
        "core.get_jobs", params=[[["id", "=", 99]]]
    )
    update.coordinator.api.query.assert_any_await("app.start", ["a1"])
    notifications.async_create.assert_called_once()


async def test_failed_upgrade_with_unknown_app_state_skips_restart(
    notifications: MagicMock,
) -> None:
    update = _failing_update(None)
    await _install_expecting_failure(update)

    methods = [c.args[0] for c in update.coordinator.api.query.await_args_list]
    assert "app.start" not in methods
    assert "could not be determined" in notifications.async_create.call_args.args[1]


async def test_successful_upgrade_dismisses_previous_failure_notification(
    notifications: MagicMock,
) -> None:
    update = _install_ready_update([{"state": "SUCCESS"}])
    with patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()):
        await update.async_install(version=None, backup=False)

    notifications.async_dismiss.assert_called_once_with(
        update.hass, "truenas_ce_app_update_failed_TrueNAS_a1"
    )
    notifications.async_create.assert_not_called()


async def test_app_update_vanished_job_reports_unknown_outcome(
    notifications: MagicMock,
) -> None:
    """A job TrueNAS no longer reports must not be treated as a success."""
    update = _install_ready_update([{"state": "RUNNING"}, None])
    update.coordinator.api.query = AsyncMock(
        side_effect=lambda method, params=None: {
            "app.upgrade": 99,
            "core.get_jobs": [],
            "app.get_instance": {"state": "STOPPED"},
            "app.start": 7,
        }[method]
    )
    err = await _install_expecting_failure(update)

    assert update.coordinator.async_refresh_app_update_job.await_count == 2
    assert update._data["update_jobid"] == 0
    assert update.in_progress is False
    assert err.translation_key == "app_update_job_failed"
    assert "outcome is unknown" in err.translation_placeholders["error"]
    # No evidence the upgrade failed: the app's state is never touched.
    methods = [c.args[0] for c in update.coordinator.api.query.await_args_list]
    assert "app.get_instance" not in methods
    assert "app.start" not in methods
    message = notifications.async_create.call_args.args[1]
    assert "outcome is unknown" in message
    assert "left untouched" in message
    assert "has an unknown outcome" in message
    assert "Reason reported by TrueNAS" not in message
    title = notifications.async_create.call_args.kwargs["title"]
    assert title == "TrueNAS app update outcome unknown: a1"


def _coordinator_finished_update(recorded_state: str) -> TrueNASAppUpdate:
    """Coordinator saw the terminal state first; the direct lookup then fails."""
    update = _install_ready_update([])

    async def _refresh(uid: str) -> None:
        update._data["update_state"] = recorded_state
        update._data["update_ended_jobid"] = 99
        update._data["update_jobid"] = 0

    update.coordinator.async_refresh_app_update_job = AsyncMock(side_effect=_refresh)
    update.coordinator.api.query = AsyncMock(
        side_effect=lambda method, params=None: {
            "app.upgrade": 99,
            "core.get_jobs": None,
            "app.get_instance": {"state": "RUNNING"},
        }[method]
    )
    return update


async def test_untracked_job_lookup_error_keeps_recorded_success(
    notifications: MagicMock,
) -> None:
    """A transient lookup error must not turn a successful upgrade into a failure."""
    update = _coordinator_finished_update("SUCCESS")
    with patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()):
        await update.async_install(version=None, backup=False)

    notifications.async_create.assert_not_called()
    notifications.async_dismiss.assert_called_once()


async def test_untracked_job_lookup_error_keeps_recorded_failure(
    notifications: MagicMock,
) -> None:
    update = _coordinator_finished_update("FAILED")
    err = await _install_expecting_failure(update)

    assert err.translation_placeholders["error"] == "FAILED"
    assert "Reason reported by TrueNAS" in notifications.async_create.call_args.args[1]


async def test_late_upgrade_failure_is_reported_after_timeout(
    notifications: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """A job that fails after the install call gave up must still be handled."""
    update = _failing_update({"state": "STOPPED"})
    await _run_late_watch(update, "FAILED")

    host = update.coordinator.host
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.WARNING,
            f"App a1 on {host} is STOPPED after its upgrade failed; starting it again",
        ),
        (
            logging.WARNING,
            f"Upgrade job 99 for app a1 on {host} failed while it was watched in "
            "the background; the user was notified",
        ),
    ]

    update.coordinator.api.query.assert_any_await(
        "core.get_jobs", params=[[["id", "=", 99]]]
    )
    update.coordinator.api.query.assert_any_await("app.start", ["a1"])
    message = notifications.async_create.call_args.args[1]
    assert _MIGRATION_REASON in message
    assert "has been started again" in message


async def test_late_upgrade_success_dismisses_failure_notification(
    notifications: MagicMock,
) -> None:
    update = _install_ready_update([])
    update.coordinator.api.query = AsyncMock(
        return_value=[{"state": "SUCCESS", "id": 99}]
    )
    await _run_late_watch(update, "SUCCESS")

    notifications.async_create.assert_not_called()
    notifications.async_dismiss.assert_called_once_with(
        update.hass, "truenas_ce_app_update_failed_TrueNAS_a1"
    )


async def test_late_watch_stops_quietly_when_app_disappears(
    notifications: MagicMock,
) -> None:
    """An app removed mid-upgrade must not produce a bogus failure report."""
    update = _failing_update({"state": "STOPPED"})
    update._data["update_jobid"] = 99
    listeners: list = []
    update.coordinator.async_add_listener = lambda listener: (
        listeners.append(listener) or MagicMock()
    )
    watch = asyncio.create_task(update._async_watch_late_upgrade(99))
    await asyncio.sleep(0)

    update.coordinator.data["app"] = {}
    for listener in listeners:
        listener()
    await watch

    update.coordinator.api.query.assert_not_awaited()
    notifications.async_create.assert_not_called()


async def test_late_watch_does_not_report_a_still_running_job(
    notifications: MagicMock,
) -> None:
    update = _install_ready_update([])
    update.coordinator.api.query = AsyncMock(return_value=[{"state": "RUNNING"}])
    await _run_late_watch(update, "unknown")

    methods = [c.args[0] for c in update.coordinator.api.query.await_args_list]
    assert "app.start" not in methods
    notifications.async_create.assert_not_called()
    notifications.async_dismiss.assert_not_called()


async def _watch_replaced_job(update: TrueNASAppUpdate) -> None:
    """Watch job 99 while the coordinator already tracks a newer job 100."""
    update._data["update_jobid"] = 100
    update.coordinator.async_add_listener = MagicMock(return_value=MagicMock())
    # Never waits: the watched job is no longer the tracked one.
    await asyncio.wait_for(update._async_watch_late_upgrade(99), timeout=1)


async def test_late_watch_reports_its_job_when_a_newer_one_is_tracked(
    notifications: MagicMock,
) -> None:
    """A newer upgrade must not keep the watch of the ended job waiting."""
    update = _install_ready_update([])
    update.coordinator.api.query = AsyncMock(
        return_value=[{"state": "SUCCESS", "id": 99}]
    )

    await _watch_replaced_job(update)

    update.coordinator.api.query.assert_awaited_once_with(
        "core.get_jobs", params=[[["id", "=", 99]]]
    )
    notifications.async_dismiss.assert_called_once_with(
        update.hass, "truenas_ce_app_update_failed_TrueNAS_a1"
    )


async def test_replaced_failed_upgrade_does_not_restart_the_app(
    notifications: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed job replaced by a newer upgrade never restarts the app."""
    update = _failing_update({"state": "STOPPED"})
    restart = AsyncMock()
    update._async_restart_after_failed_upgrade = restart
    caplog.set_level(logging.DEBUG, logger="custom_components.truenas_ce")

    await _watch_replaced_job(update)

    restart.assert_not_awaited()
    message = notifications.async_create.call_args.args[1]
    assert message == (
        "The update of app **code-server** to version 1.1.40 on "
        f"{update.coordinator.host} failed.\n\n"
        f"**Reason reported by TrueNAS:**\n{_MIGRATION_REASON}\n\n"
        "A newer update of the app was started meanwhile, so the app was left "
        "untouched."
    )
    host = update.coordinator.host
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.DEBUG,
            f"Upgrade job 99 for app a1 on {host} was replaced by newer job 100",
        ),
        (
            logging.WARNING,
            f"Upgrade job 99 for app a1 on {host} failed while it was watched in "
            "the background; the user was notified",
        ),
    ]


async def _watch_job_after_newer_ended(update: TrueNASAppUpdate) -> None:
    """Watch job 99 after a newer job 100 already ended and was reported."""
    update._data.update({"update_jobid": 0, "update_ended_jobid": 100})
    update.coordinator.async_add_listener = MagicMock(return_value=MagicMock())
    await asyncio.wait_for(update._async_watch_late_upgrade(99), timeout=1)


async def test_late_failure_keeps_notification_of_newer_ended_job(
    notifications: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """An older job ending late never replaces the newer job's report."""
    update = _failing_update({"state": "STOPPED"})
    restart = AsyncMock()
    update._async_restart_after_failed_upgrade = restart

    await _watch_job_after_newer_ended(update)

    restart.assert_not_awaited()
    notifications.async_create.assert_not_called()
    notifications.async_dismiss.assert_not_called()
    host = update.coordinator.host
    assert [(r.levelno, r.getMessage(), r.exc_info) for r in caplog.records] == [
        (
            logging.WARNING,
            f"Upgrade job 99 for app a1 on {host} ended with FAILED after newer "
            "job 100; its outcome is only logged",
            None,
        ),
    ]


@pytest.mark.parametrize("ended", [0, 50, 99, None, "100"])
async def test_late_failure_is_reported_unless_a_newer_job_ended(
    notifications: MagicMock, ended: object
) -> None:
    """Only a newer ended job keeps an older job's failure out of the report."""
    update = _failing_update({"state": "RUNNING"})
    update._data.update({"update_jobid": 0, "update_ended_jobid": ended})
    update.coordinator.async_add_listener = MagicMock(return_value=MagicMock())

    await asyncio.wait_for(update._async_watch_late_upgrade(99), timeout=1)

    message = notifications.async_create.call_args.args[1]
    assert _MIGRATION_REASON in message


async def test_late_success_keeps_notification_of_newer_ended_job(
    notifications: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    update = _install_ready_update([])
    update.coordinator.api.query = AsyncMock(
        return_value=[{"state": "SUCCESS", "id": 99}]
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.truenas_ce")

    await _watch_job_after_newer_ended(update)

    notifications.async_create.assert_not_called()
    notifications.async_dismiss.assert_not_called()
    host = update.coordinator.host
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.DEBUG,
            f"Upgrade job 99 for app a1 on {host} ended with SUCCESS after newer "
            "job 100; its outcome is only logged",
        ),
    ]


async def test_replaced_job_lookup_failure_ignores_newer_job_state() -> None:
    """The recorded state of a newer job is never taken as the old outcome."""
    update = _install_ready_update([])
    update.coordinator.api.query = AsyncMock(return_value=None)
    update._data.update({"update_jobid": 100, "update_state": "FAILED"})

    assert await update._async_resolve_untracked_job(99) is _JOB_OUTCOME_UNKNOWN


async def test_lookup_failure_ignores_state_of_a_newer_ended_job() -> None:
    """A newer job that already ended does not lend its state to the old one."""
    update = _install_ready_update([])
    update.coordinator.api.query = AsyncMock(return_value=None)
    update._data.update(
        {"update_jobid": 0, "update_ended_jobid": 100, "update_state": "SUCCESS"}
    )

    assert await update._async_resolve_untracked_job(99) is _JOB_OUTCOME_UNKNOWN


def _adopted_update(job_id: int) -> tuple[TrueNASAppUpdate, MagicMock, AsyncMock]:
    """App update whose coordinator adopted ``job_id`` after an HA restart."""
    update = _install_ready_update([])
    update._data.update({"update_jobid": job_id, "update_adopted_jobid": job_id})
    create_task = _capture_background_task(update)
    watch = AsyncMock()
    update._async_watch_late_upgrade = watch
    return update, create_task, watch


async def test_added_entity_watches_upgrade_adopted_after_restart() -> None:
    """A job the coordinator re-adopted after setup is watched without restart."""
    update, create_task, watch = _adopted_update(42)
    with patch(
        "custom_components.truenas_ce.update.TrueNASEntity.async_added_to_hass",
        AsyncMock(),
    ):
        await update.async_added_to_hass()

    create_task.assert_called_once()
    watch.assert_called_once_with(42, restart=False)
    create_task.call_args.args[1].close()
    # The marker is consumed, so a re-added entity does not watch it again.
    assert update._data["update_adopted_jobid"] == 0
    assert update._data["update_jobid"] == 42


async def test_upgrade_adopted_on_a_later_poll_is_watched_once() -> None:
    """Adoption retried on a later poll still gets a watch, exactly once."""
    update, create_task, watch = _adopted_update(42)
    update.async_write_ha_state = MagicMock()
    with patch(
        "custom_components.truenas_ce.update.TrueNASEntity._handle_coordinator_update"
    ):
        update._handle_coordinator_update()
        update._handle_coordinator_update()

    create_task.assert_called_once()
    watch.assert_called_once_with(42, restart=False)
    create_task.call_args.args[1].close()


def _install_adopting_job(adopted_jobid: int) -> tuple[TrueNASAppUpdate, AsyncMock]:
    """Install of job 99 during which a poll adopts ``adopted_jobid``."""
    update = _install_ready_update([{"state": "SUCCESS"}])
    _capture_background_task(update)
    watch = AsyncMock()
    update._async_watch_late_upgrade = watch

    async def _upgrade(method: str, params: object = None) -> int:
        assert method == "app.upgrade"
        update._data["update_adopted_jobid"] = adopted_jobid
        with patch(
            "custom_components.truenas_ce.update.TrueNASEntity."
            "_handle_coordinator_update"
        ):
            update._handle_coordinator_update()
        watch.assert_not_called()  # the install flow owns the app meanwhile
        return 99

    update.coordinator.api.query = AsyncMock(side_effect=_upgrade)
    return update, watch


async def test_failed_install_start_still_watches_job_adopted_meanwhile() -> None:
    """An install that cannot start releases the app for the adopted job."""
    update, watch = _install_adopting_job(42)
    upgrade = update.coordinator.api.query.side_effect

    async def _upgrade_fails(method: str, params: object = None) -> None:
        await upgrade(method, params)

    update.coordinator.api.query.side_effect = _upgrade_fails

    with pytest.raises(HomeAssistantError) as err:
        await update.async_install(version=None, backup=False)

    assert err.value.translation_key == "app_update_failed"
    assert update._installs_in_flight == 0
    watch.assert_called_once_with(42, restart=False)
    update.coordinator.config_entry.async_create_background_task.call_args.args[
        1
    ].close()


async def test_install_keeps_its_own_job_when_a_poll_adopts_it(
    notifications: MagicMock,
) -> None:
    """A poll adopting the job of a running install starts no second watch."""
    update, watch = _install_adopting_job(99)

    await update.async_install(version=None, backup=False)

    watch.assert_not_called()
    assert update._data["update_adopted_jobid"] == 0
    assert update._installs_in_flight == 0
    notifications.async_dismiss.assert_called_once()


async def test_install_watches_other_job_adopted_meanwhile_afterwards() -> None:
    """Another upgrade adopted during an install is watched once it is done."""
    update, watch = _install_adopting_job(42)

    await update.async_install(version=None, backup=False)

    watch.assert_called_once_with(42, restart=False)
    assert update._data["update_adopted_jobid"] == 0
    update.coordinator.config_entry.async_create_background_task.call_args.args[
        1
    ].close()


async def test_entity_without_adopted_upgrade_starts_no_watch() -> None:
    """An install started from HA (no adoption marker) gets no extra watch."""
    update = _install_ready_update([])
    update._data["update_jobid"] = 99
    create_task = _capture_background_task(update)
    with patch(
        "custom_components.truenas_ce.update.TrueNASEntity.async_added_to_hass",
        AsyncMock(),
    ):
        await update.async_added_to_hass()

    create_task.assert_not_called()


async def test_adopted_upgrade_failure_is_reported_without_restart(
    notifications: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    update = _failing_update({"state": "STOPPED"})
    restart = AsyncMock()
    update._async_restart_after_failed_upgrade = restart
    listeners: list = []
    update.coordinator.async_add_listener = lambda listener: (
        listeners.append(listener) or MagicMock()
    )
    update._data["update_jobid"] = 99
    watch = asyncio.create_task(update._async_watch_late_upgrade(99, restart=False))
    await asyncio.sleep(0)
    update._data["update_state"] = "FAILED"
    update._data["update_ended_jobid"] = 99
    update._data["update_jobid"] = 0
    for listener in listeners:
        listener()
    await watch

    restart.assert_not_awaited()
    methods = [c.args[0] for c in update.coordinator.api.query.await_args_list]
    assert methods == ["core.get_jobs"]
    message = notifications.async_create.call_args.args[1]
    assert message == (
        "The update of app **code-server** to version 1.1.40 on "
        f"{update.coordinator.host} failed.\n\n"
        f"**Reason reported by TrueNAS:**\n{_MIGRATION_REASON}\n\n"
        "The update was already running when Home Assistant started, so its "
        "state before the update is unknown and the app was left untouched; "
        "please check it in TrueNAS."
    )
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.WARNING,
            f"Upgrade job 99 for app a1 on {update.coordinator.host} failed while "
            "it was watched in the background; the user was notified",
        )
    ]


async def test_late_watch_gives_up_after_timeout(
    notifications: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """The background watch is bounded; the coordinator keeps logging."""
    update = _failing_update({"state": "STOPPED"})
    update._data["update_jobid"] = 99
    unsubscribe = MagicMock()
    update.coordinator.async_add_listener = MagicMock(return_value=unsubscribe)
    with patch(
        "custom_components.truenas_ce.update.APP_UPDATE_LATE_WATCH_TIMEOUT", 0.01
    ):
        await update._async_watch_late_upgrade(99)

    unsubscribe.assert_called_once()
    update.coordinator.api.query.assert_not_awaited()
    notifications.async_create.assert_not_called()
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.WARNING,
            f"Upgrade job 99 for app a1 on {update.coordinator.host} is still "
            "running after 0.01 s; no longer watching it, so a late failure is "
            "only logged and the app is not restarted",
        )
    ]


# ---------------------------
#   release url and release notes (#258)
# ---------------------------
def test_app_update_supports_release_notes_feature() -> None:
    from homeassistant.components.update import UpdateEntityFeature

    update = _make_app_update({})
    assert update.supported_features & UpdateEntityFeature.RELEASE_NOTES


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://github.com/x/y/releases", "https://github.com/x/y/releases"),
        (" http://example.org/log ", "http://example.org/log"),
        ("unknown", None),
        ("", None),
        (None, None),
        (42, None),
        ("javascript:alert(1)", None),
        ("ftp://example.org/log", None),
        ("https://", None),
        ("http://[::1", None),
        ("HTTPS://example.org/log", "HTTPS://example.org/log"),
        ("//example.org/log", None),
        ("example.org/log", None),
        # A netloc without a usable host or with a broken port is no link.
        ("http://:80/log", None),
        ("https://user@/log", None),
        ("http://example.org:abc/log", None),
        ("http://example.org:99999/log", None),
        ("http://example.org:8080/log", "http://example.org:8080/log"),
        ("http://example.org:65535/log", "http://example.org:65535/log"),
        ("http://example.org:65536/log", None),
        ("http://[::1]:8080/log", "http://[::1]:8080/log"),
        ("http://[::1]:abc/log", None),
        ("http://user:pw@example.org/log", None),
        ("http://user@example.org/log", None),
        ("http://@example.org/log", None),
        # The host must be an IP address or a syntactically valid DNS name.
        ("http://exa mple.org/log", None),
        ("http://a..b/log", None),
        ("http://-bad.example.org/log", None),
        ("http://bad-.example.org/log", None),
        ("http://exa%6Dple.org/log", None),
        (f"http://{'a' * 64}.org/log", None),
        (f"http://{'a.' * 130}org/log", None),
        ("http://192.168.1.10:8080/log", "http://192.168.1.10:8080/log"),
        ("http://my_host.local/log", "http://my_host.local/log"),
        ("http://example.org./log", "http://example.org./log"),
        (f"http://{'a' * 63}.org/log", f"http://{'a' * 63}.org/log"),
        (
            f"http://{'a' * 63}.{'a' * 63}.{'a' * 63}.{'a' * 61}/log",
            f"http://{'a' * 63}.{'a' * 63}.{'a' * 63}.{'a' * 61}/log",
        ),
        (f"http://{'a' * 63}.{'a' * 63}.{'a' * 63}.{'a' * 62}/log", None),
        ("http://localhost:8080/log", "http://localhost:8080/log"),
        ("http://nas/log", "http://nas/log"),
        ("http://[2001:db8::1]/log", "http://[2001:db8::1]/log"),
        ("http://[zz::1]/log", None),
        ("http://xn--bcher-kva.example/log", "http://xn--bcher-kva.example/log"),
        ("http://bücher.example/log", "http://bücher.example/log"),
        ("http://.example.org/log", None),
        ("http://999.999.999.999/log", None),
        ("http://1.2.3/log", None),
    ],
)
def test_http_url_accepts_only_web_links(value: object, expected: str | None) -> None:
    assert _http_url(value) == expected


def test_app_update_release_url_uses_catalog_changelog_link() -> None:
    update = _make_app_update({"changelog_url": "https://github.com/x/y/releases"})
    assert update.release_url == "https://github.com/x/y/releases"


@pytest.mark.parametrize("value", ["unknown", None, "javascript:alert(1)"])
def test_app_update_release_url_none_without_web_link(value: object) -> None:
    update = _make_app_update({"changelog_url": value})
    assert update.release_url is None


def test_app_release_notes_show_versions_and_changelog() -> None:
    summary = {
        "upgrade_human_version": "10.6.109_2.1.26",
        "latest_human_version": "10.6.110_2.1.27",
        "changelog": "  ## Fixes\n- a bug  ",
    }
    # The install action upgrades to "latest", so that is the version shown.
    assert _app_release_notes("10.6.109_2.1.24", summary) == (
        "`10.6.109_2.1.24` → `10.6.110_2.1.27`\n\n## Fixes\n- a bug"
    )


def test_app_release_notes_use_upgrade_human_version_without_latest() -> None:
    summary = {"upgrade_human_version": "2.0_1.1", "changelog": None}
    assert _app_release_notes("1.0_1.0", summary) == "`1.0_1.0` → `2.0_1.1`"


def test_app_release_notes_changelog_only_without_installed_version() -> None:
    summary = {"upgrade_human_version": "2.0_1.1", "changelog": "notes"}
    assert _app_release_notes("unknown", summary) == "notes"
    assert _app_release_notes(None, summary) == "notes"


@pytest.mark.parametrize(
    ("installed", "summary", "expected"),
    [
        # Blank latest version falls back to the upgrade one.
        (
            "1.0",
            {"latest_human_version": " ", "upgrade_human_version": "2.0"},
            "`1.0` → `2.0`",
        ),
        # A target that is not a string is ignored, not rendered.
        ("1.0", {"latest_human_version": 5}, None),
        (
            "1.0",
            {"latest_human_version": 5, "upgrade_human_version": "2.0"},
            "`1.0` → `2.0`",
        ),
        # TrueNAS' "unknown" placeholder is never shown as the target ...
        ("1.0", {"latest_human_version": "unknown"}, None),
        ("1.0", {"upgrade_human_version": "unknown", "changelog": "notes"}, "notes"),
        (
            "1.0",
            {"latest_human_version": "  ", "upgrade_human_version": "unknown"},
            None,
        ),
        (
            "1.0",
            {
                "latest_human_version": "unknown",
                "upgrade_human_version": "unknown",
                "changelog": "notes",
            },
            "notes",
        ),
        # A real version is stripped before it is shown.
        ("1.0", {"latest_human_version": " 2.0 "}, "`1.0` → `2.0`"),
        # ... and does not hide a real version in the other field.
        (
            "1.0",
            {"latest_human_version": "unknown", "upgrade_human_version": "2.0"},
            "`1.0` → `2.0`",
        ),
        # No installed version: only the changelog is left.
        ("", {"upgrade_human_version": "2.0"}, None),
        ("unknown", {"changelog": "notes"}, "notes"),
        # Blank changelog leaves just the version line.
        (
            "1.0",
            {"upgrade_human_version": "2.0", "changelog": "  "},
            "`1.0` → `2.0`",
        ),
    ],
)
def test_app_release_notes_edge_cases(
    installed: object, summary: dict[str, object], expected: str | None
) -> None:
    assert _app_release_notes(installed, summary) == expected


@pytest.mark.parametrize(
    "summary",
    [None, [], "x", {}, {"changelog": "  "}, {"changelog": 5}],
)
def test_app_release_notes_none_without_usable_data(summary: object) -> None:
    assert _app_release_notes("unknown", summary) is None


_UPDATE_LOGGER = "custom_components.truenas_ce.update"


def _update_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Records of the update module only (other loggers add order-dependent noise)."""
    return [r for r in caplog.records if r.name == _UPDATE_LOGGER]


@pytest.mark.parametrize("changelog", [5, ["a"], {"x": 1}])
def test_app_release_notes_log_non_string_changelog(
    changelog: object, caplog: pytest.LogCaptureFixture
) -> None:
    summary = {"upgrade_human_version": "2.0", "changelog": changelog}
    with caplog.at_level(logging.DEBUG, logger=_UPDATE_LOGGER):
        assert _app_release_notes("1.0", summary) == "`1.0` → `2.0`"
    assert [
        (r.levelno, r.getMessage()) for r in caplog.records if r.name == _UPDATE_LOGGER
    ] == [
        (
            logging.DEBUG,
            "Ignoring app upgrade changelog of unexpected type "
            f"{type(changelog).__name__}",
        )
    ]


@pytest.mark.parametrize("changelog", [None, "", "  ", "text"])
def test_app_release_notes_no_log_for_missing_or_string_changelog(
    changelog: object, caplog: pytest.LogCaptureFixture
) -> None:
    summary = {"upgrade_human_version": "2.0", "changelog": changelog}
    with caplog.at_level(logging.DEBUG, logger=_UPDATE_LOGGER):
        _app_release_notes("1.0", summary)
    assert not [r for r in caplog.records if r.name == _UPDATE_LOGGER]


async def test_app_update_async_release_notes_queries_summary_on_demand() -> None:
    update = _make_app_update(
        {"id": "unifi", "update_available": True, "human_version": "1.0_1.0"}
    )
    update.coordinator.api.query = AsyncMock(
        return_value={"upgrade_human_version": "1.0_1.1", "changelog": "notes"}
    )
    notes = await update.async_release_notes()
    update.coordinator.api.query.assert_awaited_once_with(
        "app.upgrade_summary", ["unifi"]
    )
    assert notes == "`1.0_1.0` → `1.0_1.1`\n\nnotes"


async def test_app_update_async_release_notes_skipped_without_pending_update() -> None:
    update = _make_app_update({"id": "unifi", "update_available": False})
    update.coordinator.api.query = AsyncMock()
    assert await update.async_release_notes() is None
    update.coordinator.api.query.assert_not_awaited()


async def test_app_update_async_release_notes_none_when_summary_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    update = _make_app_update({"id": "custom", "update_available": True})
    update.coordinator.api.query = AsyncMock(return_value=None)
    update.coordinator.api.error = "no upgrade available"
    with caplog.at_level(logging.DEBUG, logger=_UPDATE_LOGGER):
        assert await update.async_release_notes() is None
    records = [
        r for r in caplog.records if r.name.startswith("custom_components.truenas_ce")
    ]
    host = update.coordinator.host
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (
            logging.DEBUG,
            f"No upgrade summary for app custom on {host}: no upgrade available",
        )
    ]
    assert not any(r.exc_info for r in records)


async def test_app_update_async_release_notes_log_falls_back_to_no_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    update = _make_app_update({"id": "custom", "update_available": True})
    update.coordinator.api.query = AsyncMock(return_value=None)
    update.coordinator.api.error = ""
    with caplog.at_level(logging.DEBUG, logger=_UPDATE_LOGGER):
        assert await update.async_release_notes() is None
    assert [r.getMessage() for r in _update_records(caplog)] == [
        f"No upgrade summary for app custom on {update.coordinator.host}: no data"
    ]


@pytest.mark.parametrize(
    ("summary", "error", "reason"),
    [
        ([], "", "unexpected list response"),
        ("oops", "", "unexpected str response"),
        (0, "", "unexpected int response"),
        ([], "boom", "boom"),
    ],
)
async def test_app_update_async_release_notes_none_for_non_dict_summary(
    caplog: pytest.LogCaptureFixture, summary: object, error: str, reason: str
) -> None:
    update = _make_app_update({"id": "unifi", "update_available": True})
    update.coordinator.api.query = AsyncMock(return_value=summary)
    update.coordinator.api.error = error
    with caplog.at_level(logging.DEBUG, logger=_UPDATE_LOGGER):
        assert await update.async_release_notes() is None
    assert [(r.levelno, r.getMessage()) for r in _update_records(caplog)] == [
        (
            logging.DEBUG,
            f"No upgrade summary for app unifi on {update.coordinator.host}: {reason}",
        )
    ]


async def test_app_update_async_release_notes_use_versions_read_before_query() -> None:
    update = _make_app_update(
        {"id": "unifi", "update_available": True, "human_version": "1.0_1.0"}
    )

    async def _query(*_args: object) -> dict[str, str]:
        # The coordinator refreshes while the query is in flight: the app is
        # now on the new version and no longer has a pending update.
        update.coordinator.data["app"]["a1"] = {
            "id": "unifi",
            "update_available": False,
            "human_version": "1.0_1.1",
        }
        update._refresh_data()
        return {"upgrade_human_version": "1.0_1.1", "changelog": "notes"}

    update.coordinator.api.query = AsyncMock(side_effect=_query)
    assert await update.async_release_notes() == "`1.0_1.0` → `1.0_1.1`\n\nnotes"


async def test_app_update_async_release_notes_survive_app_removed_during_query(
    caplog: pytest.LogCaptureFixture,
) -> None:
    update = _make_app_update({"id": "unifi", "update_available": True})

    async def _query(*_args: object) -> None:
        update.coordinator.data["app"].pop("a1")
        update._refresh_data()

    update.coordinator.api.query = AsyncMock(side_effect=_query)
    update.coordinator.api.error = ""
    with caplog.at_level(logging.DEBUG, logger=_UPDATE_LOGGER):
        assert await update.async_release_notes() is None
    assert [r.getMessage() for r in _update_records(caplog)] == [
        f"No upgrade summary for app unifi on {update.coordinator.host}: no data"
    ]


async def test_app_update_async_release_notes_fetches_again_on_every_call() -> None:
    update = _make_app_update(
        {"id": "unifi", "update_available": True, "human_version": "1.0_1.0"}
    )
    update.coordinator.api.query = AsyncMock(
        side_effect=[{"changelog": "first"}, {"changelog": "second"}]
    )
    assert await update.async_release_notes() == "first"
    assert await update.async_release_notes() == "second"
    assert update.coordinator.api.query.await_count == 2


_PENDING = {"update_available": True, "update_version": "27.0.1"}


@pytest.mark.parametrize(
    ("fetched", "expected"),
    [("Notes.", "Notes."), (None, "No update data available.")],
)
async def test_system_update_release_notes(fetched: str | None, expected: str) -> None:
    update = _make_system_update(_PENDING)
    update.hass = MagicMock()
    module = "custom_components.truenas_ce.update"

    with (
        patch(f"{module}.async_get_clientsession") as get_session,
        patch(
            f"{module}.async_fetch_release_notes", AsyncMock(return_value=fetched)
        ) as fetch,
    ):
        assert await update.async_release_notes() == expected

    fetch.assert_awaited_once_with(get_session.return_value, "27.0.1")


def test_system_update_offers_release_notes_and_link() -> None:
    update = _make_system_update(_PENDING)

    assert update.supported_features & UpdateEntityFeature.RELEASE_NOTES
    assert update.release_url == (
        "https://www.truenas.com/docs/scale/27/gettingstarted/versionnotes/#27.0.1"
    )


async def test_system_update_without_pending_update_has_no_notes() -> None:
    update = _make_system_update({"update_available": False, "version": "27.0.0"})

    assert update.release_url is None
    assert await update.async_release_notes() is None


@pytest.mark.parametrize(
    "data",
    [
        {"update_available": True, "update_version": None},
        {"update_available": True, "update_version": 27},
        {"update_available": True, "update_version": {"a": 1}},
    ],
)
async def test_system_update_without_a_version_neither_links_nor_fetches(
    data: dict,
) -> None:
    update = _make_system_update(data)
    update.hass = MagicMock()

    with patch(
        "custom_components.truenas_ce.update.async_fetch_release_notes", AsyncMock()
    ) as fetch:
        assert update.release_url is None
        assert await update.async_release_notes() == "No update data available."

    fetch.assert_not_awaited()


async def test_system_update_without_pending_update_does_not_fetch() -> None:
    update = _make_system_update(
        {"update_available": False, "update_version": "27.0.1"}
    )
    update.hass = MagicMock()

    with patch(
        "custom_components.truenas_ce.update.async_fetch_release_notes", AsyncMock()
    ) as fetch:
        assert update.release_url is None
        assert await update.async_release_notes() is None

    fetch.assert_not_awaited()


# ---------------------------
#   Restart after a failed upgrade: follow the start job and try again
# ---------------------------
_PULL_LIMIT = "[EFAULT] You have reached your pull rate limit"


async def test_failed_start_job_is_reported_and_retry_scheduled(
    notifications: MagicMock,
) -> None:
    update = _failing_update(
        {"state": "STOPPED"},
        start_job={"id": 7, "state": "FAILED", "error": _PULL_LIMIT},
    )
    create_task = _capture_background_task(update)
    await _install_expecting_failure(update)

    message = notifications.async_create.call_args.args[1]
    assert _PULL_LIMIT in message
    assert "tries again in 15 minutes" in message
    assert "has been started again" not in message
    create_task.assert_called_once()
    update.coordinator.async_request_refresh.assert_awaited()
    retry = create_task.call_args.args[1]
    update._async_retry_restart = AsyncMock()
    await retry
    assert update._async_retry_restart.await_args.args[1:3] == (7, _PULL_LIMIT)


@pytest.mark.parametrize(
    "outcome",
    [{"start_result": None}, {"start_job": {"id": 7, "state": "SUCCESS"}}],
)
async def test_no_retry_without_a_failed_start_job(
    notifications: MagicMock, outcome: dict
) -> None:
    update = _failing_update({"state": "STOPPED"}, **outcome)
    create_task = _capture_background_task(update)
    await _install_expecting_failure(update)

    create_task.assert_not_called()


async def test_start_still_running_is_followed_to_its_failure(
    notifications: MagicMock,
) -> None:
    update = _failing_update({"state": "STOPPED"})
    create_task = _capture_background_task(update)
    running = {"id": 7, "state": "RUNNING"}
    failed = {"id": 7, "state": "FAILED", "error": _PULL_LIMIT}
    with patch(
        "custom_components.truenas_ce.update.async_wait_for_app_job",
        AsyncMock(side_effect=[running, failed]),
    ) as wait:
        await _install_expecting_failure(update)
        requested = notifications.async_create.call_args.args[1]
        update._async_retry_restart = AsyncMock()
        await create_task.call_args.args[1]

    assert "restart has been requested" in requested
    assert wait.await_args.args[2] == APP_UPDATE_LATE_WATCH_TIMEOUT
    assert "tries again in 15 minutes" in notifications.async_create.call_args.args[1]
    assert update._async_retry_restart.await_args.args[1:3] == (7, _PULL_LIMIT)


@pytest.mark.parametrize("crash", [asyncio.CancelledError, ValueError])
async def test_ended_retry_task_no_longer_promises_an_attempt(
    notifications: MagicMock, crash: type[BaseException]
) -> None:
    update = _retry_update([])
    update._async_retry_restart = AsyncMock(side_effect=crash)

    with pytest.raises(crash):
        await update._async_follow_restart(
            "upgrade failed", "1.1.40", _Restart("", 7, _PULL_LIMIT), 0
        )

    assert "stopped trying" in notifications.async_create.call_args.args[1]


async def test_start_job_without_outcome_is_reported_as_requested(
    notifications: MagicMock,
) -> None:
    update = _failing_update({"state": "STOPPED"})
    query = update.coordinator.api.query.side_effect

    async def _job_gone(method: str, params: list | None = None) -> object:
        if method == "core.get_jobs" and params[0][0][2] == 7:
            return []
        return await query(method, params)

    update.coordinator.api.query.side_effect = _job_gone
    create_task = _capture_background_task(update)
    await _install_expecting_failure(update)

    assert "restart has been requested" in notifications.async_create.call_args.args[1]
    create_task.assert_not_called()


def _start_job(job_id: int, state: str) -> dict:
    return {
        "id": job_id,
        "method": "app.start",
        "arguments": ["a1"],
        "state": state,
        "error": f"{_PULL_LIMIT} (job {job_id})",
    }


def _retry_update(
    start_states: list[str | None],
    *,
    instance: object = None,
    later_jobs: list[dict] | None = None,
    job_list_readable: bool = True,
) -> TrueNASAppUpdate:
    """Failed start job 7; each further ``app.start`` ends as listed.

    ``None`` in ``start_states`` is a start call TrueNAS rejects.
    """
    update = _install_ready_update([])
    update._data["latest_version"] = "1.2.0"
    update.coordinator.async_add_listener = MagicMock(return_value=MagicMock())
    states = iter(start_states)
    jobs: dict[int, dict] = {7: _start_job(7, "FAILED")}

    async def _query(method: str, params: list | None = None) -> object:
        if method == "app.get_instance":
            return instance or {"state": "STOPPED"}
        if method == "app.start":
            if (state := next(states)) is None:
                return None
            job_id = max(jobs) + 1
            jobs[job_id] = _start_job(job_id, state)
            return job_id
        assert method == "core.get_jobs"
        _field, operator, job_id = params[0][0]
        if operator == "=":
            return [] if jobs[job_id]["state"] == "GONE" else [jobs[job_id]]
        if not job_list_readable:
            return None
        return [*(j for i, j in jobs.items() if i >= job_id), *(later_jobs or [])]

    update.coordinator.api.query = AsyncMock(side_effect=_query)
    return update


async def _run_retries(update: TrueNASAppUpdate) -> AsyncMock:
    sleep = AsyncMock()
    with patch("custom_components.truenas_ce.update.asyncio.sleep", sleep):
        await update._async_follow_restart(
            "upgrade failed", "1.1.40", _Restart("", 7, _PULL_LIMIT), 0
        )
    return sleep


def _start_calls(update: TrueNASAppUpdate) -> int:
    calls = update.coordinator.api.query.await_args_list
    return sum(call.args[0] == "app.start" for call in calls)


def _messages(notifications: MagicMock) -> list[str]:
    return [call.args[1] for call in notifications.async_create.call_args_list]


async def test_retry_stops_once_the_app_started(notifications: MagicMock) -> None:
    update = _retry_update(["FAILED", "SUCCESS"])
    sleep = await _run_retries(update)

    assert [call.args[0] for call in sleep.await_args_list] == [900, 900]
    assert _start_calls(update) == 2
    first, second = _messages(notifications)
    assert "tries again in 15 minutes" in first
    assert "has been started again" in second
    assert "1.1.40" in second
    assert "1.2.0" not in second


async def test_retry_gives_up_after_the_last_attempt(
    notifications: MagicMock,
) -> None:
    update = _retry_update(["FAILED"] * 4)
    sleep = await _run_retries(update)

    assert [call.args[0] for call in sleep.await_args_list] == [900] * 4
    assert _start_calls(update) == 4
    messages = _messages(notifications)
    assert "(job 8)" in messages[0]
    assert "tries again in 15 minutes" in messages[1]
    assert "start it manually" in messages[-1]
    assert "(job 11)" in messages[-1]


async def test_rejected_start_call_does_not_end_the_retries(
    notifications: MagicMock,
) -> None:
    update = _retry_update([None, "SUCCESS"])
    await _run_retries(update)

    assert _start_calls(update) == 2
    assert "has been started again" in _messages(notifications)[-1]


async def test_rejected_start_call_reports_its_own_reason(
    notifications: MagicMock,
) -> None:
    update = _retry_update([None, "SUCCESS"])
    update.coordinator.api.error = "connection lost"
    await _run_retries(update)

    assert "connection lost" in _messages(notifications)[0]


async def test_retry_with_an_unknown_start_outcome_ends_the_retries(
    notifications: MagicMock,
) -> None:
    update = _retry_update(["GONE", "SUCCESS"])
    await _run_retries(update)

    assert _start_calls(update) == 1
    assert "restart has been requested" in _messages(notifications)[-1]


@pytest.mark.parametrize(
    ("state", "expected"),
    [("RUNNING", "is running again now"), ("STOPPED", "no further attempts are made")],
)
async def test_retry_stops_when_the_app_was_seen_running(
    notifications: MagicMock, state: str, expected: str
) -> None:
    """A start and stop by another user does not show up in the job list."""
    update = _retry_update(["SUCCESS"], instance={"state": state})

    def _add_listener(listener):
        update._data["running"] = True
        listener()
        update._data["running"] = False
        return MagicMock()

    update.coordinator.async_add_listener = _add_listener
    await _run_retries(update)

    assert _start_calls(update) == 0
    assert expected in _messages(notifications)[-1]


async def test_newer_upgrade_outcome_silences_the_retries(
    notifications: MagicMock,
) -> None:
    update = _retry_update(["SUCCESS"])

    async def _newer_outcome(_delay: int) -> None:
        await update._async_handle_upgrade_outcome({"state": "SUCCESS"})

    with patch("custom_components.truenas_ce.update.asyncio.sleep", _newer_outcome):
        await update._async_follow_restart(
            "upgrade failed", "1.1.40", _Restart("", 7, _PULL_LIMIT), 0
        )

    assert _start_calls(update) == 0
    notifications.async_create.assert_not_called()
    notifications.async_dismiss.assert_called_once()


@pytest.mark.parametrize(
    "later_job",
    [
        {"id": 50, "method": "app.stop", "arguments": ["a1"]},
        {"id": 50, "method": "app.upgrade", "arguments": ["a1", {}]},
    ],
)
async def test_retry_leaves_an_app_alone_that_was_handled_since(
    notifications: MagicMock, later_job: dict
) -> None:
    """Never start an app somebody stopped or updated after the failure."""
    update = _retry_update(["SUCCESS"], later_jobs=[later_job])
    await _run_retries(update)

    assert _start_calls(update) == 0
    (message,) = _messages(notifications)
    assert "no further attempts are made" in message


async def test_retry_leaves_a_running_app_alone(notifications: MagicMock) -> None:
    update = _retry_update(["SUCCESS"], instance={"state": "RUNNING"})
    sleep = await _run_retries(update)

    assert sleep.await_count == 1
    assert _start_calls(update) == 0
    assert "is running again now" in _messages(notifications)[-1]


@pytest.mark.parametrize("instance", [{"state": "DEPLOYING"}, "garbage"])
async def test_retry_waits_while_the_app_state_is_unclear(
    notifications: MagicMock, instance: object
) -> None:
    update = _retry_update(["SUCCESS"], instance=instance)
    sleep = await _run_retries(update)

    assert sleep.await_count == 4
    assert _start_calls(update) == 0
    assert "state was unclear" in _messages(notifications)[-1]


async def test_retry_stops_when_the_app_is_gone(notifications: MagicMock) -> None:
    update = _retry_update(["SUCCESS"])
    update.coordinator.data["app"] = {}
    await _run_retries(update)

    update.coordinator.api.query.assert_not_awaited()
    assert "no further attempts are made" in _messages(notifications)[-1]


async def test_retry_does_not_start_while_the_job_list_is_unreadable(
    notifications: MagicMock,
) -> None:
    update = _retry_update(["SUCCESS"], job_list_readable=False)
    sleep = await _run_retries(update)

    assert sleep.await_count == 4
    assert _start_calls(update) == 0
    assert "state was unclear" in _messages(notifications)[-1]


async def test_newer_outcome_during_a_running_start_ends_the_retries(
    notifications: MagicMock,
) -> None:
    update = _retry_update(["SUCCESS"])

    async def _wait(*_args: object) -> dict:
        await update._async_handle_upgrade_outcome({"state": "SUCCESS"})
        return _start_job(7, "FAILED")

    with (
        patch("custom_components.truenas_ce.update.async_wait_for_app_job", _wait),
        patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()),
    ):
        await update._async_follow_restart(
            "upgrade failed", "1.1.40", _Restart("", running_job_id=7), 0
        )

    assert _start_calls(update) == 0
    notifications.async_create.assert_not_called()


async def test_newer_outcome_during_the_restart_is_not_overwritten(
    notifications: MagicMock,
) -> None:
    update = _retry_update([])

    async def _restart() -> _Restart:
        await update._async_handle_upgrade_outcome({"state": "SUCCESS"})
        return _Restart("restarted")

    update._async_restart_after_failed_upgrade = _restart
    await update._async_handle_upgrade_outcome({"state": "FAILED"})

    notifications.async_create.assert_not_called()


async def test_interrupted_restart_still_reports_the_failure(
    notifications: MagicMock,
) -> None:
    update = _retry_update([])
    update._async_restart_after_failed_upgrade = AsyncMock(
        side_effect=asyncio.CancelledError
    )

    with pytest.raises(asyncio.CancelledError):
        await update._async_handle_upgrade_outcome({"state": "FAILED"})

    assert "was interrupted" in notifications.async_create.call_args.args[1]


async def test_aborted_start_job_is_not_repeated(notifications: MagicMock) -> None:
    update = _failing_update(
        {"state": "STOPPED"}, start_job={"id": 7, "state": "ABORTED"}
    )
    create_task = _capture_background_task(update)
    await _install_expecting_failure(update)

    assert "was aborted" in notifications.async_create.call_args.args[1]
    create_task.assert_not_called()


async def test_start_without_a_job_id_is_logged(
    notifications: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    update = _failing_update({"state": "STOPPED"}, start_result="accepted")
    await _install_expecting_failure(update)

    assert "returned no job id" in caplog.text
    assert "restart has been requested" in notifications.async_create.call_args.args[1]


async def test_retry_follows_a_start_that_is_still_running(
    notifications: MagicMock,
) -> None:
    update = _retry_update(["RUNNING", "SUCCESS"])
    wait = AsyncMock(
        side_effect=[
            _start_job(8, "RUNNING"),
            _start_job(8, "FAILED"),
            _start_job(9, "SUCCESS"),
        ]
    )
    with patch("custom_components.truenas_ce.update.async_wait_for_app_job", wait):
        await _run_retries(update)

    assert _start_calls(update) == 2
    assert "has been started again" in _messages(notifications)[-1]


async def test_retry_reports_a_state_that_stays_unclear(
    notifications: MagicMock,
) -> None:
    update = _retry_update([], instance={"state": "DEPLOYING"})
    await _run_retries(update)

    assert _start_calls(update) == 0
    assert "state was unclear" in _messages(notifications)[-1]


async def test_seen_running_app_that_cannot_be_checked_is_logged(
    notifications: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    update = _retry_update(["SUCCESS"], instance="unreadable")

    def _add_listener(listener):
        update._data["running"] = True
        listener()
        return MagicMock()

    update.coordinator.async_add_listener = _add_listener
    await _run_retries(update)

    assert _start_calls(update) == 0
    assert "Could not check app" in caplog.text


async def test_outcome_during_the_restart_ends_the_followed_retries(
    notifications: MagicMock,
) -> None:
    update = _retry_update(["SUCCESS"])
    create_task = _capture_background_task(update)

    async def _restart() -> _Restart:
        await update._async_handle_upgrade_outcome({"state": "SUCCESS"})
        return _Restart("", 7, _PULL_LIMIT)

    update._async_restart_after_failed_upgrade = _restart
    await update._async_handle_upgrade_outcome({"state": "FAILED"})
    with patch("custom_components.truenas_ce.update.asyncio.sleep", AsyncMock()):
        await create_task.call_args.args[1]

    assert _start_calls(update) == 0
    notifications.async_create.assert_not_called()


async def test_the_app_is_held_while_its_restart_after_a_failed_update_runs() -> None:
    update = _failing_update(
        {"state": "STOPPED"},
        start_job={"id": 7, "state": "FAILED", "error": _PULL_LIMIT},
    )
    app_id = update._data["id"]
    events: list[tuple[str, object]] = []
    update.coordinator.begin_app_restart = MagicMock(
        side_effect=lambda app: events.append(("begin", app))
    )
    update.coordinator.end_app_restart = MagicMock(
        side_effect=lambda app: events.append(("end", app))
    )
    create_task = _capture_background_task(update)
    with patch("custom_components.truenas_ce.update.persistent_notification"):
        await _install_expecting_failure(update)

    # The inline restart is over; the follow-up keeps a hold of its own.
    assert events == [("begin", app_id), ("begin", app_id), ("end", app_id)]

    update._async_retry_restart = AsyncMock()
    await create_task.call_args.args[1]
    assert events[-1] == ("end", app_id)
