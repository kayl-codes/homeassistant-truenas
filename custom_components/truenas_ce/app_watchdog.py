"""Decide what the app watchdog does with a watched TrueNAS app.

A watched app that is stopped or crashed is either only reported ("monitor") or
started again ("auto start"). Auto start tries up to ``WATCHDOG_MAX_STARTS`` times,
``WATCHDOG_RETRY_INTERVAL_SEC`` apart, and then gives up until the app runs again.

This module holds only the decisions. The coordinator reads the state, asks here
what to do, and carries it out (start, Repairs, push). Nothing here talks to
Home Assistant or TrueNAS, so it can be tested directly.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .const import (
    APP_ON_STATES,
    CONF_WATCHDOG_AUTO_START_APPS,
    CONF_WATCHDOG_MONITOR_APPS,
    WATCHDOG_MAX_STARTS,
    WATCHDOG_RESTOP_WINDOW_SEC,
    WATCHDOG_RETRY_INTERVAL_SEC,
    WATCHDOG_START_ACTION_PREFIX,
)

# App states that count as "stopped" for the watchdog. STOPPING is a transition
# the user or TrueNAS started, and an unknown state is not judged at all.
_DOWN_STATES: frozenset[str] = frozenset({"STOPPED", "CRASHED"})


class WatchMode(StrEnum):
    """What the watchdog does with a watched app."""

    MONITOR = "monitor"
    AUTO_START = "auto_start"


class WatchAction(StrEnum):
    """What the coordinator should do after a decision."""

    NONE = "none"
    # Monitor mode: the app is down; raise the repair and push once.
    REPORT = "report"
    # Auto-start mode: the app is down; start it now.
    START = "start"
    # Auto-start mode: the attempts are used up; raise the repair and push once.
    GIVE_UP = "give_up"
    # The app runs again after a report or give-up; withdraw the repair.
    CLEARED = "cleared"


@dataclass
class _AppWatch:
    """Per-app bookkeeping between two polls."""

    # Starts that did not keep the app running, or were refused.
    failed_starts: int = 0
    # Monotonic time of an accepted start that is not judged yet.
    last_start: float | None = None
    # Monotonic time of the last start call, accepted or not.
    last_attempt: float | None = None
    # A repair was raised (monitor) or the attempts were given up (auto start).
    reported: bool = False


class AppWatchdog:
    """Keep the attempt counts per app and decide the next step after each poll."""

    def __init__(
        self,
        *,
        max_starts: int = WATCHDOG_MAX_STARTS,
        retry_interval: float = WATCHDOG_RETRY_INTERVAL_SEC,
        restop_window: float = WATCHDOG_RESTOP_WINDOW_SEC,
    ) -> None:
        """Store the limits; the defaults are the module constants."""
        self._max_starts = max_starts
        self._retry_interval = retry_interval
        self._restop_window = restop_window
        self._watches: dict[str, _AppWatch] = {}

    def evaluate(
        self,
        app_id: str,
        state: str | None,
        *,
        mode: WatchMode,
        busy: bool,
        now: float,
        in_grace: bool = False,
    ) -> WatchAction:
        """Return the next step for one app after a poll.

        ``busy`` means an update, a restart after a failed update, or a start or
        stop the user triggered is still running. A down app is then left alone.
        ``in_grace`` holds back auto starts shortly after setup, while TrueNAS may
        still be bringing the apps up by itself.
        """
        watch = self._watches.setdefault(app_id, _AppWatch())
        if state in APP_ON_STATES:
            return self._alive(watch, now)
        if busy or state not in _DOWN_STATES:
            return WatchAction.NONE
        if watch.last_start is not None:
            if now - watch.last_start < self._retry_interval:
                # TrueNAS may not have reported the start yet; judge it later.
                return WatchAction.NONE
            # The accepted start did not keep the app running.
            watch.failed_starts += 1
            watch.last_start = None
        if mode is WatchMode.MONITOR:
            return _report_once(watch)
        return self._auto_start(watch, now, in_grace=in_grace)

    def note_start(self, app_id: str, *, accepted: bool, now: float) -> None:
        """Record a start call: accepted by TrueNAS, or refused."""
        watch = self._watches.setdefault(app_id, _AppWatch())
        watch.last_attempt = now
        if accepted:
            watch.last_start = now
            # A new start: a stop after it is reported again, the repair was closed.
            watch.reported = False
        else:
            watch.failed_starts += 1
            watch.last_start = None

    def forget(self, app_id: str) -> None:
        """Drop the bookkeeping of an app that is no longer watched."""
        self._watches.pop(app_id, None)

    def unreport(self, app_id: str) -> None:
        """Undo a report whose side effect failed, so the next poll tries again."""
        if watch := self._watches.get(app_id):
            watch.reported = False

    def known_apps(self) -> set[str]:
        """Apps that the watchdog has judged at least once."""
        return set(self._watches)

    def _alive(self, watch: _AppWatch, now: float) -> WatchAction:
        """An app that runs resets the counts once a start has held long enough."""
        held = watch.last_start is None or now - watch.last_start >= self._restop_window
        if held:
            watch.failed_starts = 0
            watch.last_start = None
        if watch.reported:
            watch.reported = False
            return WatchAction.CLEARED
        return WatchAction.NONE

    def _auto_start(
        self, watch: _AppWatch, now: float, *, in_grace: bool
    ) -> WatchAction:
        """Start the app again, or give up once the attempts are used up."""
        if watch.reported:
            return WatchAction.NONE
        if watch.failed_starts >= self._max_starts:
            watch.reported = True
            return WatchAction.GIVE_UP
        if in_grace:
            return WatchAction.NONE
        if (
            watch.last_attempt is not None
            and now - watch.last_attempt < self._retry_interval
        ):
            return WatchAction.NONE
        return WatchAction.START


def _report_once(watch: _AppWatch) -> WatchAction:
    """Report a down app once; the repair stays until the app runs again."""
    if watch.reported:
        return WatchAction.NONE
    watch.reported = True
    return WatchAction.REPORT


def watchdog_mode(options: Mapping[str, Any], app_id: str) -> WatchMode | None:
    """Return how an app is watched, or ``None`` if it is not watched.

    The two lists are kept apart by the options flow. Auto start wins if an app
    is in both. Without a monitor list every app is watched (the default).
    """
    if app_id in _as_list(options.get(CONF_WATCHDOG_AUTO_START_APPS)):
        return WatchMode.AUTO_START
    monitored = options.get(CONF_WATCHDOG_MONITOR_APPS)
    # A missing or malformed list means every app (the warning names the option).
    if not isinstance(monitored, list) or app_id in _as_list(monitored):
        return WatchMode.MONITOR
    return None


def watchdog_start_action_id(entry_id: str, app_id: str) -> str:
    """Notification action id for "start this app" on the push of one entry."""
    return f"{WATCHDOG_START_ACTION_PREFIX}{entry_id}_{app_id}"


def _as_list(value: Any) -> list[str]:
    """Return a configured app list, tolerating a missing or malformed value."""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []
