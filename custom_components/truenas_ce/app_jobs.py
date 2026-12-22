"""Follow TrueNAS app jobs (start, stop, upgrade) to their outcome.

The ``app.*`` methods that change an app are middleware jobs: the call returns a
job id as soon as TrueNAS accepted it, and whether it worked is only known from
``core.get_jobs``.
"""

from __future__ import annotations

import asyncio
from logging import getLogger
from time import monotonic
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .api import SECRET_SCRUB_FILTER, TrueNASAPI
from .const import (
    APP_ACTION_JOB_TIMEOUT,
    APP_UPDATE_JOB_ACTIVE_STATES,
    APP_UPDATE_JOB_POLL_INTERVAL,
    DOMAIN,
)
from .coordinator import TrueNASCoordinator

_LOGGER = getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)

_GET_JOBS = "core.get_jobs"
_TRACEBACK_MARKER = "Traceback (most recent call last):"
_EXCEPTION_SUFFIXES = ("Error", "Exception")
# State shown for an app while the job of a user action runs.
_TRANSITION_STATES: dict[str, str] = {"start": "DEPLOYING", "stop": "STOPPING"}
# Methods that change what an app is doing; their first argument is the app name.
_APP_CHANGE_METHODS: frozenset[str] = frozenset(
    {
        "app.delete",
        "app.redeploy",
        "app.rollback",
        "app.start",
        "app.stop",
        "app.update",
        "app.upgrade",
    }
)


def summarize_job_error(error: Any) -> str:
    """Reduce a TrueNAS job error to a human-readable reason.

    Failed chart migrations embed a full Python traceback. Keep the leading
    context (e.g. "[EFAULT] Failed to execute 'x' migration") and the message
    of the final exception line; plain errors are returned unchanged.
    """
    text = str(error or "").strip()
    head, marker, tail = text.partition(_TRACEBACK_MARKER)
    if not marker:
        return text

    head = head.strip().rstrip(":").strip()
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    # The exception message starts at the last "SomeError: ..." line and may
    # continue over further lines; fall back to the very last line.
    reason = lines[-1] if lines else ""
    for index in range(len(lines) - 1, -1, -1):
        if message := _exception_message(lines[index]):
            reason = " ".join([message, *lines[index + 1 :]])
            break
    return f"{head}: {reason}" if head and reason else head or reason


def _exception_message(line: str) -> str | None:
    """Return the message of a final traceback line, else ``None``.

    Matches e.g. "Exception: <reason>" or "middlewared.CallError: <reason>".
    """
    name, sep, message = line.partition(":")
    message = message.strip()
    if (
        sep
        and message
        and name.endswith(_EXCEPTION_SUFFIXES)
        and name.replace(".", "_").isidentifier()
    ):
        return message
    return None


async def async_wait_for_app_job(
    api: TrueNASAPI,
    job_id: int,
    max_wait: int = APP_ACTION_JOB_TIMEOUT,
    label: str = "app job",
) -> dict[str, Any] | None:
    """Poll a job until it ends and return it.

    ``label`` names the job in log messages.

    A job that is still active after ``max_wait`` s is returned in that state.
    Returns ``None`` if TrueNAS no longer reports the job or cannot be asked;
    a failed lookup is retried until then.
    """
    deadline = monotonic() + max_wait
    job = None  # the last state read, kept if a later lookup fails
    while True:
        jobs = await api.query(_GET_JOBS, params=[[["id", "=", job_id]]])
        if isinstance(jobs, list):
            if not jobs or not isinstance(jobs[0], dict):
                _LOGGER.warning("TrueNAS no longer reports %s %s", label, job_id)
                return None
            job = jobs[0]
            if job.get("state") not in APP_UPDATE_JOB_ACTIVE_STATES:
                return job
        if monotonic() >= deadline:
            break
        await asyncio.sleep(APP_UPDATE_JOB_POLL_INTERVAL)
    if job is None:
        _LOGGER.warning(
            "Could not read %s %s: %s", label, job_id, api.error or "invalid response"
        )
    return job


def _changes_app(job: dict[str, Any], app_id: str) -> bool:
    """Whether the job starts, stops or changes the app ``app_id``."""
    arguments = job.get("arguments")
    return (
        job.get("method") in _APP_CHANGE_METHODS
        and isinstance(arguments, list)
        and bool(arguments)
        and str(arguments[0]) == app_id
    )


async def async_app_changed_since(
    api: TrueNASAPI, app_id: str, job_id: int
) -> bool | None:
    """Whether the app was started, stopped or changed after its start ``job_id``.

    Also ``True`` if that start job is no longer reported. Job ids begin again
    when TrueNAS restarts, so an unrelated job under the same id does not count.
    ``None`` if the job list cannot be read.
    """
    jobs = await api.query(_GET_JOBS, params=[[["id", ">=", job_id]]])
    if not isinstance(jobs, list):
        return None
    entries = [job for job in jobs if isinstance(job, dict)]
    own = next((job for job in entries if job.get("id") == job_id), None)
    if own is None or own.get("method") != "app.start" or not _changes_app(own, app_id):
        return True
    return any(job.get("id") != job_id and _changes_app(job, app_id) for job in entries)


async def async_follow_app_action(
    coordinator: TrueNASCoordinator, app_id: str, action: str, job_id: Any
) -> None:
    """Wait for the job of a user action and raise if it failed.

    ``action`` is "start" or "stop"; the app shows that transition meanwhile.
    A job that is still running or whose outcome cannot be read is only logged.
    """
    if not isinstance(job_id, int):
        _LOGGER.warning(
            "TrueNAS returned no job id for app %s on %s; its outcome is not checked",
            action,
            coordinator.host,
        )
        await coordinator.async_request_refresh()
        return
    transition = _TRANSITION_STATES[action]
    coordinator.begin_app_transition(app_id, transition)
    try:
        job = await async_wait_for_app_job(coordinator.api, job_id)
        # Not debounced, and read while the transition still shows, so the old
        # state does not flash up in between.
        await coordinator.async_refresh()
    finally:
        coordinator.end_app_transition(app_id, transition)
    if job is None or job.get("state") in APP_UPDATE_JOB_ACTIVE_STATES:
        _LOGGER.warning(
            "The outcome of app %s job %s on %s is unknown; please check the app "
            "in TrueNAS",
            action,
            job_id,
            coordinator.host,
        )
        return
    if job.get("state") == "SUCCESS":
        return
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="action_failed",
        translation_placeholders={
            "action": action,
            "host": coordinator.host,
            "error": summarize_job_error(job.get("error")) or str(job.get("state")),
        },
    )
