"""Tests for the app watchdog: its decisions and how the coordinator acts on them."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.truenas_ce import coordinator as coordinator_module
from custom_components.truenas_ce.app_watchdog import (
    AppWatchdog,
    WatchAction,
    WatchMode,
    watchdog_mode,
    watchdog_start_action_id,
)
from custom_components.truenas_ce.config_flow import _settle_watchdog_lists
from custom_components.truenas_ce.const import (
    CONF_WATCHDOG_AUTO_START_APPS,
    CONF_WATCHDOG_MONITOR_APPS,
    CONF_WATCHDOG_NOTIFY,
    DOMAIN,
    ISSUE_APP_START_FAILED,
    ISSUE_APP_STOPPED,
    WATCHDOG_BOOT_GRACE_SEC,
    WATCHDOG_MAX_STARTS,
    WATCHDOG_PUSH_MAX_ATTEMPTS,
    WATCHDOG_RETRY_INTERVAL_SEC,
)
from custom_components.truenas_ce.coordinator import (
    TrueNASCoordinator,
    async_withdraw_app_watchdog_issues,
)
from custom_components.truenas_ce.repairs import async_create_fix_flow

APP = "immich"
T0 = 1000.0
INTERVAL = WATCHDOG_RETRY_INTERVAL_SEC


def _decide(
    watchdog: AppWatchdog,
    now: float,
    state: str = "STOPPED",
    *,
    mode: WatchMode = WatchMode.AUTO_START,
    busy: bool = False,
    in_grace: bool = False,
) -> WatchAction:
    return watchdog.evaluate(
        APP, state, mode=mode, busy=busy, now=now, in_grace=in_grace
    )


# ---------------------------------------------------------------------------
# Monitor mode
# ---------------------------------------------------------------------------


def test_monitor_reports_a_stopped_app_once() -> None:
    watchdog = AppWatchdog()
    first = _decide(watchdog, T0, mode=WatchMode.MONITOR)
    again = _decide(watchdog, T0 + INTERVAL, mode=WatchMode.MONITOR)

    assert first is WatchAction.REPORT
    assert again is WatchAction.NONE


def test_monitor_clears_its_report_when_the_app_runs_again() -> None:
    watchdog = AppWatchdog()
    _decide(watchdog, T0, mode=WatchMode.MONITOR)

    assert _decide(watchdog, T0 + 60, "RUNNING", mode=WatchMode.MONITOR) is (
        WatchAction.CLEARED
    )
    assert _decide(watchdog, T0 + 120, mode=WatchMode.MONITOR) is WatchAction.REPORT


def test_monitor_never_starts_the_app() -> None:
    watchdog = AppWatchdog()
    for step in range(5):
        action = _decide(watchdog, T0 + step * INTERVAL, mode=WatchMode.MONITOR)
        assert action is not WatchAction.START


@pytest.mark.parametrize("state", ["STOPPING", "UNKNOWN", None])
def test_states_that_are_not_down_are_not_judged(state: str | None) -> None:
    watchdog = AppWatchdog()

    assert _decide(watchdog, T0, state, mode=WatchMode.MONITOR) is WatchAction.NONE


def test_a_busy_app_is_left_alone() -> None:
    watchdog = AppWatchdog()

    assert _decide(watchdog, T0, busy=True) is WatchAction.NONE
    # Nothing was counted or reported while the app was busy.
    assert _decide(watchdog, T0 + 1) is WatchAction.START


# ---------------------------------------------------------------------------
# Auto-start mode
# ---------------------------------------------------------------------------


def _start(watchdog: AppWatchdog, now: float, *, accepted: bool = True) -> None:
    watchdog.note_start(APP, accepted=accepted, now=now)


def test_auto_start_retries_then_gives_up_after_the_attempts() -> None:
    """Three starts in a row that do not hold, one minute apart, then give up."""
    watchdog = AppWatchdog()
    actions = []
    now = T0
    for _ in range(WATCHDOG_MAX_STARTS):
        action = _decide(watchdog, now)
        actions.append(action)
        if action is WatchAction.START:
            _start(watchdog, now)
        now += INTERVAL

    assert actions == [WatchAction.START] * WATCHDOG_MAX_STARTS
    assert _decide(watchdog, now) is WatchAction.GIVE_UP
    assert _decide(watchdog, now + INTERVAL) is WatchAction.NONE


def test_an_accepted_start_is_not_judged_before_the_retry_interval() -> None:
    watchdog = AppWatchdog()
    assert _decide(watchdog, T0) is WatchAction.START
    _start(watchdog, T0)

    # TrueNAS may not report the new job yet: no failure is counted.
    assert _decide(watchdog, T0 + INTERVAL / 2) is WatchAction.NONE
    assert _decide(watchdog, T0 + INTERVAL) is WatchAction.START


def test_a_refused_start_counts_as_a_failed_start() -> None:
    watchdog = AppWatchdog()
    assert _decide(watchdog, T0) is WatchAction.START
    _start(watchdog, T0, accepted=False)

    assert _decide(watchdog, T0 + INTERVAL) is WatchAction.START
    # Each refused call counts once; the next poll does not count it again.
    _start(watchdog, T0 + INTERVAL, accepted=False)
    assert _decide(watchdog, T0 + 2 * INTERVAL) is WatchAction.START


def test_a_retry_waits_for_the_interval_after_the_last_attempt() -> None:
    watchdog = AppWatchdog()
    assert _decide(watchdog, T0) is WatchAction.START
    _start(watchdog, T0, accepted=False)

    assert _decide(watchdog, T0 + INTERVAL - 1) is WatchAction.NONE


def test_grace_after_setup_holds_back_the_start_but_not_the_count() -> None:
    watchdog = AppWatchdog()
    assert _decide(watchdog, T0, in_grace=True) is WatchAction.NONE
    assert _decide(watchdog, T0 + 1) is WatchAction.START


def test_an_app_that_runs_long_enough_gets_its_attempts_back() -> None:
    watchdog = AppWatchdog(restop_window=600)
    _decide(watchdog, T0)
    _start(watchdog, T0)
    _decide(watchdog, T0 + INTERVAL)  # judged: the start did not hold once
    _start(watchdog, T0 + INTERVAL)
    # Runs past the restop window, so the start counts as held.
    assert _decide(watchdog, T0 + 700, "RUNNING") is WatchAction.NONE
    # A later stop starts a fresh series of attempts.
    assert _decide(watchdog, T0 + 800) is WatchAction.START


def test_a_stop_within_the_restop_window_counts_as_a_failed_start() -> None:
    watchdog = AppWatchdog(max_starts=1, restop_window=600)
    assert _decide(watchdog, T0) is WatchAction.START
    _start(watchdog, T0)
    # Running, but not for the whole restop window: the start is not held yet.
    assert _decide(watchdog, T0 + 100, "RUNNING") is WatchAction.NONE

    # Stopped again 200 s after the start: that counts, and the one attempt is used.
    assert _decide(watchdog, T0 + 200) is WatchAction.GIVE_UP


def test_giving_up_is_reported_once_and_cleared_when_the_app_runs() -> None:
    watchdog = AppWatchdog(max_starts=1)
    assert _decide(watchdog, T0) is WatchAction.START
    _start(watchdog, T0, accepted=False)

    assert _decide(watchdog, T0 + INTERVAL) is WatchAction.GIVE_UP
    assert _decide(watchdog, T0 + 2 * INTERVAL) is WatchAction.NONE
    assert _decide(watchdog, T0 + 3 * INTERVAL, "RUNNING") is WatchAction.CLEARED


def test_forget_drops_the_counts_of_an_app() -> None:
    watchdog = AppWatchdog(max_starts=1)
    _decide(watchdog, T0)
    _start(watchdog, T0, accepted=False)
    watchdog.forget(APP)

    assert _decide(watchdog, T0 + INTERVAL) is WatchAction.START


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


def test_every_app_is_monitored_until_the_lists_are_chosen() -> None:
    assert watchdog_mode({}, APP) is WatchMode.MONITOR


def test_an_app_outside_the_monitor_list_is_not_watched() -> None:
    options = {CONF_WATCHDOG_MONITOR_APPS: ["plex"]}

    assert watchdog_mode(options, APP) is None
    assert watchdog_mode(options, "plex") is WatchMode.MONITOR


def test_auto_start_list_selects_auto_start() -> None:
    options = {
        CONF_WATCHDOG_MONITOR_APPS: [APP],
        CONF_WATCHDOG_AUTO_START_APPS: [APP],
    }

    assert watchdog_mode(options, APP) is WatchMode.AUTO_START


def test_malformed_lists_fall_back_to_every_app_being_watched() -> None:
    options = {CONF_WATCHDOG_MONITOR_APPS: "immich", CONF_WATCHDOG_AUTO_START_APPS: 3}

    assert watchdog_mode(options, APP) is WatchMode.MONITOR


def test_an_app_started_automatically_leaves_the_monitor_list() -> None:
    settled = _settle_watchdog_lists(
        {
            CONF_WATCHDOG_MONITOR_APPS: [APP, "plex"],
            CONF_WATCHDOG_AUTO_START_APPS: [APP],
        },
        [APP, "plex"],
        {},
    )

    # Every other app is watched by default, so no list is stored.
    assert CONF_WATCHDOG_MONITOR_APPS not in settled
    assert settled[CONF_WATCHDOG_AUTO_START_APPS] == [APP]


def test_monitoring_every_app_stores_no_list() -> None:
    settled = _settle_watchdog_lists(
        {CONF_WATCHDOG_MONITOR_APPS: [APP, "plex"], CONF_WATCHDOG_AUTO_START_APPS: []},
        [APP, "plex"],
        {},
    )

    assert CONF_WATCHDOG_MONITOR_APPS not in settled


def test_a_cleared_monitor_list_is_kept_when_apps_are_known() -> None:
    settled = _settle_watchdog_lists(
        {CONF_WATCHDOG_MONITOR_APPS: [], CONF_WATCHDOG_AUTO_START_APPS: []},
        [APP],
        {CONF_WATCHDOG_MONITOR_APPS: [APP]},
    )

    assert settled[CONF_WATCHDOG_MONITOR_APPS] == []


def test_start_action_id_is_per_entry_and_app() -> None:
    assert watchdog_start_action_id("e1", APP) == "TRUENAS_START_APP_e1_immich"
    assert watchdog_start_action_id("e2", APP) != watchdog_start_action_id("e1", APP)


# ---------------------------------------------------------------------------
# Coordinator: carrying the decisions out
# ---------------------------------------------------------------------------


def _coordinator(
    options: dict[str, Any], apps: dict[str, dict[str, Any]]
) -> TrueNASCoordinator:
    """A coordinator without its hass-dependent __init__, with the watchdog wired."""
    coord = TrueNASCoordinator.__new__(TrueNASCoordinator)
    coord.config_entry = SimpleNamespace(entry_id="e1", options=options)
    coord.host = "truenas.test"
    coord.hass = MagicMock()
    coord.hass.services.async_call = AsyncMock()
    coord.api = MagicMock()
    coord.api.query = AsyncMock(return_value=42)
    coord.api.error = None
    coord.async_request_refresh = AsyncMock()
    coord.ds = {"app": apps}
    coord.app_watchdog = AppWatchdog()
    coord._app_restart_holds = {}
    coord._pending_watchdog_pushes = {}
    coord._app_transitions = {}
    # No boot grace: the watchdog acts from the first poll in these tests.
    coord._watchdog_started = float("-inf")
    coord._app_fresh = True
    coord.api.connected = MagicMock(return_value=True)
    return coord


def _down_app(**overrides: Any) -> dict[str, Any]:
    app: dict[str, Any] = {"reported_state": "STOPPED", "update_jobid": 0}
    app.update(overrides)
    return app


async def test_monitor_mode_raises_a_fixable_repair_and_pushes_once() -> None:
    coord = _coordinator(
        {CONF_WATCHDOG_NOTIFY: ["notify.mobile_app_phone"]},
        {APP: _down_app()},
    )
    with patch.object(coordinator_module, "ir") as ir:
        ir.async_get.return_value.async_get_issue.return_value = None
        await coord._async_run_app_watchdog()
        await coord._async_run_app_watchdog()

    ir.async_create_issue.assert_called_once()
    issue = ir.async_create_issue.call_args
    assert issue.args[2] == f"{ISSUE_APP_STOPPED}_e1_{APP}"
    assert issue.kwargs["is_fixable"] is True
    coord.hass.services.async_call.assert_awaited_once()
    domain, service, payload = coord.hass.services.async_call.await_args.args[:3]
    assert (domain, service) == ("notify", "mobile_app_phone")
    assert payload["data"]["actions"][0]["action"] == watchdog_start_action_id(
        "e1", APP
    )
    coord.api.query.assert_not_awaited()


async def test_auto_start_mode_starts_the_app_and_gives_up_with_a_repair() -> None:
    coord = _coordinator(
        {CONF_WATCHDOG_AUTO_START_APPS: [APP]},
        {APP: _down_app()},
    )
    coord.api.query = AsyncMock(return_value=None)  # every start refused
    with (
        patch.object(coordinator_module, "ir") as ir,
        patch.object(coordinator_module, "time") as clock,
    ):
        clock.monotonic.return_value = T0
        await coord._async_run_app_watchdog()
        assert coord.api.query.await_args.args == ("app.start", [APP])
        for step in range(1, WATCHDOG_MAX_STARTS + 2):
            clock.monotonic.return_value = T0 + step * INTERVAL
            await coord._async_run_app_watchdog()

    keys = [call.args[2] for call in ir.async_create_issue.call_args_list]
    assert keys == [f"{ISSUE_APP_START_FAILED}_e1_{APP}"]
    assert ir.async_create_issue.call_args.kwargs["is_fixable"] is False


async def test_a_busy_app_is_not_started() -> None:
    coord = _coordinator(
        {CONF_WATCHDOG_AUTO_START_APPS: [APP]},
        {APP: _down_app(update_jobid=7)},
    )
    await coord._async_run_app_watchdog()

    coord.api.query.assert_not_awaited()


async def test_a_restart_hold_keeps_the_app_for_the_restart() -> None:
    coord = _coordinator({CONF_WATCHDOG_AUTO_START_APPS: [APP]}, {APP: _down_app()})
    coord.begin_app_restart(APP)
    coord.begin_app_restart(APP)

    await coord._async_run_app_watchdog()
    coord.end_app_restart(APP)
    await coord._async_run_app_watchdog()
    coord.api.query.assert_not_awaited()

    coord.end_app_restart(APP)
    await coord._async_run_app_watchdog()
    coord.api.query.assert_awaited_once_with("app.start", [APP])


async def test_an_app_the_user_is_starting_is_not_started_twice() -> None:
    coord = _coordinator({CONF_WATCHDOG_AUTO_START_APPS: [APP]}, {APP: _down_app()})
    coord._app_transitions = {APP: ["DEPLOYING"]}

    await coord._async_run_app_watchdog()

    coord.api.query.assert_not_awaited()


async def test_an_unwatched_app_is_left_alone_and_its_repairs_withdrawn() -> None:
    coord = _coordinator({CONF_WATCHDOG_MONITOR_APPS: ["plex"]}, {APP: _down_app()})
    with patch.object(coordinator_module, "ir") as ir:
        await coord._async_run_app_watchdog()

    coord.api.query.assert_not_awaited()
    ir.async_create_issue.assert_not_called()
    assert ir.async_delete_issue.call_count == 2


async def test_a_failing_watchdog_does_not_fail_the_poll() -> None:
    coord = _coordinator({}, {APP: _down_app()})
    coord._judge_watched_apps = AsyncMock(side_effect=RuntimeError("boom"))

    await coord._async_run_app_watchdog()  # must not raise


async def test_tapping_the_start_button_starts_the_app() -> None:
    coord = _coordinator({}, {APP: _down_app()})

    await coord.async_handle_watchdog_notification(watchdog_start_action_id("e1", APP))
    await coord.async_handle_watchdog_notification("TRUENAS_START_APP_e1_other")

    coord.api.query.assert_awaited_once_with("app.start", [APP])


async def test_the_start_repair_parses_its_issue_and_starts_the_app() -> None:
    hass = MagicMock()
    coord = _coordinator({}, {APP: _down_app()})
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        runtime_data=coord
    )
    flow = await async_create_fix_flow(hass, f"{ISSUE_APP_STOPPED}_e1_{APP}", None)
    flow.hass = hass

    shown = await flow.async_step_init()
    assert shown["type"] == "form"
    coord.api.query.assert_not_awaited()

    result = await flow.async_step_init({})
    assert result["type"] == "create_entry"
    coord.api.query.assert_awaited_once_with("app.start", [APP])


async def test_an_app_that_disappears_loses_its_repair_and_its_counts() -> None:
    coord = _coordinator({CONF_WATCHDOG_MONITOR_APPS: [APP]}, {APP: _down_app()})
    with patch.object(coordinator_module, "ir") as ir:
        await coord._async_run_app_watchdog()
        coord.ds["app"] = {}  # TrueNAS no longer reports the app
        await coord._async_run_app_watchdog()

    deleted = {call.args[2] for call in ir.async_delete_issue.call_args_list}
    assert f"{ISSUE_APP_STOPPED}_e1_{APP}" in deleted
    assert f"{ISSUE_APP_START_FAILED}_e1_{APP}" in deleted
    assert coord.app_watchdog.known_apps() == set()


async def test_boot_grace_holds_back_the_start_only() -> None:
    coord = _coordinator({CONF_WATCHDOG_AUTO_START_APPS: [APP]}, {APP: _down_app()})
    coord._watchdog_started = 0.0
    with (
        patch.object(coordinator_module, "time") as clock,
        patch.object(coordinator_module, "ir"),
    ):
        clock.monotonic.return_value = WATCHDOG_BOOT_GRACE_SEC - 1
        await coord._async_run_app_watchdog()
        coord.api.query.assert_not_awaited()

        clock.monotonic.return_value = WATCHDOG_BOOT_GRACE_SEC + 1
        await coord._async_run_app_watchdog()
    coord.api.query.assert_awaited_once_with("app.start", [APP])


async def test_boot_grace_still_reports_a_stopped_app() -> None:
    coord = _coordinator({CONF_WATCHDOG_MONITOR_APPS: [APP]}, {APP: _down_app()})
    coord._watchdog_started = 0.0
    with (
        patch.object(coordinator_module, "time") as clock,
        patch.object(coordinator_module, "ir") as ir,
    ):
        clock.monotonic.return_value = 1.0
        await coord._async_run_app_watchdog()

    ir.async_create_issue.assert_called_once()


@pytest.mark.parametrize(
    ("urgent", "level"),
    [(False, "active"), (True, "time-sensitive")],
)
async def test_push_level_follows_urgency(urgent: bool, level: str) -> None:
    coord = _coordinator({CONF_WATCHDOG_NOTIFY: ["notify.mobile_app_p"]}, {})
    await coord._async_push_app_watchdog(APP, title="t", message="m", urgent=urgent)

    payload = coord.hass.services.async_call.await_args.args[2]
    assert payload["data"]["push"]["interruption-level"] == level
    assert payload["data"]["actions"][0]["title"] == "Start app"


async def test_bad_push_targets_are_skipped_without_error() -> None:
    coord = _coordinator(
        {CONF_WATCHDOG_NOTIFY: ["light.foo", "notify.", "notify.mobile_app_x"]}, {}
    )
    coord.hass.services.async_call = AsyncMock(
        side_effect=[HomeAssistantError("no such service"), None]
    )
    await coord._async_push_app_watchdog(APP, title="t", message="m", urgent=False)

    targets = [call.args[:2] for call in coord.hass.services.async_call.await_args_list]
    assert targets == [("notify", "mobile_app_x")]


async def test_a_push_list_that_is_not_a_list_sends_nothing() -> None:
    coord = _coordinator({CONF_WATCHDOG_NOTIFY: "notify.mobile_app_x"}, {})
    await coord._async_push_app_watchdog(APP, title="t", message="m", urgent=False)

    coord.hass.services.async_call.assert_not_awaited()


def _monitor_default(options: dict[str, Any], apps: list[str]) -> list[str]:
    from custom_components.truenas_ce.config_flow import _options_schema

    schema = _options_schema(options, apps=apps)
    for key in schema.schema:
        if key == CONF_WATCHDOG_MONITOR_APPS:
            return key.default()
    raise AssertionError("monitor key missing")


def test_monitor_list_defaults_to_every_app_until_saved() -> None:
    assert _monitor_default({}, ["a", "b"]) == ["a", "b"]


def test_a_cleared_monitor_list_stays_empty() -> None:
    assert _monitor_default({CONF_WATCHDOG_MONITOR_APPS: []}, ["a", "b"]) == []


def test_mobile_notify_services_keeps_only_mobile_apps() -> None:
    from custom_components.truenas_ce.config_flow import _mobile_notify_services

    hass = MagicMock()
    hass.services.async_services.return_value = {
        "notify": {"mobile_app_phone": None, "persistent_notification": None}
    }

    assert _mobile_notify_services(hass) == ["notify.mobile_app_phone"]


async def test_a_failing_app_does_not_stop_the_other_apps() -> None:
    coord = _coordinator(
        {CONF_WATCHDOG_MONITOR_APPS: ["a", "b"]},
        {"a": _down_app(), "b": _down_app()},
    )
    with patch.object(coordinator_module, "ir") as ir:
        ir.async_create_issue.side_effect = [RuntimeError("registry"), None]
        await coord._async_run_app_watchdog()

    issued = [call.args[2] for call in ir.async_create_issue.call_args_list]
    assert issued == [f"{ISSUE_APP_STOPPED}_e1_a", f"{ISSUE_APP_STOPPED}_e1_b"]


async def test_a_failed_app_query_judges_nothing() -> None:
    coord = _coordinator({CONF_WATCHDOG_AUTO_START_APPS: [APP]}, {APP: _down_app()})
    coord._app_fresh = False  # get_app failed this poll; the states are old

    await coord._async_run_app_watchdog()

    coord.api.query.assert_not_awaited()


async def test_no_connection_is_not_counted_as_a_refused_start() -> None:
    coord = _coordinator({CONF_WATCHDOG_AUTO_START_APPS: [APP]}, {APP: _down_app()})
    coord.api.connected = MagicMock(return_value=False)

    await coord._async_run_app_watchdog()

    coord.api.query.assert_not_awaited()
    assert coord.app_watchdog.known_apps() == {APP}


async def test_the_restart_hold_is_released_when_the_follow_up_fails() -> None:
    from custom_components.truenas_ce.update import TrueNASAppUpdate

    coord = _coordinator({}, {APP: _down_app()})
    coord.begin_app_restart(APP)

    async def failing() -> None:
        raise RuntimeError("retry crashed")

    entity = MagicMock()
    entity.coordinator = coord
    follow_up = failing()
    with pytest.raises(RuntimeError):
        await TrueNASAppUpdate._async_release_after_follow_up(entity, APP, follow_up)
    assert APP not in coord._app_restart_holds


async def test_a_repair_that_is_already_open_is_not_pushed_again() -> None:
    coord = _coordinator(
        {CONF_WATCHDOG_NOTIFY: ["notify.mobile_app_phone"]},
        {APP: _down_app()},
    )
    with patch.object(coordinator_module, "ir") as ir:
        ir.async_get.return_value.async_get_issue.return_value = object()
        await coord._async_run_app_watchdog()

    coord.hass.services.async_call.assert_not_awaited()


async def test_a_refused_start_aborts_the_start_repair() -> None:
    hass = MagicMock()
    coord = _coordinator({}, {APP: _down_app()})
    coord.api.query = AsyncMock(return_value=None)
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        runtime_data=coord
    )
    flow = await async_create_fix_flow(hass, f"{ISSUE_APP_STOPPED}_e1_{APP}", None)
    flow.hass = hass

    result = await flow.async_step_init({})

    assert result["type"] == "abort"
    assert result["reason"] == "start_refused"


async def test_a_start_repair_without_a_loaded_entry_aborts() -> None:
    hass = MagicMock()
    hass.config_entries.async_get_entry.return_value = None
    flow = await async_create_fix_flow(hass, f"{ISSUE_APP_STOPPED}_e1_{APP}", None)
    flow.hass = hass

    result = await flow.async_step_init({})

    assert result["type"] == "abort"
    assert result["reason"] == "entry_not_loaded"


def test_removing_the_entry_withdraws_its_watchdog_repairs() -> None:
    registry = MagicMock()
    registry.issues = {
        (DOMAIN, f"{ISSUE_APP_STOPPED}_e1_a"): None,
        (DOMAIN, f"{ISSUE_APP_START_FAILED}_e1_b"): None,
        (DOMAIN, f"{ISSUE_APP_STOPPED}_e2_a"): None,
        (DOMAIN, "statistics_orphaned_e1"): None,
    }
    with patch.object(coordinator_module, "ir") as ir:
        ir.async_get.return_value = registry
        async_withdraw_app_watchdog_issues(MagicMock(), "e1")

    deleted = {call.args[2] for call in ir.async_delete_issue.call_args_list}
    assert deleted == {f"{ISSUE_APP_STOPPED}_e1_a", f"{ISSUE_APP_START_FAILED}_e1_b"}


async def test_malformed_watchdog_options_are_reported_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _coordinator({CONF_WATCHDOG_MONITOR_APPS: "immich"}, {APP: _down_app()})

    with caplog.at_level("WARNING"):
        await coord._async_run_app_watchdog()
        await coord._async_run_app_watchdog()

    warnings = [
        r for r in caplog.records if CONF_WATCHDOG_MONITOR_APPS in r.getMessage()
    ]
    assert len(warnings) == 1


@pytest.mark.parametrize(
    ("stored", "expected"),
    [({}, None), ({CONF_WATCHDOG_MONITOR_APPS: []}, [])],
)
def test_without_known_apps_an_unset_monitor_list_stays_unset(
    stored: dict[str, Any], expected: list[str] | None
) -> None:
    settled = _settle_watchdog_lists(
        {CONF_WATCHDOG_MONITOR_APPS: [], CONF_WATCHDOG_AUTO_START_APPS: []},
        [],
        stored,
    )

    assert settled.get(CONF_WATCHDOG_MONITOR_APPS) == expected


async def test_a_give_up_is_pushed_once_as_urgent() -> None:
    coord = _coordinator(
        {
            CONF_WATCHDOG_AUTO_START_APPS: [APP],
            CONF_WATCHDOG_NOTIFY: ["notify.mobile_app_p"],
        },
        {APP: _down_app()},
    )
    coord.app_watchdog = AppWatchdog(max_starts=1)
    coord.api.query = AsyncMock(return_value=None)  # every start refused
    with patch.object(coordinator_module, "ir") as ir:
        registry = ir.async_get.return_value
        registry.async_get_issue.return_value = None
        await coord._async_run_app_watchdog()  # the start is refused: no push yet
        await coord._async_run_app_watchdog()  # attempts used up: the give-up push
        registry.async_get_issue.return_value = object()
        await coord._async_run_app_watchdog()  # the repair is open: no second push

    payload = coord.hass.services.async_call.await_args.args[2]
    assert payload["data"]["push"]["interruption-level"] == "time-sensitive"
    assert coord.hass.services.async_call.await_count == 1


@pytest.mark.parametrize(
    "options",
    [
        {CONF_WATCHDOG_AUTO_START_APPS: "immich"},
        {CONF_WATCHDOG_NOTIFY: 3},
        {CONF_WATCHDOG_MONITOR_APPS: [APP, 7]},
    ],
)
async def test_each_malformed_watchdog_option_is_reported(
    caplog: pytest.LogCaptureFixture, options: dict[str, Any]
) -> None:
    coord = _coordinator(options, {})
    with caplog.at_level("WARNING"):
        await coord._async_run_app_watchdog()

    assert any(next(iter(options)) in r.getMessage() for r in caplog.records)


async def test_valid_watchdog_options_are_not_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord = _coordinator(
        {
            CONF_WATCHDOG_MONITOR_APPS: [APP],
            CONF_WATCHDOG_AUTO_START_APPS: ["plex"],
            CONF_WATCHDOG_NOTIFY: ["notify.mobile_app_p"],
        },
        {},
    )
    with caplog.at_level("WARNING"):
        await coord._async_run_app_watchdog()

    assert not [r for r in caplog.records if "App watchdog ignores" in r.getMessage()]


async def test_a_failed_push_is_sent_again_on_the_next_poll() -> None:
    coord = _coordinator(
        {
            CONF_WATCHDOG_MONITOR_APPS: [APP],
            CONF_WATCHDOG_NOTIFY: ["notify.mobile_app_p"],
        },
        {APP: _down_app()},
    )
    coord.hass.services.async_call = AsyncMock(
        side_effect=[HomeAssistantError("phone offline"), None]
    )
    with patch.object(coordinator_module, "ir") as ir:
        registry = ir.async_get.return_value
        registry.async_get_issue.return_value = None  # the repair is new
        await coord._async_run_app_watchdog()
        assert set(coord._pending_watchdog_pushes) == {f"{ISSUE_APP_STOPPED}_e1_{APP}"}

        registry.async_get_issue.return_value = object()  # the repair is open now
        await coord._async_run_app_watchdog()

    assert coord.hass.services.async_call.await_count == 2
    assert coord._pending_watchdog_pushes == {}


async def test_a_retry_goes_only_to_the_target_that_failed() -> None:
    coord = _coordinator(
        {
            CONF_WATCHDOG_MONITOR_APPS: [APP],
            CONF_WATCHDOG_NOTIFY: ["notify.mobile_app_a", "notify.mobile_app_b"],
        },
        {APP: _down_app()},
    )
    coord.hass.services.async_call = AsyncMock(
        side_effect=[None, HomeAssistantError("offline"), None]
    )
    with patch.object(coordinator_module, "ir") as ir:
        registry = ir.async_get.return_value
        registry.async_get_issue.return_value = None
        await coord._async_run_app_watchdog()
        registry.async_get_issue.return_value = object()
        await coord._async_run_app_watchdog()

    services = [call.args[1] for call in coord.hass.services.async_call.await_args_list]
    assert services == ["mobile_app_a", "mobile_app_b", "mobile_app_b"]
    assert coord._pending_watchdog_pushes == {}


async def test_a_push_is_dropped_after_its_attempts() -> None:
    coord = _coordinator(
        {
            CONF_WATCHDOG_MONITOR_APPS: [APP],
            CONF_WATCHDOG_NOTIFY: ["notify.mobile_app_b"],
        },
        {APP: _down_app()},
    )
    coord.hass.services.async_call = AsyncMock(side_effect=HomeAssistantError("gone"))
    with patch.object(coordinator_module, "ir") as ir:
        registry = ir.async_get.return_value
        registry.async_get_issue.return_value = None
        await coord._async_run_app_watchdog()
        registry.async_get_issue.return_value = object()
        for _ in range(WATCHDOG_PUSH_MAX_ATTEMPTS + 2):
            await coord._async_run_app_watchdog()

    assert coord.hass.services.async_call.await_count == WATCHDOG_PUSH_MAX_ATTEMPTS
    assert coord._pending_watchdog_pushes == {}


async def test_a_repair_without_targets_is_not_kept_pending() -> None:
    coord = _coordinator({CONF_WATCHDOG_MONITOR_APPS: [APP]}, {APP: _down_app()})
    with patch.object(coordinator_module, "ir") as ir:
        ir.async_get.return_value.async_get_issue.return_value = None
        await coord._async_run_app_watchdog()

    assert coord._pending_watchdog_pushes == {}
