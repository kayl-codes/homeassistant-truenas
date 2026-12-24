"""TrueNAS update platform."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from collections.abc import Awaitable, Callable
from enum import Enum, auto
from logging import DEBUG, WARNING, getLogger
from time import monotonic
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from homeassistant.components import persistent_notification
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import SECRET_SCRUB_FILTER
from .app_jobs import (
    async_app_changed_since,
    async_wait_for_app_job,
    summarize_job_error,
)
from .const import (
    APP_RESTART_RETRY_DELAYS,
    APP_UPDATE_JOB_ACTIVE_STATES,
    APP_UPDATE_JOB_POLL_INTERVAL,
    APP_UPDATE_JOB_TIMEOUT,
    APP_UPDATE_LATE_WATCH_TIMEOUT,
    DOMAIN,
)
from .coordinator import TrueNASCoordinator
from .entity import TrueNASEntity, async_add_entities
from .release_notes import async_fetch_release_notes, release_notes_url
from .update_types import (  # noqa: F401
    SENSOR_SERVICES,
    SENSOR_TYPES,
    TrueNASUpdateEntityDescription,
)

_LOGGER = getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)
DEVICE_UPDATE = "device_update"
# Coordinator-based platform: updates are centralised, no per-entity throttling.
PARALLEL_UPDATES = 0

_APP_RUNNING = "RUNNING"
_UNKNOWN_ERROR = "unknown error"
_NO_UPDATE_DATA = "No update data available."
_UPDATE_FAILED_NOTIFY_PREFIX = "truenas_ce_app_update_failed"
# Stand-in job when TrueNAS no longer reports the upgrade job at all.
_JOB_OUTCOME_UNKNOWN: dict[str, Any] = {
    "state": "UNKNOWN",
    "error": (
        "TrueNAS no longer reports the upgrade job, so its outcome is unknown; "
        "please check the app in TrueNAS."
    ),
}

# Outcomes of the post-failure restart attempt, rendered in the notification.
_RESTART_NOT_NEEDED = "The app is still running."
_GET_APP = "app.get_instance"
_APP_RESTARTABLE_STATES: frozenset[str] = frozenset({"STOPPED", "CRASHED"})
_RESTART_TRIGGERED = (
    "The app was stopped by the failed update; a restart has been requested. "
    "Please verify in TrueNAS that it is running again."
)
_RESTART_SUCCEEDED = (
    "The app was stopped by the failed update and has been started again."
)
_RESTART_RETRY = (
    "The app was stopped by the failed update and starting it again failed:\n"
    "{reason}\n\nHome Assistant tries again in {minutes} minutes."
)
_RESTART_GAVE_UP = (
    "The app was stopped by the failed update and could not be started again:\n"
    "{reason}\n\nPlease start it manually in TrueNAS."
)
_RESTART_NOW_RUNNING = (
    "The app was stopped by the failed update and is running again now."
)
_RESTART_CHANGED = (
    "The app was stopped by the failed update and starting it again failed:\n"
    "{reason}\n\nThe app or TrueNAS was changed or restarted meanwhile, so no "
    "further attempts are made; please check the app in TrueNAS."
)
_RESTART_UNCHECKED = (
    "The app was stopped by the failed update and starting it again failed:\n"
    "{reason}\n\nThe app's state was unclear at the last attempt, so it was not "
    "started again; please check it in TrueNAS."
)
_RESTART_ABORTED = (
    "The app was stopped by the failed update and starting it again was aborted "
    "in TrueNAS, so no further attempts are made; please check the app in TrueNAS."
)
_RESTART_INTERRUPTED = (
    "Home Assistant was interrupted while bringing the app back up; please check "
    "it in TrueNAS."
)
_RESTART_ABANDONED = (
    "The app was stopped by the failed update. Home Assistant stopped trying to "
    "start it again (the integration was reloaded or an error occurred); please "
    "check it in TrueNAS."
)
_RESTART_TRANSITIONING = (
    "The app is currently {state}; please check in TrueNAS that it comes back up."
)
_RESTART_FAILED = (
    "The app was stopped by the failed update and could not be restarted "
    "automatically; please start it manually in TrueNAS."
)
_RESTART_UNKNOWN = "The app state could not be determined; please check it in TrueNAS."
_RESTART_SKIPPED_UNKNOWN = (
    "The app was left untouched because the update outcome is unknown."
)
_RESTART_SKIPPED_ADOPTED = (
    "The update was already running when Home Assistant started, so its state "
    "before the update is unknown and the app was left untouched; please check "
    "it in TrueNAS."
)
_RESTART_SKIPPED_SUPERSEDED = (
    "A newer update of the app was started meanwhile, so the app was left untouched."
)


class _Restart(NamedTuple):
    """Result of trying to bring an app back after a failed upgrade."""

    outcome: str
    # Set if TrueNAS accepted the start but its job failed; worth trying again.
    failed_job_id: int | None = None
    error: str = ""
    # Set if the start job was still active when the wait ended.
    running_job_id: int | None = None

    @property
    def needs_follow_up(self) -> bool:
        """Whether the start job still has to be followed or repeated."""
        return self.failed_job_id is not None or self.running_job_id is not None

    @property
    def is_final(self) -> bool:
        """Whether no further attempt follows: not failed and not rejected."""
        return self.failed_job_id is None and self.outcome != _RESTART_FAILED


class _Retry(Enum):
    """What to do about an app whose start job failed."""

    NOW = auto()
    LATER = auto()  # its state cannot be told right now
    RUNNING = auto()
    CHANGED = auto()


_RETRY_STOPPED: dict[_Retry, str] = {
    _Retry.RUNNING: _RESTART_NOW_RUNNING,
    _Retry.CHANGED: _RESTART_CHANGED,
}


def _retry_message(error: str, delay: int) -> str:
    """Outcome text for a failed start that is tried again after ``delay`` s."""
    return _RESTART_RETRY.format(reason=error, minutes=delay // 60)


# One DNS label: letters, digits and inner hyphens (underscore is common in
# internal names), at most 63 characters.
_HOST_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_DNS_NAME = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*\.?", re.IGNORECASE)
_NUMERIC_HOST = re.compile(r"[0-9.]+")


def _is_valid_host(host: str) -> bool:
    """Return whether ``host`` is an IP address or a syntactically valid DNS name.

    Internationalised names are checked in their punycode form. A dotted string
    of digits that is no IPv4 address (``999.999.999.999``) is not a name.
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return True
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:  # empty or over-long label
        return False
    return (
        len(ascii_host) <= 253
        and _NUMERIC_HOST.fullmatch(ascii_host) is None
        and _DNS_NAME.fullmatch(ascii_host) is not None
    )


def _http_url(value: Any) -> str | None:
    """Return ``value`` if it is an http(s) URL, else ``None``.

    TrueNAS reports a missing changelog link as ``unknown``; anything that is
    not a web link must not reach the release-notes link of the dialog.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        parts = urlsplit(text)
        # ``port`` raises for a non-numeric or out-of-range port.
        _ = parts.port
    except ValueError:  # e.g. an unterminated IPv6 literal such as "http://[::1"
        return None
    host = parts.hostname
    # Credentials in the link ("user:pass@") would be shown and sent as a link.
    is_web = (
        parts.scheme in ("http", "https")
        and "@" not in parts.netloc
        and host is not None
        and _is_valid_host(host)
    )
    return text if is_web else None


def _app_release_notes(installed: Any, summary: Any) -> str | None:
    """Render ``app.upgrade_summary`` as release notes, or ``None`` if empty.

    Shows the human versions (application plus catalog version) of the
    installed and the target release, followed by the changelog text. The
    target is preferably the latest release, which is what the install
    action upgrades to (``app_version="latest"``). TrueNAS reports a missing
    version as ``unknown``, which is never shown.
    """
    if not isinstance(summary, dict):
        return None
    target = next(
        (
            value.strip()
            for value in (
                summary.get("latest_human_version"),
                summary.get("upgrade_human_version"),
            )
            if isinstance(value, str) and value.strip() not in ("", "unknown")
        ),
        None,
    )
    changelog = summary.get("changelog")
    if changelog is not None and not isinstance(changelog, str):
        _LOGGER.debug(
            "Ignoring app upgrade changelog of unexpected type %s",
            type(changelog).__name__,
        )
    parts: list[str] = []
    if installed and installed != "unknown" and target:
        parts.append(f"`{installed}` → `{target}`")
    if isinstance(changelog, str) and changelog.strip():
        parts.append(changelog.strip())
    return "\n\n".join(parts) or None


# ---------------------------
#   async_setup_entry
# ---------------------------
async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    _async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up device tracker for TrueNAS component."""
    dispatcher = {
        "TrueNASUpdate": TrueNASUpdate,
        "TrueNASAppUpdate": TrueNASAppUpdate,
    }
    await async_add_entities(hass, config_entry, dispatcher)


# ---------------------------
#   TrueNASUpdate
# ---------------------------
class TrueNASUpdate(TrueNASEntity, UpdateEntity):
    """Define an TrueNAS Update Sensor."""

    entity_description: TrueNASUpdateEntityDescription
    TYPE = DEVICE_UPDATE
    _attr_device_class = UpdateDeviceClass.FIRMWARE

    def __init__(
        self,
        coordinator: TrueNASCoordinator,
        entity_description: TrueNASUpdateEntityDescription,
        uid: str | None = None,
    ) -> None:
        """Set up device update entity."""
        super().__init__(coordinator, entity_description, uid)

        self._attr_supported_features = UpdateEntityFeature.INSTALL
        self._attr_supported_features |= UpdateEntityFeature.PROGRESS
        self._attr_supported_features |= UpdateEntityFeature.RELEASE_NOTES
        self._attr_title = self.entity_description.title

    @property
    def installed_version(self) -> str | None:
        """Version installed and in use."""
        return self._data.get("version")

    @property
    def latest_version(self) -> str | None:
        """Latest version available for install."""
        return self._data.get("update_version")

    @property
    def release_url(self) -> str | None:
        """Link to the release notes of the pending version."""
        if not self._data.get("update_available"):
            return None
        version = self._data.get("update_version")
        return release_notes_url(version) if isinstance(version, str) else None

    async def async_release_notes(self) -> str | None:
        """Return the TrueNAS release notes of the pending version.

        Fetched from the TrueNAS documentation only when the update dialog is
        opened. ``None`` if no update is pending.
        """
        version = self._data.get("update_version")
        if not self._data.get("update_available"):
            return None
        notes = (
            await async_fetch_release_notes(async_get_clientsession(self.hass), version)
            if isinstance(version, str)
            else None
        )
        return notes or _NO_UPDATE_DATA

    async def options_updated(self) -> None:
        """No action needed."""

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install the latest available update.

        The version parameter is currently ignored; TrueNAS API only supports
        installing the latest available firmware. TrueNAS 25.10 moved this
        from "update.update" (now settings-only) to "update.run".
        """
        method = (
            "update.run" if self.coordinator.supports_update_run() else "update.update"
        )
        job_id = await self.coordinator.api.query(method, {"reboot": True})
        if job_id is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="system_update_failed",
                translation_placeholders={
                    "host": self.coordinator.host,
                    "error": str(self.coordinator.api.error or _UNKNOWN_ERROR),
                },
            )

        self._data["update_jobid"] = job_id
        await self.coordinator.async_refresh()

    @property
    def in_progress(self) -> bool:
        """Return whether an update installation is running."""
        return self._data.get("update_state") == "RUNNING"

    @property
    def update_percentage(self) -> int | None:
        """Update installation progress percentage."""
        if self._data.get("update_state") != "RUNNING":
            return None

        return int(self._data.get("update_progress", 0))


# ---------------------------
#   TrueNASAppUpdate
# ---------------------------
class TrueNASAppUpdate(TrueNASEntity, UpdateEntity):
    """Define an TrueNAS App Update Sensor."""

    entity_description: TrueNASUpdateEntityDescription
    TYPE = DEVICE_UPDATE
    # Counts handled upgrade outcomes; a restart retry of an older one gives up.
    _restart_generation = 0

    def __init__(
        self,
        coordinator: TrueNASCoordinator,
        entity_description: TrueNASUpdateEntityDescription,
        uid: str | None = None,
    ) -> None:
        """Set up device update entity."""
        super().__init__(coordinator, entity_description, uid)

        self._attr_supported_features = (
            UpdateEntityFeature.INSTALL
            | UpdateEntityFeature.PROGRESS
            | UpdateEntityFeature.BACKUP
            | UpdateEntityFeature.RELEASE_NOTES
        )
        # While > 0, install flows own their jobs (see _watch_adopted_upgrade).
        self._installs_in_flight = 0

    async def async_added_to_hass(self) -> None:
        """Watch an upgrade the coordinator adopted before this entity existed."""
        await super().async_added_to_hass()
        self._watch_adopted_upgrade()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Also watch an upgrade adopted on a later poll."""
        super()._handle_coordinator_update()
        self._watch_adopted_upgrade()

    @callback
    def _watch_adopted_upgrade(self) -> None:
        """Report the outcome of an upgrade that was running before setup.

        The coordinator re-adopts running upgrade jobs after an HA restart or
        entry reload and marks them in ``update_adopted_jobid``. The marker is
        consumed here, so the job is watched once even if the entity is
        re-added, and an install started from HA is never mistaken for one:
        while it runs, the marker is left for the install flow, which drops it
        for its own job. The app is never restarted: its state before the
        upgrade is unknown.
        """
        job_id = self._data.get("update_adopted_jobid")
        if not job_id or self._installs_in_flight:
            return
        self._data["update_adopted_jobid"] = 0
        self.coordinator.config_entry.async_create_background_task(
            self.hass,
            self._async_watch_late_upgrade(job_id, restart=False),
            f"{DOMAIN} app upgrade watch {self._data['id']}",
        )

    @property
    def installed_version(self) -> str | None:
        """Version installed and in use."""
        return self._data.get("version")

    @property
    def latest_version(self) -> str | None:
        """Latest version available for install.

        Home Assistant shows an update when latest != installed. For custom/
        compose apps there is no catalog version (latest_version is "unknown"),
        so reflect availability explicitly when an image update is pending.
        """
        installed: str | None = self._data.get("version")
        if not self._data.get("update_available"):
            return installed

        latest: str | None = self._data.get("latest_version")
        if not latest or latest in ("unknown", installed):
            return f"{installed} (image update)" if installed else "image update"
        return latest

    @property
    def release_url(self) -> str | None:
        """Link to the application's changelog, if the catalog provides one."""
        return _http_url(self._data.get("changelog_url"))

    async def async_release_notes(self) -> str | None:
        """Return the human versions and changelog of the pending update.

        Fetched on demand, when the update dialog is opened, so the regular
        poll does not pay for ``app.upgrade_summary``. ``None`` (no notes) if
        no update is pending or TrueNAS cannot provide a summary, e.g. for
        a custom app that only has an image update.
        """
        if not self._data.get("update_available"):
            return None
        # ``_data`` follows the coordinator and may be replaced (upgrade done,
        # app removed) while the query is in flight: read what is needed first
        # so the versions shown match the summary that was asked for.
        app_id = self._data["id"]
        installed = self._data.get("human_version")
        summary = await self.coordinator.api.query("app.upgrade_summary", [app_id])
        if not isinstance(summary, dict):
            reason = self.coordinator.api.error or (
                "no data"
                if summary is None
                else f"unexpected {type(summary).__name__} response"
            )
            _LOGGER.debug(
                "No upgrade summary for app %s on %s: %s",
                app_id,
                self.coordinator.host,
                reason,
            )
        return _app_release_notes(installed, summary)

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install an update."""
        app_data = self.coordinator.data.get("app", {}).get(str(self._data["id"]), {})
        if app_data.get("state") != _APP_RUNNING:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="app_update_not_running",
                translation_placeholders={
                    "app": str(self._data["id"]),
                    "state": str(app_data.get("state") or "unknown"),
                },
            )

        self._installs_in_flight += 1
        try:
            await self._async_install_upgrade(backup)
        finally:
            self._installs_in_flight -= 1
            # An upgrade adopted meanwhile that is not ours is watched now.
            self._watch_adopted_upgrade()

    async def _async_install_upgrade(self, backup: bool) -> None:
        """Start the upgrade job and act on its outcome."""
        job_id = await self.coordinator.api.query(
            "app.upgrade",
            [
                self._data["id"],
                {
                    "app_version": "latest",
                    "snapshot_hostpaths": backup,
                },
            ],
        )
        if job_id is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="app_update_failed",
                translation_placeholders={
                    "app": self._data["id"],
                    "host": self.coordinator.host,
                    "error": str(self.coordinator.api.error or _UNKNOWN_ERROR),
                },
            )

        if self._data.get("update_adopted_jobid") == job_id:
            # A poll adopted our own job before we stored its id.
            self._data["update_adopted_jobid"] = 0
        self._data["update_jobid"] = job_id
        self._data["update_state"] = "RUNNING"
        self._data["update_progress"] = 0
        self._data["update_description"] = ""
        self.async_write_ha_state()

        job = await self._async_track_upgrade_job()
        if job is None and self._data.get("update_jobid"):
            # Tracking timed out while the job is still running: keep watching
            # it in the background so a late failure is still reported.
            self.coordinator.config_entry.async_create_background_task(
                self.hass,
                self._async_watch_late_upgrade(job_id),
                f"{DOMAIN} app upgrade watch {self._data['id']}",
            )
            await self.coordinator.async_request_refresh()
            return
        if job is None:
            # The coordinator's own poll/push pass saw the final state first and
            # stopped tracking; fetch the outcome so a failure is not lost.
            job = await self._async_resolve_untracked_job(job_id)
        # Re-sync versions/state from TrueNAS now that the job is done.
        await self.coordinator.async_request_refresh()

        reason = await self._async_handle_upgrade_outcome(job)
        if reason is None:
            return
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="app_update_job_failed",
            translation_placeholders={
                "app": self._data["id"],
                "host": self.coordinator.host,
                "error": reason,
            },
        )

    @property
    def _notification_id(self) -> str:
        """Stable notification id so repeated failures replace, not stack."""
        return (
            f"{_UPDATE_FAILED_NOTIFY_PREFIX}_"
            f"{self.coordinator.config_entry.entry_id}_{self._data['id']}"
        )

    async def _async_fetch_job(self, job_id: Any) -> dict[str, Any] | None:
        """Look up an upgrade job directly by id, or ``None`` if unavailable."""
        jobs = await self.coordinator.api.query(
            "core.get_jobs", params=[[["id", "=", job_id]]]
        )
        if isinstance(jobs, list) and jobs and isinstance(jobs[0], dict):
            return jobs[0]
        _LOGGER.warning(
            "Could not look up upgrade job %s for app %s on %s: %s",
            job_id,
            self._data["id"],
            self.coordinator.host,
            self.coordinator.api.error or "job not found",
        )
        return None

    async def _async_handle_upgrade_outcome(
        self, job: dict[str, Any], *, restart_skipped: str | None = None
    ) -> str | None:
        """Act on a finished upgrade job.

        Returns ``None`` on success. Otherwise notifies the user and returns
        the shortened failure reason; the app is restarted if needed only for
        a confirmed failure, never for an unknown outcome. ``restart_skipped``
        is the reason shown instead when the app must not be restarted.
        """
        # A newer outcome replaces whatever an earlier failure still retries.
        self._restart_generation += 1
        generation = self._restart_generation
        if job.get("state") == "SUCCESS":
            persistent_notification.async_dismiss(self.hass, self._notification_id)
            return None
        reason = summarize_job_error(job.get("error")) or str(
            job.get("state") or "unknown"
        )
        if job is _JOB_OUTCOME_UNKNOWN:
            # No evidence the upgrade failed: never change the app's state.
            self._notify_update_failed(
                reason, _RESTART_SKIPPED_UNKNOWN, outcome_known=False
            )
            return reason
        if restart_skipped:
            self._notify_update_failed(reason, restart_skipped)
            return reason
        target = self._data.get("latest_version")
        restart = _Restart(_RESTART_INTERRUPTED)
        app_id = self._data["id"]
        # The app watchdog leaves the app alone until this restart has ended.
        self.coordinator.begin_app_restart(app_id)
        try:
            try:
                restart = await self._async_restart_after_failed_upgrade()
            finally:
                # A newer outcome during the restart owns the notification.
                if generation == self._restart_generation:
                    self._notify_update_failed(reason, restart.outcome, target=target)
            if restart.needs_follow_up:
                self._async_start_restart_follow_up(reason, target, restart, generation)
        finally:
            self.coordinator.end_app_restart(app_id)
        return reason

    def _async_start_restart_follow_up(
        self, reason: str, target: Any, restart: _Restart, generation: int
    ) -> None:
        """Repeat a failed restart in the background, keeping the app held."""
        app_id = self._data["id"]
        # Held before the task exists, so no poll can slip in between.
        self.coordinator.begin_app_restart(app_id)
        retry = self._async_follow_restart(reason, target, restart, generation)
        follow_up = self._async_release_after_follow_up(app_id, retry)
        try:
            self.coordinator.config_entry.async_create_background_task(
                self.hass, follow_up, f"{DOMAIN} app restart retry {app_id}"
            )
        except BaseException:
            retry.close()
            follow_up.close()
            self.coordinator.end_app_restart(app_id)
            raise

    async def _async_release_after_follow_up(
        self, app_id: str, follow_up: Awaitable[None]
    ) -> None:
        """Run the follow-up and release its hold when it ends."""
        try:
            await follow_up
        finally:
            self.coordinator.end_app_restart(app_id)

    async def _async_watch_late_upgrade(
        self, job_id: Any, *, restart: bool = True
    ) -> None:
        """Report the outcome of an upgrade that outlived the install call.

        The coordinator keeps mirroring the job on every poll and clears
        ``update_jobid`` once it ends (or vanishes); the outcome is then
        handled exactly like one seen within the install call. With
        ``restart=False`` (a job adopted after setup) a failed upgrade is
        reported without restarting the app, and so is one replaced by a newer
        upgrade. Once a newer upgrade has ended too, its outcome is the one
        reported, so this job's outcome is only logged. The watch gives up
        after ``APP_UPDATE_LATE_WATCH_TIMEOUT``.
        """
        uid = str(self._data["id"])
        finished = asyncio.Event()

        @callback
        def _check_job() -> None:
            app = self.coordinator.data.get("app", {}).get(uid)
            # A newer upgrade may already be tracked: only this job counts.
            if not app or app.get("update_jobid") != job_id:
                finished.set()

        unsubscribe = self.coordinator.async_add_listener(_check_job)
        try:
            _check_job()
            async with asyncio.timeout(APP_UPDATE_LATE_WATCH_TIMEOUT):
                await finished.wait()
        except TimeoutError:
            _LOGGER.warning(
                "Upgrade job %s for app %s on %s is still running after %s s; "
                "no longer watching it, so a late failure is only logged and the "
                "app is not restarted",
                job_id,
                uid,
                self.coordinator.host,
                APP_UPDATE_LATE_WATCH_TIMEOUT,
            )
            return
        finally:
            unsubscribe()

        if uid not in self.coordinator.data.get("app", {}):
            _LOGGER.warning(
                "App %s disappeared from %s while its upgrade job %s was running; "
                "its outcome cannot be reported",
                uid,
                self.coordinator.host,
                job_id,
            )
            return
        restart_skipped = self._late_restart_skipped(job_id, restart=restart)
        job = await self._async_resolve_untracked_job(job_id)
        if job.get("state") in APP_UPDATE_JOB_ACTIVE_STATES:
            _LOGGER.warning(
                "Lost track of upgrade job %s for app %s on %s while it was still "
                "%s; its outcome cannot be reported",
                job_id,
                uid,
                self.coordinator.host,
                job.get("state"),
            )
            return
        if newer := self._newer_ended_job(job_id):
            # The newer job's outcome owns the notification and the app state.
            _LOGGER.log(
                DEBUG if job.get("state") == "SUCCESS" else WARNING,
                "Upgrade job %s for app %s on %s ended with %s after newer job %s; "
                "its outcome is only logged",
                job_id,
                uid,
                self.coordinator.host,
                job.get("state") or "unknown",
                newer,
            )
            return
        outcome = await self._async_handle_upgrade_outcome(
            job, restart_skipped=restart_skipped
        )
        if outcome is not None:
            _LOGGER.warning(
                "Upgrade job %s for app %s on %s failed while it was watched in "
                "the background; the user was notified",
                job_id,
                uid,
                self.coordinator.host,
            )

    def _newer_ended_job(self, job_id: Any) -> int | None:
        """Id of a newer upgrade job of this app that already ended, if any."""
        ended = self._data.get("update_ended_jobid")
        if isinstance(ended, int) and isinstance(job_id, int) and ended > job_id:
            return ended
        return None

    def _late_restart_skipped(self, job_id: Any, *, restart: bool) -> str | None:
        """Why a late-watched failed upgrade must not restart the app, if so."""
        newer = self._data.get("update_jobid")
        if newer and newer != job_id:
            _LOGGER.debug(
                "Upgrade job %s for app %s on %s was replaced by newer job %s",
                job_id,
                self._data["id"],
                self.coordinator.host,
                newer,
            )
            return _RESTART_SKIPPED_SUPERSEDED
        return None if restart else _RESTART_SKIPPED_ADOPTED

    async def _async_resolve_untracked_job(self, job_id: Any) -> dict[str, Any]:
        """Final outcome of a job the coordinator already stopped tracking.

        Falls back to the terminal state the coordinator recorded, so a
        transient lookup error cannot turn a successful upgrade into a failure;
        only a genuinely unknown outcome yields the ``UNKNOWN`` stand-in.
        """
        if job := await self._async_fetch_job(job_id):
            return job
        newer = self._data.get("update_jobid")
        if newer and newer != job_id:
            # The recorded state belongs to the newer job, not this one.
            return _JOB_OUTCOME_UNKNOWN
        if self._data.get("update_ended_jobid") != job_id:
            # The recorded state belongs to another (newer) job.
            return _JOB_OUTCOME_UNKNOWN
        known = str(self._data.get("update_state") or "unknown")
        if known == "unknown" or known in APP_UPDATE_JOB_ACTIVE_STATES:
            return _JOB_OUTCOME_UNKNOWN
        return {"state": known}

    async def _async_restart_after_failed_upgrade(self) -> _Restart:
        """Bring the app back up if the failed upgrade left it stopped.

        The install pre-check guarantees the app was RUNNING before the
        upgrade, so starting it again restores the pre-update state and never
        starts an app the user stopped on purpose. Apps still transitioning
        (DEPLOYING/STOPPING) are left alone.
        """
        app_id = self._data["id"]
        instance = await self.coordinator.api.query(_GET_APP, [app_id])
        if not isinstance(instance, dict) or "state" not in instance:
            _LOGGER.warning(
                "Could not determine the state of app %s on %s after its "
                "upgrade failed: %s",
                app_id,
                self.coordinator.host,
                self.coordinator.api.error or "invalid response",
            )
            return _Restart(_RESTART_UNKNOWN)
        state = str(instance["state"])
        if state == _APP_RUNNING:
            return _Restart(_RESTART_NOT_NEEDED)
        if state not in _APP_RESTARTABLE_STATES:
            return _Restart(_RESTART_TRANSITIONING.format(state=state))

        _LOGGER.warning(
            "App %s on %s is %s after its upgrade failed; starting it again",
            app_id,
            self.coordinator.host,
            state,
        )
        return await self._async_start_stopped_app()

    async def _async_start_stopped_app(self) -> _Restart:
        """Start the app and follow the start job to its outcome."""
        app_id = self._data["id"]
        job_id = await self.coordinator.api.query("app.start", [app_id])
        if job_id is None:
            error = str(self.coordinator.api.error or _UNKNOWN_ERROR)
            self._log_failed_restart(error)
            return _Restart(_RESTART_FAILED, error=error)
        job = None
        if isinstance(job_id, int):
            job = await async_wait_for_app_job(self.coordinator.api, job_id)
        else:
            _LOGGER.warning(
                "TrueNAS returned no job id for the restart of app %s on %s; its "
                "outcome is not checked",
                app_id,
                self.coordinator.host,
            )
        await self.coordinator.async_request_refresh()
        return self._start_job_result(job_id, job)

    async def _async_await_running_start(self, restart: _Restart) -> _Restart:
        """Keep following a start job that outlasted the first wait."""
        if restart.running_job_id is None:
            return restart
        job = await async_wait_for_app_job(
            self.coordinator.api,
            restart.running_job_id,
            APP_UPDATE_LATE_WATCH_TIMEOUT,
        )
        await self.coordinator.async_request_refresh()
        return self._start_job_result(restart.running_job_id, job)

    def _start_job_result(self, job_id: Any, job: dict[str, Any] | None) -> _Restart:
        """Turn the last seen state of a start job into the restart outcome."""
        if job is None:
            return _Restart(_RESTART_TRIGGERED)
        state = job.get("state")
        if state == "SUCCESS":
            return _Restart(_RESTART_SUCCEEDED)
        if state in APP_UPDATE_JOB_ACTIVE_STATES:
            return _Restart(_RESTART_TRIGGERED, running_job_id=job_id)
        error = summarize_job_error(job.get("error")) or str(state)
        self._log_failed_restart(error)
        if state == "ABORTED":
            # Somebody stopped the start on purpose; repeating it would override.
            return _Restart(_RESTART_ABORTED)
        return _Restart(
            _retry_message(error, APP_RESTART_RETRY_DELAYS[0]), job_id, error
        )

    def _log_failed_restart(self, error: Any) -> None:
        """Log that the app could not be started after its failed upgrade."""
        _LOGGER.error(
            "Failed to restart app %s on %s after its upgrade failed: %s",
            self._data["id"],
            self.coordinator.host,
            error,
        )

    async def _async_pause_before_retry(self, delay: int) -> bool:
        """Wait ``delay`` s; return whether the app was seen running meanwhile.

        The job list only shows the jobs the API key may see, so a start and
        stop by another user is noticed through the polled app state instead.
        """
        uid = str(self._data["id"])
        seen_running: list[bool] = []

        @callback
        def _check_app() -> None:
            if self.coordinator.data.get("app", {}).get(uid, {}).get("running"):
                seen_running.append(True)

        unsubscribe = self.coordinator.async_add_listener(_check_app)
        try:
            await asyncio.sleep(delay)
        finally:
            unsubscribe()
        return bool(seen_running)

    async def _async_retry_decision(
        self, failed_job_id: int, *, seen_running: bool
    ) -> _Retry:
        """Whether the failed start may be repeated now.

        Not if the app was started, stopped or changed since: repeating the
        start would then override what somebody did on purpose.
        """
        app_id = self._data["id"]
        if str(app_id) not in self.coordinator.data.get("app", {}):
            return _Retry.CHANGED
        if seen_running:
            # Somebody started it; it may have stopped again since.
            state = await self._async_app_state()
            return _Retry.RUNNING if state == _APP_RUNNING else _Retry.CHANGED
        changed = await async_app_changed_since(
            self.coordinator.api, str(app_id), failed_job_id
        )
        if changed:
            return _Retry.CHANGED
        if changed is None:
            self._log_unchecked_app()
            return _Retry.LATER
        if (state := await self._async_app_state()) is None:
            return _Retry.LATER
        if state == _APP_RUNNING:
            return _Retry.RUNNING
        if state in _APP_RESTARTABLE_STATES:
            return _Retry.NOW
        _LOGGER.info(
            "App %s on %s is %s; not starting it now",
            app_id,
            self.coordinator.host,
            state,
        )
        return _Retry.LATER

    async def _async_app_state(self) -> str | None:
        """State of the app before a retry, or ``None`` (logged) if unknown."""
        instance = await self.coordinator.api.query(_GET_APP, [self._data["id"]])
        if not isinstance(instance, dict) or "state" not in instance:
            self._log_unchecked_app()
            return None
        return str(instance["state"])

    def _log_unchecked_app(self) -> None:
        """Log why the app could not be checked before a retry."""
        _LOGGER.warning(
            "Could not check app %s on %s before trying to start it again: %s",
            self._data["id"],
            self.coordinator.host,
            self.coordinator.api.error or "invalid response",
        )

    async def _async_follow_restart(
        self, reason: str, target: Any, restart: _Restart, generation: int
    ) -> None:
        """Follow a start that has not succeeded and repeat it if it failed.

        Keeps the notification of the failed upgrade up to date, also when
        this task is cancelled or dies, until a newer upgrade outcome than
        ``generation`` replaces it.
        """

        def _report(outcome: str) -> None:
            if generation == self._restart_generation:
                self._notify_update_failed(reason, outcome, target=target)

        settled = False
        try:
            if restart.running_job_id is not None:
                restart = await self._async_await_running_start(restart)
                _report(restart.outcome)
            if restart.failed_job_id is not None:
                await self._async_retry_restart(
                    _report, restart.failed_job_id, restart.error, generation
                )
            settled = True
        finally:
            if not settled:
                _report(_RESTART_ABANDONED)

    async def _async_retry_restart(
        self,
        report: Callable[[str], None],
        failed_job_id: int,
        error: str,
        generation: int,
    ) -> None:
        """Start the app again after the pauses in ``APP_RESTART_RETRY_DELAYS``.

        Errors such as a registry's pull rate limit pass with time.
        """
        delays = APP_RESTART_RETRY_DELAYS
        for attempt, delay in enumerate(delays, start=1):
            seen_running = await self._async_pause_before_retry(delay)
            if generation != self._restart_generation:
                return
            decision = await self._async_retry_decision(
                failed_job_id, seen_running=seen_running
            )
            if stopped := _RETRY_STOPPED.get(decision):
                _LOGGER.info(
                    "No further attempts to start app %s on %s: %s",
                    self._data["id"],
                    self.coordinator.host,
                    decision.name,
                )
                report(stopped.format(reason=error))
                return
            if decision is _Retry.NOW:
                result = await self._async_await_running_start(
                    await self._async_start_stopped_app()
                )
                if result.is_final:
                    report(result.outcome)
                    return
                error = result.error
                # A rejected call has no job: the last failed one stays the anchor.
                failed_job_id = result.failed_job_id or failed_job_id
            if attempt < len(delays):
                report(_retry_message(error, delays[attempt]))
        template = _RESTART_UNCHECKED if decision is _Retry.LATER else _RESTART_GAVE_UP
        report(template.format(reason=error))

    def _notify_update_failed(
        self,
        reason: str,
        restart_outcome: str,
        *,
        outcome_known: bool = True,
        target: Any = None,
    ) -> None:
        """Tell the user why the upgrade failed and what happened to the app.

        With ``outcome_known=False`` the job vanished without a recorded
        result, so the upgrade is reported as unknown rather than failed.
        """
        name = self._data.get("name") or self._data["id"]
        target = target or self._data.get("latest_version")
        target_text = f" to version {target}" if target and target != "unknown" else ""
        if outcome_known:
            label, verdict, title = "Reason reported by TrueNAS", "failed", "failed"
        else:
            label, verdict, title = (
                "Details",
                "has an unknown outcome",
                "outcome unknown",
            )
        persistent_notification.async_create(
            self.hass,
            (
                f"The update of app **{name}**{target_text} on "
                f"{self.coordinator.host} {verdict}.\n\n"
                f"**{label}:**\n{reason}\n\n"
                f"{restart_outcome}"
            ),
            title=f"TrueNAS app update {title}: {name}",
            notification_id=self._notification_id,
        )

    async def _async_track_upgrade_job(self) -> dict[str, Any] | None:
        """Poll the running upgrade job and push progress to HA until it ends.

        Returns the final job dict, or ``None`` if the job vanished or tracking
        timed out (the coordinator keeps mirroring the job on its own cadence).
        """
        deadline = monotonic() + APP_UPDATE_JOB_TIMEOUT
        while self._data.get("update_jobid"):
            await asyncio.sleep(APP_UPDATE_JOB_POLL_INTERVAL)
            job = await self.coordinator.async_refresh_app_update_job(
                str(self._data["id"])
            )
            self.async_write_ha_state()
            if job is not None and job.get("state") not in APP_UPDATE_JOB_ACTIVE_STATES:
                return job
            if monotonic() >= deadline:
                _LOGGER.warning(
                    "Upgrade job %s for app %s is still running after %s s; "
                    "leaving progress tracking to the regular poll",
                    self._data.get("update_jobid"),
                    self._data["id"],
                    APP_UPDATE_JOB_TIMEOUT,
                )
                return None
        return None

    @property
    def in_progress(self) -> bool:
        """Return if update is in progress."""
        return bool(self._data.get("update_jobid"))

    @property
    def update_percentage(self) -> int | None:
        """Update installation progress percentage."""
        if not self.in_progress:
            return None
        return int(self._data.get("update_progress") or 0)

    @property
    def title(self) -> str | None:
        """Return the title of the entity."""
        return self._data.get("name")
