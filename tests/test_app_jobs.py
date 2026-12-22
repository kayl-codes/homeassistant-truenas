"""Unit tests for app_jobs.py."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _fakes import make_coordinator

from custom_components.truenas_ce.app_jobs import (
    async_app_changed_since,
    async_wait_for_app_job,
)

_SLEEP = "custom_components.truenas_ce.app_jobs.asyncio.sleep"


def _api(*answers: object):
    api = make_coordinator().api
    api.query = AsyncMock(side_effect=list(answers))
    return api


async def test_wait_polls_until_the_job_ended_despite_a_failed_lookup() -> None:
    done = {"id": 5, "state": "SUCCESS"}
    api = _api([{"id": 5, "state": "WAITING"}], None, [done])
    with patch(_SLEEP, AsyncMock()) as sleep:
        assert await async_wait_for_app_job(api, 5) == done
    assert sleep.await_count == 2


async def test_wait_returns_a_job_that_stays_active() -> None:
    api = _api([{"id": 5, "state": "RUNNING"}], [{"id": 5, "state": "RUNNING"}])
    with (
        patch(_SLEEP, AsyncMock()),
        patch(
            "custom_components.truenas_ce.app_jobs.monotonic",
            side_effect=[0, 1, 10_000],
        ),
    ):
        assert await async_wait_for_app_job(api, 5) == {"id": 5, "state": "RUNNING"}
    assert api.query.await_count == 2


@pytest.mark.parametrize(
    ("answer", "logged"),
    [([], "no longer reports"), (None, "Could not read app job 5: no access")],
)
async def test_wait_says_why_the_outcome_is_unknown(
    caplog: pytest.LogCaptureFixture, answer: list | None, logged: str
) -> None:
    api = _api(answer)
    api.error = "no access"
    with patch(
        "custom_components.truenas_ce.app_jobs.monotonic", side_effect=[0, 10_000]
    ):
        assert await async_wait_for_app_job(api, 5) is None
    assert logged in caplog.text


async def test_wait_names_the_job_with_the_given_label(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "custom_components.truenas_ce.app_jobs.monotonic", side_effect=[0, 10_000]
    ):
        assert await async_wait_for_app_job(_api([]), 5, label="scrub job") is None
    assert "no longer reports scrub job 5" in caplog.text
    assert "app job" not in caplog.text


_OWN = {"id": 7, "method": "app.start", "arguments": ["a1"]}


def _later(method: str, arguments: list | None) -> list[dict]:
    return [_OWN, {"id": 8, "method": method, "arguments": arguments}]


@pytest.mark.parametrize(
    ("jobs", "expected"),
    [
        (None, None),
        ([], True),
        ([{"id": 8, "method": "app.metadata.generate", "arguments": []}], True),
        ([_OWN], False),
        # Job ids start over after a TrueNAS restart.
        ([{**_OWN, "arguments": ["a2"]}], True),
        ([{**_OWN, "method": "app.stop"}], True),
        (_later("app.stop", ["a2"]), False),
        (_later("app.query", ["a1"]), False),
        (_later("app.stop", []), False),
        (_later("app.stop", None), False),
        (_later("app.delete", ["a1"]), True),
        (_later("app.redeploy", ["a1"]), True),
        (_later("app.rollback", ["a1"]), True),
        (_later("app.start", ["a1"]), True),
        (_later("app.stop", ["a1"]), True),
        (_later("app.update", ["a1"]), True),
        (_later("app.upgrade", ["a1"]), True),
    ],
)
async def test_app_changed_since(jobs: list | None, expected: bool | None) -> None:
    api = _api(jobs)
    assert await async_app_changed_since(api, "a1", 7) is expected
    api.query.assert_awaited_once_with("core.get_jobs", params=[[["id", ">=", 7]]])


async def test_wait_keeps_the_running_job_when_the_last_lookup_fails() -> None:
    running = {"id": 3, "state": "RUNNING"}
    api = MagicMock()
    api.query = AsyncMock(side_effect=[[running], None])
    with (
        patch(
            "custom_components.truenas_ce.app_jobs.monotonic",
            side_effect=[0, 0, 10],
        ),
        patch("custom_components.truenas_ce.app_jobs.asyncio.sleep", AsyncMock()),
    ):
        assert await async_wait_for_app_job(api, 3, 5) == running
