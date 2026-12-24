"""Unit tests for button.py."""

from __future__ import annotations

import asyncio
import json
import logging
import types
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from _fakes import make_coordinator
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.truenas_ce.button import (
    TrueNASButton,
    TrueNASMigrationRollbackButton,
    TrueNASPoolScrubButton,
    TrueNASRefreshButton,
    TrueNASStatisticsCleanupButton,
)
from custom_components.truenas_ce.button_types import (
    SENSOR_TYPES,
    TrueNASButtonEntityDescription,
)
from custom_components.truenas_ce.const import DOMAIN, SCRUB_JOB_TIMEOUT
from custom_components.truenas_ce.coordinator import TrueNASCoordinator

_RUN_DESC = TrueNASButtonEntityDescription(
    key="rsynctask_run", name="Run", data_path="rsynctask", api_method="rsynctask.run"
)


def _make_button(*, data: dict | None = None, description=None) -> TrueNASButton:
    coordinator = make_coordinator(data={"rsynctask": {"t1": (data or {})}})
    return TrueNASButton(coordinator, description or _RUN_DESC, "t1")


async def test_async_press_missing_method_logs_and_skips() -> None:
    desc = TrueNASButtonEntityDescription(
        key="k", name="Run", data_path="rsynctask", api_method=None
    )
    button = _make_button(data={"id": 1}, description=desc)
    await button.async_press()
    button.coordinator.async_run_task.assert_not_awaited()


async def test_async_press_missing_object_id_logs_and_skips() -> None:
    button = _make_button(data={})
    await button.async_press()
    button.coordinator.async_run_task.assert_not_awaited()


async def test_async_press_triggers_run_task() -> None:
    button = _make_button(data={"id": 7})
    await button.async_press()
    button.coordinator.async_run_task.assert_awaited_once_with(
        "rsynctask.run", 7, "rsynctask"
    )


_SCRUB_DESCRIPTIONS = {d.key: d for d in SENSOR_TYPES if d.data_path == "scrub"}


def _make_scrub_button(
    *, data: dict | None = None, key: str = "scrub_run", pool: dict | None = None
) -> TrueNASPoolScrubButton:
    desc = _SCRUB_DESCRIPTIONS[key]
    pools = {"guid1": {"name": "tank", **pool}} if pool is not None else {}
    coordinator = make_coordinator(data={"scrub": {"t1": (data or {})}, "pool": pools})
    return TrueNASPoolScrubButton(coordinator, desc, "t1")


_TASK = {"pool_name": "tank", "id": 5, "enabled": True}
_RUNNING = {"scan_function": "SCRUB", "scrub_state": "SCANNING", "scrub_pause": None}
_PAUSED = {**_RUNNING, "scrub_pause": "2026-10-25T21:00:00Z"}
_FINISHED = {"scan_function": "SCRUB", "scrub_state": "FINISHED"}
_RESILVERING = {**_RUNNING, "scan_function": "RESILVER"}


@pytest.fixture(autouse=True)
def _scrub_job(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Let the job of a scrub action end with SUCCESS, without polling."""
    wait = AsyncMock(return_value={"id": 123, "state": "SUCCESS"})
    monkeypatch.setattr(
        "custom_components.truenas_ce.button.async_wait_for_app_job", wait
    )
    return wait


async def test_scrub_button_missing_pool_name_skips() -> None:
    button = _make_scrub_button(data={"id": 1, "enabled": True})
    await button.async_press()
    button.coordinator.api.query.assert_not_awaited()


async def test_scrub_button_runs_when_schedule_disabled() -> None:
    """A disabled scrub schedule must not block a manual scrub (#203)."""
    button = _make_scrub_button(data={"pool_name": "tank", "id": 1, "enabled": False})
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", "START"]
    )
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 1)


async def test_scrub_button_success_sets_optimistic_running() -> None:
    button = _make_scrub_button(data={"pool_name": "tank", "id": 5, "enabled": True})
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", "START"]
    )
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)
    # "Run scrub" checks that no scrub runs, then re-reads the pool after the start.
    assert button.coordinator.async_refresh_pools.await_count == 2


async def test_scrub_button_failure_raises() -> None:
    button = _make_scrub_button(data={"pool_name": "tank", "id": 5, "enabled": True})
    button.coordinator.api.query.return_value = None
    button.coordinator.api.error = "middleware down"
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "scrub_failed"
    assert exc_info.value.translation_placeholders == {
        "pool": "tank",
        "host": button.coordinator.host,
        "error": "middleware down",
    }


async def test_scrub_button_waits_for_the_job(_scrub_job: AsyncMock) -> None:
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    _scrub_job.assert_awaited_once_with(
        button.coordinator.api, 123, SCRUB_JOB_TIMEOUT, label="scrub job"
    )


@pytest.mark.parametrize("state", ["FAILED", "ABORTED"])
async def test_scrub_button_failed_job_raises(
    state: str, _scrub_job: AsyncMock
) -> None:
    _scrub_job.return_value = {
        "id": 123,
        "state": state,
        "error": "[EBUSY] A scrub is already running",
    }
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_failed"
    assert exc_info.value.translation_placeholders["error"] == (
        "[EBUSY] A scrub is already running"
    )
    # Nothing started, so the task must not show RUNNING. The pools were read
    # twice: by the state check and again after the failed job.
    button.coordinator.set_optimistic_running.assert_not_called()
    assert button.coordinator.async_refresh_pools.await_count == 2


async def test_scrub_button_failed_job_without_error_names_the_state(
    _scrub_job: AsyncMock,
) -> None:
    _scrub_job.return_value = {"id": 123, "state": "FAILED", "error": None}
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_placeholders["error"] == "FAILED"


@pytest.mark.parametrize(
    "job",
    [
        {"id": 123, "state": "WAITING"},
        {"id": 123, "state": "RUNNING"},
    ],
)
async def test_scrub_button_runs_a_job_still_active(
    job: dict, _scrub_job: AsyncMock
) -> None:
    """A job still running is not an error and the task shows RUNNING."""
    _scrub_job.return_value = job
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)
    assert button.coordinator.async_refresh_pools.await_count == 2


@pytest.mark.parametrize("job", [None, {"id": 123}, {"id": 123, "state": None}])
async def test_scrub_button_unknown_outcome_is_not_marked_running(
    job: dict | None, _scrub_job: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreadable job is not an error, but the task must not show RUNNING."""
    _scrub_job.return_value = job
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    button.coordinator.api.error = ""  # the silent path needs no lookup error
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_not_called()
    # The state check and the re-read after the action both read the pools.
    assert button.coordinator.async_refresh_pools.await_count == 2
    if isinstance(job, dict):
        assert "has no readable state" in caplog.text


async def test_scrub_button_failed_lookup_of_the_job_raises(
    _scrub_job: AsyncMock,
) -> None:
    """A job that cannot be read because the lookup failed is an error, not silence."""
    _scrub_job.return_value = None
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    button.coordinator.api.error = "[ENOTCONN] connection lost"
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_result_unknown"
    assert exc_info.value.translation_placeholders["error"] == (
        "[ENOTCONN] connection lost"
    )
    button.coordinator.set_optimistic_running.assert_not_called()
    # The state check reads the pools, and the pools are re-read before raising.
    assert button.coordinator.async_refresh_pools.await_count == 2


async def test_scrub_control_button_failed_lookup_of_the_job_raises(
    _scrub_job: AsyncMock,
) -> None:
    """The pause button shares the lookup, so a failed lookup raises there too."""
    _scrub_job.return_value = None
    button = _make_scrub_button(data=_TASK, key="scrub_pause", pool=_RUNNING)
    button.coordinator.api.query.return_value = 123
    button.coordinator.api.error = "[ENOTCONN] connection lost"
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_result_unknown"
    button.coordinator.set_optimistic_running.assert_not_called()
    assert button.coordinator.async_refresh_pools.await_count == 2


async def test_scrub_button_result_unknown_survives_a_failed_reread(
    _scrub_job: AsyncMock,
) -> None:
    """The unknown-outcome error is raised even if the re-read after it fails."""
    _scrub_job.return_value = None
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    button.coordinator.api.error = "[ENOTCONN] connection lost"
    button.coordinator.async_refresh_pools.side_effect = [None, RuntimeError("x")]
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_result_unknown"


@pytest.mark.parametrize("job_id", ["not-a-job", True])
async def test_scrub_button_job_id_that_is_not_an_int_is_logged(
    job_id: object, _scrub_job: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """A reply without a usable job id still counts as sent, with a WARNING."""
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = job_id
    caplog.set_level(logging.WARNING)
    await button.async_press()
    _scrub_job.assert_not_awaited()
    assert any(
        record.levelno == logging.WARNING
        and record.name == "custom_components.truenas_ce.button"
        and "returned no job id" in record.getMessage()
        for record in caplog.records
    )
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_control_button_unknown_outcome_neither_raises_nor_runs(
    _scrub_job: AsyncMock,
) -> None:
    _scrub_job.return_value = None
    button = _make_scrub_button(data=_TASK, key="scrub_pause", pool=_RUNNING)
    button.coordinator.api.query.return_value = 123
    button.coordinator.api.error = ""  # the silent path needs no lookup error
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_not_called()
    assert button.coordinator.async_refresh_pools.await_count == 2


async def test_scrub_button_failed_job_survives_a_failed_reread(
    _scrub_job: AsyncMock,
) -> None:
    """The job error is raised even if the pool re-read after it fails."""
    _scrub_job.return_value = {"id": 123, "state": "FAILED", "error": "[EBUSY] busy"}
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    button.coordinator.async_refresh_pools.side_effect = [None, RuntimeError("x")]
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_failed"
    assert exc_info.value.translation_placeholders["error"] == "[EBUSY] busy"
    assert button.coordinator.async_refresh_pools.await_count == 2


async def test_scrub_button_failed_job_error_is_summarised(
    _scrub_job: AsyncMock,
) -> None:
    error = (
        "[EFAULT] scrub failed\nTraceback (most recent call last):\n"
        '  File "x.py", line 1, in run\nValueError: scrub busy'
    )
    _scrub_job.return_value = {"id": 123, "state": "FAILED", "error": error}
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_placeholders["error"] == (
        "[EFAULT] scrub failed: scrub busy"
    )


async def test_scrub_button_follows_job_id_zero(_scrub_job: AsyncMock) -> None:
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 0
    await button.async_press()
    _scrub_job.assert_awaited_once()


@pytest.mark.parametrize("result", ["ok", True, 1.5])
async def test_scrub_button_without_a_job_id_skips_the_job(
    result: object, _scrub_job: AsyncMock
) -> None:
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = result
    await button.async_press()
    _scrub_job.assert_not_awaited()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_control_button_failed_job_raises(_scrub_job: AsyncMock) -> None:
    _scrub_job.return_value = {"id": 123, "state": "FAILED", "error": "boom"}
    button = _make_scrub_button(data=_TASK, key="scrub_pause", pool=_RUNNING)
    button.coordinator.api.query.return_value = 123
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_placeholders["error"] == "boom"
    # The state check and the re-read after the failed job read the pools.
    assert button.coordinator.async_refresh_pools.await_count == 2


async def test_scrub_run_stopped_during_the_job_is_not_shown_running() -> None:
    """A Stop that cancels the scrub while Run follows its job leaves no RUNNING."""
    # The pre-check sees no running scrub; Stop cancels the new one during the wait.
    button = _make_scrub_button(data=_TASK, pool=_FINISHED)
    button.coordinator.api.query.return_value = 123
    _stop_during_the_job(button, new_start="2026-12-22T12:53:13Z")
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_not_called()


def _stop_during_the_job(button: TrueNASPoolScrubButton, *, new_start: str) -> None:
    """Make the re-read after the job show the scrub just started as CANCELED."""
    rereads = 0

    async def refresh() -> None:
        # The first read is the pre-check; the second, after the job, sees the Stop.
        nonlocal rereads
        rereads += 1
        if rereads == 2:
            pool = button.coordinator.data["pool"]["guid1"]
            pool["scrub_state"] = "CANCELED"
            pool["scrub_start"] = new_start

    button.coordinator.async_refresh_pools.side_effect = refresh


async def test_scrub_run_after_a_canceled_scrub_is_stopped_during_the_job() -> None:
    """The new scrub counts as stopped by its own start time, not by CANCELED."""
    canceled = {"scan_function": "SCRUB", "scrub_state": "CANCELED"}
    button = _make_scrub_button(
        data=_TASK, pool={**canceled, "scrub_start": "2026-12-22T11:00:00Z"}
    )
    button.coordinator.api.query.return_value = 123
    _stop_during_the_job(button, new_start="2026-12-22T12:53:13Z")
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_not_called()


async def test_scrub_run_after_a_canceled_scrub_shows_running_on_a_stale_reread() -> (
    None
):
    """A re-read that still shows the old CANCELED scrub must not hide the start."""
    button = _make_scrub_button(
        data=_TASK,
        pool={
            "scan_function": "SCRUB",
            "scrub_state": "CANCELED",
            "scrub_start": "2026-12-22T11:00:00Z",
        },
    )
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_run_that_already_finished_is_not_overridden_by_running() -> None:
    """A re-read showing the new scrub FINISHED must not be replaced by RUNNING."""
    button = _make_scrub_button(
        data=_TASK,
        pool={"scan_function": "SCRUB", "scrub_state": "FINISHED"},
    )
    button.coordinator.api.query.return_value = 123

    def refresh_shows_new_finished_scrub() -> None:
        pool = button.coordinator.data["pool"]["guid1"]
        pool["scrub_start"] = "2026-12-22T12:53:13Z"

    _set_refresh_side_effect(button, after_second=refresh_shows_new_finished_scrub)
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_not_called()


async def test_scrub_run_with_a_stale_finished_reread_still_shows_running() -> None:
    """A FINISHED re-read with the start from before the press is stale: RUNNING."""
    button = _make_scrub_button(
        data=_TASK,
        pool={
            "scan_function": "SCRUB",
            "scrub_state": "FINISHED",
            "scrub_start": "2026-12-22T11:00:00Z",
        },
    )
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_run_with_a_scanning_reread_on_a_new_start_is_running() -> None:
    """A SCANNING scrub is the start, even when its start time differs."""
    # The pre-check must see no scrub, so the new scrub appears after the job.
    button = _make_scrub_button(data=_TASK, pool=_FINISHED)
    button.coordinator.api.query.return_value = 123

    def refresh_shows_new_scanning_scrub() -> None:
        pool = button.coordinator.data["pool"]["guid1"]
        pool["scrub_state"] = "SCANNING"
        pool["scrub_start"] = "2026-12-22T12:53:13Z"

    _set_refresh_side_effect(button, after_second=refresh_shows_new_scanning_scrub)
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


def _set_refresh_side_effect(
    button: TrueNASPoolScrubButton, *, after_second: Callable[[], None]
) -> None:
    """Run ``after_second`` on the re-read that follows the job (the second read)."""
    rereads = 0

    async def refresh() -> None:
        nonlocal rereads
        rereads += 1
        if rereads == 2:
            after_second()

    button.coordinator.async_refresh_pools.side_effect = refresh


_OLD_CANCELED = {
    "scan_function": "SCRUB",
    "scrub_state": "CANCELED",
    "scrub_start": "2026-12-22T11:00:00Z",
}


async def test_scrub_run_failed_reread_shows_running_even_if_it_looks_stopped() -> None:
    """A re-read that raised says nothing, whatever it left in the pool data."""
    button = _make_scrub_button(data=_TASK, pool=_OLD_CANCELED)
    button.coordinator.api.query.return_value = 123
    rereads = 0

    async def refresh() -> None:
        nonlocal rereads
        rereads += 1
        if rereads == 2:
            button.coordinator.data["pool"]["guid1"]["scrub_start"] = "new"
            raise RuntimeError("boom")

    button.coordinator.async_refresh_pools.side_effect = refresh
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_run_without_a_start_time_shows_running_on_a_canceled_reread() -> (
    None
):
    """Nothing tells the old CANCELED scrub from a new one: the start counts."""
    pool = {"scan_function": "SCRUB", "scrub_state": "CANCELED"}
    button = _make_scrub_button(data=_TASK, pool=pool)
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_run_canceled_reread_that_lost_its_start_time_is_not_running() -> (
    None
):
    """A CANCELED scrub whose start time is gone is not the one from before."""
    button = _make_scrub_button(data=_TASK, pool=_OLD_CANCELED)
    button.coordinator.api.query.return_value = 123
    rereads = 0

    async def refresh() -> None:
        nonlocal rereads
        rereads += 1
        if rereads == 2:
            button.coordinator.data["pool"]["guid1"]["scrub_start"] = None

    button.coordinator.async_refresh_pools.side_effect = refresh
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_not_called()


async def test_scrub_run_compares_the_start_time_from_before_the_action() -> None:
    """The start time is taken before the API call, not after it."""
    button = _make_scrub_button(data=_TASK, pool=_OLD_CANCELED)

    async def started_and_stopped(*_args: object, **_kwargs: object) -> int:
        # The new scrub is already on record, and canceled, when the call returns.
        button.coordinator.data["pool"]["guid1"]["scrub_start"] = "new"
        return 123

    button.coordinator.api.query.side_effect = started_and_stopped
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_not_called()


async def test_scrub_resume_is_not_affected_by_a_canceled_reread() -> None:
    """Only Run scrub is held back by a stop; Resume never marks the task running."""
    button = _make_scrub_button(data=_TASK, key="scrub_resume", pool=_PAUSED)
    button.coordinator.api.query.return_value = 123
    _stop_during_the_job(button, new_start="2026-12-22T12:53:13Z")
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_not_called()


async def test_scrub_run_shows_running_when_the_reread_still_shows_the_old_state() -> (
    None
):
    """Right after a start the re-read may still show the state from before it."""
    button = _make_scrub_button(data=_TASK, pool=_FINISHED)
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_run_is_shown_running_when_the_reread_fails() -> None:
    """A failed re-read after a start says nothing, so the started scrub counts."""
    button = _make_scrub_button(data=_TASK, pool=_FINISHED)
    button.coordinator.api.query.return_value = 123
    button.coordinator.async_refresh_pools.side_effect = [None, RuntimeError("x")]
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_run_on_a_resilver_is_shown_running() -> None:
    """A resilver is not a scrub record, so the start still shows the task running."""
    button = _make_scrub_button(data=_TASK, pool=_RESILVERING)
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


@pytest.mark.parametrize("pool", [_RUNNING, _PAUSED])
async def test_scrub_run_button_refuses_while_a_scrub_runs_or_is_paused(
    pool: dict,
) -> None:
    """A running or paused scrub must be stopped before a new one starts."""
    button = _make_scrub_button(data=_TASK, pool=pool)
    with pytest.raises(ServiceValidationError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "scrub_run_not_possible"
    assert exc_info.value.translation_placeholders == {"pool": "tank"}
    button.coordinator.api.query.assert_not_awaited()
    button.coordinator.set_optimistic_running.assert_not_called()


@pytest.mark.parametrize(
    "pool",
    [_FINISHED, _RESILVERING, {"scan_function": "SCRUB", "scrub_state": "CANCELED"}],
)
async def test_scrub_run_button_starts_when_no_scrub_runs(pool: dict) -> None:
    button = _make_scrub_button(data=_TASK, pool=pool)

    async def started(*_args: object, **_kwargs: object) -> int:
        # TrueNAS now runs the scrub, so the re-read after the start shows it.
        for entry in button.coordinator.data["pool"].values():
            if entry.get("scan_function") == "SCRUB":
                entry["scrub_state"] = "SCANNING"
        return 123

    button.coordinator.api.query.side_effect = started
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", "START"]
    )
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)


async def test_scrub_run_button_refuses_when_the_pools_cannot_be_read() -> None:
    button = _make_scrub_button(data=_TASK, pool=_FINISHED)
    button.coordinator.async_refresh_pools.side_effect = RuntimeError("boom")
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_failed"
    button.coordinator.api.query.assert_not_awaited()


@pytest.mark.parametrize(
    ("key", "pool", "action"),
    [
        ("scrub_pause", _RUNNING, "PAUSE"),
        ("scrub_resume", _PAUSED, "START"),
        ("scrub_stop", _RUNNING, "STOP"),
        ("scrub_stop", _PAUSED, "STOP"),
    ],
)
async def test_scrub_control_button_sends_action(
    key: str, pool: dict, action: str
) -> None:
    """Pause/resume/stop send their pool.scrub.scrub action (#204)."""
    button = _make_scrub_button(data=_TASK, key=key, pool=pool)
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", action]
    )
    # Once to check the current state, once to show the result.
    assert button.coordinator.async_refresh_pools.await_count == 2
    # Only "Run scrub" marks the task RUNNING; resume is a START too.
    button.coordinator.set_optimistic_running.assert_not_called()


@pytest.mark.parametrize(
    ("key", "pool"),
    [
        ("scrub_pause", _PAUSED),
        ("scrub_pause", _FINISHED),
        # Resume is START: on a pool without a paused scrub it would begin a new one.
        ("scrub_resume", _RUNNING),
        ("scrub_resume", _FINISHED),
        ("scrub_stop", _FINISHED),
        # A resilver reports SCANNING too, but pool.scrub.scrub cannot touch it.
        ("scrub_pause", _RESILVERING),
        ("scrub_stop", _RESILVERING),
        # No pool data for the task's pool.
        ("scrub_stop", None),
    ],
)
async def test_scrub_control_button_rejects_wrong_state(
    key: str, pool: dict | None
) -> None:
    button = _make_scrub_button(data=_TASK, key=key, pool=pool)
    with pytest.raises(ServiceValidationError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == f"{key}_not_possible"
    assert exc_info.value.translation_placeholders == {"pool": "tank"}
    button.coordinator.api.query.assert_not_awaited()


@pytest.mark.parametrize(
    ("key", "pool"),
    [("scrub_pause", _RUNNING), ("scrub_resume", _PAUSED), ("scrub_stop", _PAUSED)],
)
async def test_scrub_control_button_failure_raises(key: str, pool: dict) -> None:
    button = _make_scrub_button(data=_TASK, key=key, pool=pool)
    button.coordinator.api.query.return_value = None
    button.coordinator.api.error = "middleware down"
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_failed"
    # The action was sent, and TrueNAS did not take it.
    action = _SCRUB_DESCRIPTIONS[key].scrub_action
    button.coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", action]
    )
    # Only the pre-check refresh ran; no result to show.
    button.coordinator.async_refresh_pools.assert_awaited_once()


@pytest.mark.parametrize(
    ("stale", "error"),
    [(True, "TrueNAS returned no usable pool data"), (False, "TimeoutError")],
)
@pytest.mark.parametrize(
    ("key", "pool"),
    [("scrub_pause", _RUNNING), ("scrub_resume", _PAUSED), ("scrub_stop", _PAUSED)],
)
async def test_scrub_control_button_refuses_unreadable_state(
    key: str, pool: dict, stale: bool, error: str
) -> None:
    """Without a fresh pool state, no action is sent (#204)."""
    button = _make_scrub_button(data=_TASK, key=key, pool=pool)
    if stale:
        # pool.query failed without raising: the old snapshot is kept.
        button.coordinator.state.stale_endpoints = frozenset({"pool"})
    else:
        button.coordinator.async_refresh_pools.side_effect = TimeoutError
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_failed"
    assert exc_info.value.translation_placeholders["pool"] == "tank"
    assert exc_info.value.translation_placeholders["error"] == error
    button.coordinator.api.query.assert_not_awaited()


async def test_scrub_control_button_ignores_an_earlier_poll_failure() -> None:
    """Only this refresh decides; a failed poll before it does not block."""
    button = _make_scrub_button(data=_TASK, key="scrub_pause", pool=_RUNNING)
    button.coordinator.is_data_path_failing.return_value = True
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once()


async def test_scrub_control_button_tolerates_failed_refresh_after_action() -> None:
    """TrueNAS took the action; a failed re-read afterwards is no failed press."""
    button = _make_scrub_button(data=_TASK, key="scrub_pause", pool=_RUNNING)
    button.coordinator.api.query.return_value = 123
    button.coordinator.async_refresh_pools.side_effect = [None, TimeoutError]
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", "PAUSE"]
    )


async def test_scrub_run_button_tolerates_failed_refresh_after_start() -> None:
    """Run scrub: a failed re-read after the start still marks the task RUNNING."""
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    # The check before the start works, the re-read after it fails.
    button.coordinator.async_refresh_pools.side_effect = [None, TimeoutError]
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", "START"]
    )
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)
    # The re-read ran and failed; the press still succeeded.
    assert button.coordinator.async_refresh_pools.await_count == 2


@pytest.mark.parametrize(
    ("key", "pool", "params"),
    [
        # START carries threshold 0: by default TrueNAS returns silently when
        # the last scrub is newer than 35 days.
        ("scrub_run", None, {"action": "START", "threshold": 0}),
        ("scrub_pause", _RUNNING, {"action": "PAUSE"}),
        # Resume is START too, so it needs the threshold as well.
        ("scrub_resume", _PAUSED, {"action": "START", "threshold": 0}),
        # zpool.scrub.run has no STOP.
        ("scrub_stop", _RUNNING, {"action": "CANCEL"}),
    ],
)
async def test_scrub_button_uses_zpool_scrub_run_on_truenas_27(
    key: str, pool: dict | None, params: dict
) -> None:
    """TrueNAS 27 deprecates pool.scrub.scrub; zpool.scrub.run replaces it (#268)."""
    button = _make_scrub_button(data=_TASK, key=key, pool=pool)
    button.coordinator.supports_zpool_scrub.return_value = True
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once_with(
        "zpool.scrub.run", {"pool_name": "tank", **params}
    )
    # The method switch must not change the rest of the press: only "Run
    # scrub" marks the task RUNNING, and the pools are re-read after it.
    if key == "scrub_run":
        button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)
    else:
        button.coordinator.set_optimistic_running.assert_not_called()
    # "Run scrub" checks too, so every button reads the pools twice.
    assert button.coordinator.async_refresh_pools.await_count == 2


