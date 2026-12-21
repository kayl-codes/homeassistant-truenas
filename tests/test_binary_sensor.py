"""Unit tests for binary_sensor.py."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from _fakes import make_coordinator
from homeassistant.exceptions import HomeAssistantError

from custom_components.truenas_ce.binary_sensor import (
    TrueNASAppBinarySensor,
    TrueNASBinarySensor,
    TrueNASContainerBinarySensor,
    TrueNASServiceBinarySensor,
    TrueNASVMBinarySensor,
)
from custom_components.truenas_ce.binary_sensor_types import (
    SENSOR_TYPES,
    TrueNASBinarySensorEntityDescription,
)
from custom_components.truenas_ce.const import (
    CONTAINER_STOP_OPTIONS,
    VIRT_INSTANCE_STOP_OPTIONS,
)

_DESC = TrueNASBinarySensorEntityDescription(
    key="k", name="N", data_path="vm", data_is_on="running"
)


def _make(cls, data: dict, path: str = "vm"):
    description = TrueNASBinarySensorEntityDescription(
        key="k", name="N", data_path=path, data_is_on="running"
    )
    coordinator = make_coordinator(data={path: {"o1": data}})
    return cls(coordinator, description, "o1")


def test_is_on_true() -> None:
    sensor = _make(TrueNASBinarySensor, {"running": True})
    assert sensor.is_on is True


def test_is_on_none_when_missing() -> None:
    sensor = _make(TrueNASBinarySensor, {})
    assert sensor.is_on is None


def test_icon_always_none() -> None:
    """Icons are resolved via icons.json translations, not a backend property."""
    sensor = _make(TrueNASBinarySensor, {"running": True})
    assert sensor.icon is None


# ---------------------------
#   TrueNASVMBinarySensor
# ---------------------------
def _make_vm(data: dict) -> TrueNASVMBinarySensor:
    return _make(TrueNASVMBinarySensor, {"id": 1, "name": "vm1", **data}, path="vm")


async def test_vm_start_invalid_state_logs_and_returns() -> None:
    vm = _make_vm({})
    vm.coordinator.api.query.return_value = {"status": {}}
    await vm.start()
    vm.coordinator.api.query.assert_awaited_once()


async def test_vm_start_not_stopped_returns() -> None:
    vm = _make_vm({})
    vm.coordinator.api.query.return_value = {"status": {"state": "RUNNING"}}
    await vm.start()
    vm.coordinator.api.query.assert_awaited_once_with("vm.get_instance", [1])


async def test_vm_start_success() -> None:
    vm = _make_vm({})
    vm.coordinator.api.query.side_effect = [{"status": {"state": "STOPPED"}}, None]
    await vm.start(overcommit=True)
    assert vm.coordinator.api.query.await_count == 2
    vm.coordinator.api.query.assert_awaited_with("vm.start", [1, {"overcommit": True}])


async def test_vm_stop_invalid_state_logs_and_returns() -> None:
    vm = _make_vm({})
    vm.coordinator.api.query.return_value = None
    await vm.stop()
    vm.coordinator.api.query.assert_awaited_once()


async def test_vm_stop_not_running_returns() -> None:
    vm = _make_vm({})
    vm.coordinator.api.query.return_value = {"status": {"state": "STOPPED"}}
    await vm.stop()
    vm.coordinator.api.query.assert_awaited_once()


async def test_vm_stop_success() -> None:
    vm = _make_vm({})
    vm.coordinator.api.query.side_effect = [{"status": {"state": "RUNNING"}}, None]
    await vm.stop()
    vm.coordinator.api.query.assert_awaited_with(
        "vm.stop", [1, {"force": False, "force_after_timeout": True}]
    )


async def test_vm_stop_force() -> None:
    vm = _make_vm({})
    vm.coordinator.api.query.side_effect = [{"status": {"state": "RUNNING"}}, None]
    await vm.stop(force=True)
    vm.coordinator.api.query.assert_awaited_with(
        "vm.stop", [1, {"force": True, "force_after_timeout": True}]
    )


async def test_vm_restart_always_calls_and_refreshes() -> None:
    vm = _make_vm({})
    await vm.restart()
    vm.coordinator.api.query.assert_awaited_once_with("vm.restart", [1])
    vm.coordinator.async_request_refresh.assert_awaited_once()


# ---------------------------
#   TrueNASContainerBinarySensor
# ---------------------------
def _make_container(data: dict | None = None) -> TrueNASContainerBinarySensor:
    return _make(
        TrueNASContainerBinarySensor,
        {"id": "c1", "name": "ct1", **(data or {})},
        path="container",
    )


async def test_container_current_status_returns_status() -> None:
    ct = _make_container()
    ct.coordinator.api.query.return_value = [{"status": "RUNNING"}]
    assert await ct._current_status() == "RUNNING"


async def test_container_current_status_handles_query_exception() -> None:
    ct = _make_container()
    ct.coordinator.api.query.side_effect = RuntimeError("boom")
    assert await ct._current_status() is None


async def test_container_start_already_running_skips() -> None:
    ct = _make_container()
    ct.coordinator.api.query.return_value = [{"status": "RUNNING"}]
    await ct.start()
    ct.coordinator.api.query.assert_awaited_once()


async def test_container_start_success() -> None:
    ct = _make_container()
    ct.coordinator.api.query.side_effect = [[{"status": "STOPPED"}], None]
    await ct.start()
    ct.coordinator.api.query.assert_awaited_with("virt.instance.start", ["c1"])
    ct.coordinator.async_request_refresh.assert_awaited_once()


async def test_container_stop_not_running_skips() -> None:
    ct = _make_container()
    ct.coordinator.api.query.return_value = [{"status": "STOPPED"}]
    await ct.stop()
    ct.coordinator.api.query.assert_awaited_once()


async def test_container_stop_success() -> None:
    ct = _make_container()
    ct.coordinator.api.query.side_effect = [[{"status": "RUNNING"}], None]
    await ct.stop()
    ct.coordinator.api.query.assert_awaited_with(
        "virt.instance.stop", ["c1", VIRT_INSTANCE_STOP_OPTIONS]
    )
    ct.coordinator.async_request_refresh.assert_awaited_once()


async def test_container_restart_always_calls_and_refreshes() -> None:
    ct = _make_container()
    await ct.restart()
    ct.coordinator.api.query.assert_awaited_once_with(
        "virt.instance.restart", ["c1", VIRT_INSTANCE_STOP_OPTIONS]
    )
    ct.coordinator.async_request_refresh.assert_awaited_once()


# TrueNAS 26+: LXC containers under container.* (virt.* is gone)
def _make_container_v26(data: dict | None = None) -> TrueNASContainerBinarySensor:
    ct = _make_container({"id": 7, **(data or {})})
    ct.coordinator.supports_container_api.return_value = True
    return ct


async def test_container_v26_current_status_reads_nested_state() -> None:
    ct = _make_container_v26()
    ct.coordinator.api.query.return_value = [{"status": {"state": "RUNNING"}}]
    assert await ct._current_status() == "RUNNING"
    ct.coordinator.api.query.assert_awaited_once_with(
        "container.query", [[["id", "=", 7]]]
    )


async def test_container_v26_start_success() -> None:
    ct = _make_container_v26()
    ct.coordinator.api.query.side_effect = [[{"status": {"state": "STOPPED"}}], None]
    await ct.start()
    ct.coordinator.api.query.assert_awaited_with("container.start", [7])
    ct.coordinator.async_request_refresh.assert_awaited_once()


async def test_container_v26_stop_success() -> None:
    ct = _make_container_v26()
    ct.coordinator.api.query.side_effect = [[{"status": {"state": "RUNNING"}}], None]
    await ct.stop()
    ct.coordinator.api.query.assert_awaited_with(
        "container.stop", [7, CONTAINER_STOP_OPTIONS]
    )
    ct.coordinator.async_request_refresh.assert_awaited_once()


async def test_container_v26_restart_stops_then_starts() -> None:
    ct = _make_container_v26()
    await ct.restart()
    assert [c.args for c in ct.coordinator.api.query.await_args_list] == [
        ("container.stop", [7, CONTAINER_STOP_OPTIONS]),
        ("container.start", [7]),
    ]
    # The stop is a job; wait for it before starting again.
    assert ct.coordinator.api.query.await_args_list[0].kwargs == {"job": True}
    ct.coordinator.async_request_refresh.assert_awaited_once()


async def test_container_v26_restart_stop_error_prevents_start() -> None:
    ct = _make_container_v26()
    ct.coordinator.api.error = "middleware down"
    with pytest.raises(HomeAssistantError):
        await ct.restart()
    ct.coordinator.api.query.assert_awaited_once_with(
        "container.stop", [7, CONTAINER_STOP_OPTIONS], job=True
    )
    ct.coordinator.async_request_refresh.assert_not_awaited()


# ---------------------------
#   TrueNASServiceBinarySensor
# ---------------------------
def _make_service(data: dict | None = None) -> TrueNASServiceBinarySensor:
    return _make(
        TrueNASServiceBinarySensor,
        {"id": 4, "service": "ssh", **(data or {})},
        path="service",
    )


async def test_service_start_invalid_state_returns() -> None:
    svc = _make_service()
    svc.coordinator.api.query.return_value = [{}]
    await svc.start()
    svc.coordinator.api.query.assert_awaited_once()


async def test_service_start_not_stopped_returns() -> None:
    svc = _make_service()
    svc.coordinator.api.query.return_value = [{"state": "RUNNING"}]
    await svc.start()
    svc.coordinator.api.query.assert_awaited_once()


async def test_service_start_success() -> None:
    svc = _make_service()
    svc.coordinator.supports_service_control.return_value = False
    svc.coordinator.api.query.side_effect = [[{"state": "STOPPED"}], None]
    await svc.start()
    svc.coordinator.api.query.assert_awaited_with("service.start", ["ssh"])
    svc.coordinator.async_refresh.assert_awaited_once()


async def test_service_start_success_v26_uses_service_control() -> None:
    svc = _make_service()
    svc.coordinator.supports_service_control.return_value = True
    svc.coordinator.api.query.side_effect = [[{"state": "STOPPED"}], None]
    await svc.start()
    svc.coordinator.api.query.assert_awaited_with("service.control", ["START", "ssh"])
    svc.coordinator.async_refresh.assert_awaited_once()


async def test_service_stop_not_running_returns() -> None:
    svc = _make_service()
    svc.coordinator.api.query.return_value = [{"state": "STOPPED"}]
    await svc.stop()
    svc.coordinator.api.query.assert_awaited_once()


async def test_service_stop_success() -> None:
    svc = _make_service()
    svc.coordinator.supports_service_control.return_value = False
    svc.coordinator.api.query.side_effect = [[{"state": "RUNNING"}], None]
    await svc.stop()
    svc.coordinator.api.query.assert_awaited_with("service.stop", ["ssh"])
    svc.coordinator.async_refresh.assert_awaited_once()


async def test_service_stop_success_v26_uses_service_control() -> None:
    svc = _make_service()
    svc.coordinator.supports_service_control.return_value = True
    svc.coordinator.api.query.side_effect = [[{"state": "RUNNING"}], None]
    await svc.stop()
    svc.coordinator.api.query.assert_awaited_with("service.control", ["STOP", "ssh"])
    svc.coordinator.async_refresh.assert_awaited_once()


async def test_service_restart_stopped_returns() -> None:
    svc = _make_service()
    svc.coordinator.api.query.return_value = [{"state": "STOPPED"}]
    await svc.restart()
    svc.coordinator.api.query.assert_awaited_once()


async def test_service_restart_success() -> None:
    svc = _make_service()
    svc.coordinator.supports_service_control.return_value = False
    svc.coordinator.api.query.side_effect = [[{"state": "RUNNING"}], None]
    await svc.restart()
    svc.coordinator.api.query.assert_awaited_with("service.restart", ["ssh"])
    svc.coordinator.async_refresh.assert_awaited_once()


async def test_service_restart_success_v26_uses_service_control() -> None:
    svc = _make_service()
    svc.coordinator.supports_service_control.return_value = True
    svc.coordinator.api.query.side_effect = [[{"state": "RUNNING"}], None]
    await svc.restart()
    svc.coordinator.api.query.assert_awaited_with("service.control", ["RESTART", "ssh"])
    svc.coordinator.async_refresh.assert_awaited_once()


async def test_service_reload_stopped_returns() -> None:
    svc = _make_service()
    svc.coordinator.api.query.return_value = [{"state": "STOPPED"}]
    await svc.reload()
    svc.coordinator.api.query.assert_awaited_once()


async def test_service_reload_success() -> None:
    svc = _make_service()
    svc.coordinator.supports_service_control.return_value = False
    svc.coordinator.api.query.side_effect = [[{"state": "RUNNING"}], None]
    await svc.reload()
    svc.coordinator.api.query.assert_awaited_with("service.reload", ["ssh"])
    svc.coordinator.async_refresh.assert_awaited_once()


async def test_service_reload_success_v26_uses_service_control() -> None:
    svc = _make_service()
    svc.coordinator.supports_service_control.return_value = True
    svc.coordinator.api.query.side_effect = [[{"state": "RUNNING"}], None]
    await svc.reload()
    svc.coordinator.api.query.assert_awaited_with("service.control", ["RELOAD", "ssh"])
    svc.coordinator.async_refresh.assert_awaited_once()


# ---------------------------
#   TrueNASAppBinarySensor
# ---------------------------
def _make_app(data: dict | None = None) -> TrueNASAppBinarySensor:
    return _make(
        TrueNASAppBinarySensor, {"id": "a1", "name": "app1", **(data or {})}, path="app"
    )


def test_app_binary_sensor_exposes_the_status() -> None:
    description = next(desc for desc in SENSOR_TYPES if desc.key == "app")
    data = {"id": "a1", "name": "app1", "status": "stopped"}
    app = TrueNASAppBinarySensor(
        make_coordinator(data={"app": {"o1": data}}), description, "o1"
    )
    assert app.extra_state_attributes["status"] == "stopped"


async def test_app_start_invalid_state_returns() -> None:
    app = _make_app()
    app.coordinator.api.query.return_value = None
    await app.start()
    app.coordinator.api.query.assert_awaited_once()


async def test_app_start_already_running_returns() -> None:
    app = _make_app()
    app.coordinator.api.query.return_value = {"state": "RUNNING"}
    await app.start()
    app.coordinator.api.query.assert_awaited_once()


async def test_app_start_success() -> None:
    app = _make_app()
    app.coordinator.api.query.side_effect = [{"state": "STOPPED"}, None]
    await app.start()
    app.coordinator.api.query.assert_awaited_with("app.start", ["a1"])


async def test_app_stop_invalid_state_returns() -> None:
    app = _make_app()
    app.coordinator.api.query.return_value = None
    await app.stop()
    app.coordinator.api.query.assert_awaited_once()


async def test_app_stop_not_running_returns() -> None:
    app = _make_app()
    app.coordinator.api.query.return_value = {"state": "STOPPED"}
    await app.stop()
    app.coordinator.api.query.assert_awaited_once()


async def test_app_stop_success() -> None:
    app = _make_app()
    app.coordinator.api.query.side_effect = [{"state": "RUNNING"}, None]
    await app.stop()
    app.coordinator.api.query.assert_awaited_with("app.stop", ["a1"])


@pytest.mark.parametrize(
    ("action", "state"), [("start", "STOPPED"), ("stop", "RUNNING")]
)
async def test_app_action_raises_when_its_job_fails(action: str, state: str) -> None:
    app = _make_app()
    app.coordinator.api.query.side_effect = [
        {"state": state},
        5,
        [{"id": 5, "state": "FAILED", "error": "pull rate limit"}],
    ]
    with pytest.raises(HomeAssistantError) as exc_info:
        await getattr(app, action)()

    assert exc_info.value.translation_key == "action_failed"
    assert exc_info.value.translation_placeholders == {
        "action": action,
        "host": app.coordinator.host,
        "error": "pull rate limit",
    }
    app.coordinator.async_refresh.assert_awaited_once()


async def test_app_action_does_not_raise_while_its_job_still_runs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _make_app()
    app.coordinator.api.query.side_effect = [{"state": "STOPPED"}, 5]
    with patch(
        "custom_components.truenas_ce.app_jobs.async_wait_for_app_job",
        AsyncMock(return_value={"id": 5, "state": "RUNNING"}),
    ):
        await app.start()

    assert "is unknown" in caplog.text


@pytest.mark.parametrize(
    ("action", "current", "transition"),
    [("start", "STOPPED", "DEPLOYING"), ("stop", "RUNNING", "STOPPING")],
)
async def test_app_action_shows_its_transition_while_the_job_runs(
    action: str, current: str, transition: str
) -> None:
    app = _make_app()
    coordinator = app.coordinator
    coordinator.api.query.side_effect = [{"state": current}, 5]
    seen = []

    async def _wait(*_args: object) -> dict:
        seen.append(coordinator.begin_app_transition.call_args.args)
        seen.append(coordinator.end_app_transition.call_count)
        return {"id": 5, "state": "SUCCESS"}

    async def _refresh() -> None:
        # The outcome is read while the transition still shows.
        seen.append(coordinator.end_app_transition.call_count)

    coordinator.async_refresh.side_effect = _refresh

    with patch("custom_components.truenas_ce.app_jobs.async_wait_for_app_job", _wait):
        await getattr(app, action)()

    assert seen == [(app._data["id"], transition), 0, 0]
    coordinator.end_app_transition.assert_called_once_with(app._data["id"], transition)


async def test_app_action_ends_its_transition_when_waiting_is_cancelled() -> None:
    app = _make_app()
    app.coordinator.api.query.side_effect = [{"state": "STOPPED"}, 5]
    with (
        patch(
            "custom_components.truenas_ce.app_jobs.async_wait_for_app_job",
            AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await app.start()

    app.coordinator.end_app_transition.assert_called_once_with(
        app._data["id"], "DEPLOYING"
    )


async def test_app_action_without_a_job_id_only_refreshes() -> None:
    app = _make_app()
    app.coordinator.api.query.side_effect = [{"state": "STOPPED"}, None]

    await app.start()

    app.coordinator.begin_app_transition.assert_not_called()
    app.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize("jobs", [[{"id": 5, "state": "SUCCESS"}], []])
async def test_app_action_does_not_raise_without_a_failed_job(jobs: list) -> None:
    app = _make_app()
    app.coordinator.api.query.side_effect = [{"state": "STOPPED"}, 5, jobs]
    await app.start()
    app.coordinator.api.query.assert_awaited_with(
        "core.get_jobs", params=[[["id", "=", 5]]]
    )
