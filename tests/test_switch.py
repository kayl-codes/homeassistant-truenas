"""Unit tests for switch.py."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from _fakes import make_coordinator
from homeassistant.exceptions import HomeAssistantError

from custom_components.truenas_ce.switch import (
    TrueNASAppSwitch,
    TrueNASCloudsyncSwitch,
    TrueNASCronjobSwitch,
    TrueNASServiceSwitch,
    async_setup_entry,
)
from custom_components.truenas_ce.switch_types import (
    SENSOR_TYPES,
    TrueNASSwitchEntityDescription,
)

_SERVICE_DESC = TrueNASSwitchEntityDescription(
    key="service_switch", name=None, data_path="service", data_is_on="running"
)
_CLOUDSYNC_DESC = TrueNASSwitchEntityDescription(
    key="cloudsync_switch", name=None, data_path="cloudsync", data_is_on="enabled"
)
_CRONJOB_DESC = TrueNASSwitchEntityDescription(
    key="cronjob_switch", name=None, data_path="cronjob", data_is_on="enabled"
)
_APP_DESC = next(desc for desc in SENSOR_TYPES if desc.key == "app_switch")
_FOLLOW = "custom_components.truenas_ce.switch.async_follow_app_action"


def _app_switch(state: str) -> TrueNASAppSwitch:
    coordinator = make_coordinator(
        data={
            "app": {
                "a1": {
                    "id": "immich",
                    "name": "immich",
                    "state": state,
                    "status": state.lower(),
                }
            }
        }
    )
    return TrueNASAppSwitch(coordinator, _APP_DESC, "a1")


def test_service_switch_is_on_true() -> None:
    coordinator = make_coordinator(
        data={"service": {"s1": {"running": True, "service": "ssh"}}}
    )
    switch = TrueNASServiceSwitch(coordinator, _SERVICE_DESC, "s1")
    assert switch.is_on is True


def test_service_switch_is_on_false_when_missing() -> None:
    coordinator = make_coordinator(data={"service": {"s1": {"service": "ssh"}}})
    switch = TrueNASServiceSwitch(coordinator, _SERVICE_DESC, "s1")
    assert switch.is_on is False


async def test_service_switch_turn_on_calls_service_start_and_refreshes() -> None:
    coordinator = make_coordinator(data={"service": {"s1": {"service": "ssh"}}})
    switch = TrueNASServiceSwitch(coordinator, _SERVICE_DESC, "s1")
    await switch.async_turn_on()
    coordinator.api.query.assert_awaited_once_with("service.start", ["ssh"])
    coordinator.async_request_refresh.assert_awaited_once()


async def test_service_switch_turn_off_calls_service_stop_and_refreshes() -> None:
    coordinator = make_coordinator(data={"service": {"s1": {"service": "ssh"}}})
    switch = TrueNASServiceSwitch(coordinator, _SERVICE_DESC, "s1")
    await switch.async_turn_off()
    coordinator.api.query.assert_awaited_once_with("service.stop", ["ssh"])
    coordinator.async_request_refresh.assert_awaited_once()


async def test_service_switch_turn_on_v26_uses_service_control() -> None:
    coordinator = make_coordinator(data={"service": {"s1": {"service": "ssh"}}})
    coordinator.supports_service_control.return_value = True
    switch = TrueNASServiceSwitch(coordinator, _SERVICE_DESC, "s1")
    await switch.async_turn_on()
    coordinator.api.query.assert_awaited_once_with("service.control", ["START", "ssh"])
    coordinator.async_request_refresh.assert_awaited_once()


async def test_service_switch_turn_off_v26_uses_service_control() -> None:
    coordinator = make_coordinator(data={"service": {"s1": {"service": "ssh"}}})
    coordinator.supports_service_control.return_value = True
    switch = TrueNASServiceSwitch(coordinator, _SERVICE_DESC, "s1")
    await switch.async_turn_off()
    coordinator.api.query.assert_awaited_once_with("service.control", ["STOP", "ssh"])
    coordinator.async_request_refresh.assert_awaited_once()


async def test_cloudsync_switch_turn_on_calls_update_method() -> None:
    coordinator = make_coordinator(data={"cloudsync": {"c1": {"id": 3}}})
    switch = TrueNASCloudsyncSwitch(coordinator, _CLOUDSYNC_DESC, "c1")
    await switch.async_turn_on()
    coordinator.api.query.assert_awaited_once_with(
        "cloudsync.update", [3, {"enabled": True}]
    )
    coordinator.async_request_refresh.assert_awaited_once()


async def test_cloudsync_switch_turn_off_calls_update_method() -> None:
    coordinator = make_coordinator(data={"cloudsync": {"c1": {"id": 3}}})
    switch = TrueNASCloudsyncSwitch(coordinator, _CLOUDSYNC_DESC, "c1")
    await switch.async_turn_off()
    coordinator.api.query.assert_awaited_once_with(
        "cloudsync.update", [3, {"enabled": False}]
    )
    coordinator.async_request_refresh.assert_awaited_once()


async def test_cronjob_switch_turn_on_calls_update_method() -> None:
    coordinator = make_coordinator(data={"cronjob": {"j1": {"id": 9}}})
    switch = TrueNASCronjobSwitch(coordinator, _CRONJOB_DESC, "j1")
    await switch.async_turn_on()
    coordinator.api.query.assert_awaited_once_with(
        "cronjob.update", [9, {"enabled": True}]
    )
    coordinator.async_request_refresh.assert_awaited_once()


async def test_cronjob_switch_turn_off_calls_update_method() -> None:
    coordinator = make_coordinator(data={"cronjob": {"j1": {"id": 9}}})
    switch = TrueNASCronjobSwitch(coordinator, _CRONJOB_DESC, "j1")
    await switch.async_turn_off()
    coordinator.api.query.assert_awaited_once_with(
        "cronjob.update", [9, {"enabled": False}]
    )
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("RUNNING", True),
        ("DEPLOYING", True),
        ("STOPPING", False),
        ("STOPPED", False),
        ("CRASHED", False),
    ],
)
def test_app_switch_is_on_follows_the_app_state(state: str, expected: bool) -> None:
    assert _app_switch(state).is_on is expected


@pytest.mark.parametrize(
    ("method", "action", "current"),
    [
        ("async_turn_on", "start", "STOPPED"),
        ("async_turn_on", "start", "CRASHED"),
        ("async_turn_off", "stop", "RUNNING"),
        ("async_turn_off", "stop", "DEPLOYING"),
        ("async_turn_off", "stop", "CRASHED"),
    ],
)
async def test_app_switch_runs_the_job_and_follows_it(
    method: str, action: str, current: str
) -> None:
    switch = _app_switch(current)
    switch.coordinator.api.query = AsyncMock(side_effect=[{"state": current}, 42])
    with patch(_FOLLOW, AsyncMock()) as follow:
        await getattr(switch, method)()
    assert [c.args for c in switch.coordinator.api.query.await_args_list] == [
        ("app.get_instance", ["immich"]),
        (f"app.{action}", ["immich"]),
    ]
    follow.assert_awaited_once_with(switch.coordinator, "immich", action, 42)


@pytest.mark.parametrize(
    ("method", "current"),
    [
        ("async_turn_on", "RUNNING"),
        ("async_turn_on", "DEPLOYING"),
        ("async_turn_off", "STOPPED"),
        ("async_turn_off", "STOPPING"),
    ],
)
async def test_app_switch_leaves_an_app_alone_that_is_already_there(
    method: str, current: str
) -> None:
    switch = _app_switch("unknown")
    switch.coordinator.api.query = AsyncMock(return_value={"state": current})
    with patch(_FOLLOW, AsyncMock()) as follow:
        await getattr(switch, method)()
    switch.coordinator.api.query.assert_awaited_once_with(
        "app.get_instance", ["immich"]
    )
    follow.assert_not_awaited()
    switch.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize("failing_call", [1, 2])
async def test_app_switch_raises_when_truenas_rejects_a_call(
    failing_call: int,
) -> None:
    switch = _app_switch("STOPPED")
    api = switch.coordinator.api
    calls = []

    async def _query(method: str, params: list) -> object:
        calls.append(method)
        api.error = "boom" if len(calls) == failing_call else ""
        return None if api.error else {"state": "STOPPED"}

    api.query = _query
    with patch(_FOLLOW, AsyncMock()) as follow, pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    assert len(calls) == failing_call
    follow.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "reported", "pending", "action"),
    [
        ("async_turn_off", "STOPPED", "DEPLOYING", "stop"),
        ("async_turn_on", "RUNNING", "STOPPING", "start"),
        # A repeated call: the pending job may still fail.
        ("async_turn_on", "DEPLOYING", "DEPLOYING", "start"),
        ("async_turn_off", "STOPPED", "STOPPING", "stop"),
    ],
)
async def test_app_switch_does_not_skip_while_its_own_job_is_pending(
    method: str, reported: str, pending: str, action: str
) -> None:
    switch = _app_switch(pending)
    switch.coordinator.app_transition.return_value = pending
    switch.coordinator.api.query = AsyncMock(side_effect=[{"state": reported}, 42])

    with patch(_FOLLOW, AsyncMock()) as follow:
        await getattr(switch, method)()

    switch.coordinator.app_transition.assert_called_once_with("immich")
    switch.coordinator.api.query.assert_awaited_with(f"app.{action}", ["immich"])
    follow.assert_awaited_once_with(switch.coordinator, "immich", action, 42)


async def test_every_switch_description_has_a_class_in_the_dispatcher() -> None:
    with patch(
        "custom_components.truenas_ce.switch.setup_entities", AsyncMock()
    ) as setup:
        await async_setup_entry(None, None, None)
    dispatcher = setup.await_args.args[2]
    assert {desc.func for desc in SENSOR_TYPES} <= set(dispatcher)


def test_app_switch_is_named_after_the_app() -> None:
    switch = _app_switch("CRASHED")
    assert switch.name == "immich"
    assert switch.unique_id.endswith("-app_switch-immich")
    assert switch.extra_state_attributes["status"] == "crashed"


@pytest.mark.parametrize("response", [None, []])
async def test_app_switch_still_starts_when_the_app_state_is_unreadable(
    response: object,
) -> None:
    switch = _app_switch("STOPPED")
    switch.coordinator.api.query = AsyncMock(side_effect=[response, 42])
    with patch(_FOLLOW, AsyncMock()) as follow:
        await switch.async_turn_on()
    switch.coordinator.api.query.assert_awaited_with("app.start", ["immich"])
    follow.assert_awaited_once_with(switch.coordinator, "immich", "start", 42)


async def test_app_switch_raises_when_the_job_fails() -> None:
    switch = _app_switch("STOPPED")
    failed = {"id": 42, "state": "FAILED", "error": "boom"}
    switch.coordinator.api.query = AsyncMock(
        side_effect=[{"state": "STOPPED"}, 42, [failed]]
    )
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