async def test_scrub_button_failure_raises_on_truenas_27() -> None:
    button = _make_scrub_button(data=_TASK)
    button.coordinator.supports_zpool_scrub.return_value = True
    button.coordinator.api.query.return_value = None
    button.coordinator.api.error = "middleware down"
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_failed"
    button.coordinator.set_optimistic_running.assert_not_called()


@pytest.mark.parametrize(
    ("key", "pool", "action"),
    [
        ("scrub_run", None, "START"),
        ("scrub_pause", _RUNNING, "PAUSE"),
        ("scrub_resume", _PAUSED, "START"),
        ("scrub_stop", _RUNNING, "STOP"),
    ],
)
async def test_scrub_button_keeps_legacy_method_before_truenas_27(
    key: str, pool: dict | None, action: str
) -> None:
    """Without zpool.scrub.run, STOP stays STOP and START has no threshold."""
    button = _make_scrub_button(data=_TASK, key=key, pool=pool)
    button.coordinator.supports_zpool_scrub.return_value = False
    button.coordinator.api.query.return_value = 123
    await button.async_press()
    button.coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", action]
    )


@pytest.mark.parametrize(
    ("version", "method"),
    [((26, 99), "pool.scrub.scrub"), ((27, 0), "zpool.scrub.run")],
)
async def test_scrub_button_follows_the_real_version_gate(
    version: tuple[int, int], method: str
) -> None:
    """The button reads the coordinator's own gate, not just any mock."""
    button = _make_scrub_button(data=_TASK)
    coordinator = button.coordinator
    coordinator._version = version
    coordinator._version_at_least = types.MethodType(
        TrueNASCoordinator._version_at_least, coordinator
    )
    coordinator.supports_zpool_scrub = types.MethodType(
        TrueNASCoordinator.supports_zpool_scrub, coordinator
    )
    coordinator.api.query.return_value = 123
    await button.async_press()
    assert coordinator.api.query.await_args.args[0] == method


async def test_scrub_control_button_tolerates_stale_pools_after_action(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stale pools after the action are logged, not raised: TrueNAS took it."""
    button = _make_scrub_button(data=_TASK, key="scrub_pause", pool=_RUNNING)
    coordinator = button.coordinator
    coordinator.api.query.return_value = 123

    async def _stale_once_sent() -> None:
        # Fresh for the state check, stale for the re-read after the action.
        if coordinator.api.query.await_count:
            coordinator.state.stale_endpoints = frozenset({"pool"})

    coordinator.async_refresh_pools.side_effect = _stale_once_sent
    await button.async_press()
    coordinator.api.query.assert_awaited_once_with(
        "pool.scrub.scrub", ["tank", "PAUSE"]
    )
    assert coordinator.async_refresh_pools.await_count == 2
    assert "could not re-read the pools" in caplog.text


async def test_scrub_lock_is_released_after_a_failed_press() -> None:
    """A press that fails must not block the next one."""
    button = _make_scrub_button(data=_TASK, key="scrub_stop", pool=_RUNNING)
    lock = button.coordinator.scrub_lock
    held: list[bool] = []
    results = iter([None, 123])  # TrueNAS refuses the first STOP

    async def _send(_method: str, _params: list) -> int | None:
        held.append(lock.locked())
        return next(results)

    button.coordinator.api.query.side_effect = _send
    with pytest.raises(HomeAssistantError) as exc_info:
        await button.async_press()
    assert exc_info.value.translation_key == "scrub_failed"
    assert not lock.locked()
    async with asyncio.timeout(1):
        await button.async_press()
    # Both actions were sent while holding the lock.
    assert held == [True, True]


async def test_scrub_control_buttons_do_not_overlap() -> None:
    """Stop and resume pressed together run one after the other (#204)."""
    stop = _make_scrub_button(data=_TASK, key="scrub_stop", pool=_PAUSED)
    coordinator = stop.coordinator
    resume = TrueNASPoolScrubButton(
        coordinator, _SCRUB_DESCRIPTIONS["scrub_resume"], "t1"
    )
    pool = coordinator.data["pool"]["guid1"]

    async def _send(_method: str, params: list) -> int:
        # Yield while the action is in flight, then let TrueNAS apply it.
        await asyncio.sleep(0)
        if params[1] == "STOP":
            pool.update(scrub_state="CANCELED", scrub_pause=None)
        return 123

    coordinator.api.query.side_effect = _send
    results = await asyncio.gather(
        stop.async_press(), resume.async_press(), return_exceptions=True
    )
    assert results[0] is None
    # Resume saw the stopped scrub and did not start a new one.
    assert isinstance(results[1], ServiceValidationError)
    coordinator.api.query.assert_awaited_once_with("pool.scrub.scrub", ["tank", "STOP"])


async def test_scrub_resume_checks_the_refreshed_state() -> None:
    """A scrub stopped on TrueNAS since the last poll must not be restarted."""
    button = _make_scrub_button(data=_TASK, key="scrub_resume", pool=_PAUSED)
    pools = button.coordinator.data["pool"]

    async def _stopped_meanwhile() -> None:
        pools["guid1"].update(scrub_state="CANCELED", scrub_pause=None)

    button.coordinator.async_refresh_pools.side_effect = _stopped_meanwhile
    with pytest.raises(ServiceValidationError):
        await button.async_press()
    button.coordinator.api.query.assert_not_awaited()


async def test_scrub_control_button_picks_the_tasks_pool() -> None:
    """The state check uses the task's pool, not just the first one."""
    button = _make_scrub_button(data=_TASK, key="scrub_pause", pool=_FINISHED)
    pools = button.coordinator.data["pool"]
    button.coordinator.data["pool"] = {"guid0": {"name": "other", **_RUNNING}, **pools}
    with pytest.raises(ServiceValidationError):
        await button.async_press()
    button.coordinator.api.query.assert_not_awaited()


def test_scrub_control_messages_exist() -> None:
    """Every state-checked scrub button has its "<key>_not_possible" message."""
    strings = json.loads(
        (
            Path(__file__).parents[1] / "custom_components/truenas_ce/strings.json"
        ).read_text(encoding="utf-8")
    )
    checked = [
        d.key
        for d in _SCRUB_DESCRIPTIONS.values()
        if d.scrub_states or d.scrub_blocked_states
    ]
    assert checked == ["scrub_run", "scrub_pause", "scrub_resume", "scrub_stop"]
    for key in checked:
        assert f"{key}_not_possible" in strings["exceptions"]


def test_statistics_cleanup_button_init_and_available() -> None:
    coordinator = make_coordinator()
    button = TrueNASStatisticsCleanupButton(coordinator)
    assert button.unique_id == "truenas-statistics_cleanup"
    assert button.available is False
    coordinator.orphaned_statistics = ["sensor.truenas_old"]
    assert button.available is True


async def test_statistics_cleanup_button_press_clears_statistics() -> None:
    coordinator = make_coordinator()
    button = TrueNASStatisticsCleanupButton(coordinator)
    await button.async_press()
    coordinator.async_clear_orphaned_statistics.assert_awaited_once()


def test_migration_rollback_button_available_follows_coordinator() -> None:
    """Availability is the coordinator's verdict (legacy entry *and* files, #201)."""
    coordinator = make_coordinator()
    button = TrueNASMigrationRollbackButton(coordinator)
    assert button.available is False
    coordinator.rollback_possible.return_value = True
    assert button.available is True


async def test_migration_rollback_button_press_raises_issue() -> None:
    coordinator = make_coordinator()
    button = TrueNASMigrationRollbackButton(coordinator)
    await button.async_press()
    coordinator.raise_migration_rollback_issue.assert_called_once()


async def test_refresh_button_press_refreshes_coordinator() -> None:
    coordinator = make_coordinator()
    button = TrueNASRefreshButton(coordinator)
    await button.async_press()
    coordinator.async_refresh.assert_awaited_once()


async def test_scrub_job_is_followed_without_holding_the_lock(
    _scrub_job: AsyncMock,
) -> None:
    """Waiting for the job must not block a Stop or Pause press behind the lock."""
    button = _make_scrub_button(data=_TASK)
    button.coordinator.api.query.return_value = 123
    lock_held_while_following: list[bool] = []

    async def follow(*_args: object, **_kwargs: object) -> dict:
        lock_held_while_following.append(button.coordinator.scrub_lock.locked())
        return {"id": 123, "state": "SUCCESS"}

    _scrub_job.side_effect = follow
    await button.async_press()
    assert lock_held_while_following == [False]
    button.coordinator.set_optimistic_running.assert_called_once_with("scrub", 5)
