"""TrueNAS button platform."""

from __future__ import annotations

from logging import getLogger
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import SECRET_SCRUB_FILTER
from .app_jobs import async_wait_for_app_job, summarize_job_error
from .button_types import (  # noqa: F401
    SENSOR_SERVICES,
    SENSOR_TYPES,
    TrueNASButtonEntityDescription,
)
from .const import (
    API_POOL_SCRUB_SCRUB,
    API_ZPOOL_SCRUB_RUN,
    APP_UPDATE_JOB_ACTIVE_STATES,
    BUTTON_MIGRATION_ROLLBACK,
    BUTTON_STATISTICS_CLEANUP,
    BUTTON_SYSTEM_REFRESH,
    DOMAIN,
    LEGACY_DOMAIN,
    MIGRATION_LEGACY_ENTRY_ID,
    SCAN_FUNCTION_SCRUB,
    SCRUB_ACTION_CANCEL,
    SCRUB_ACTION_START,
    SCRUB_ACTION_STOP,
    SCRUB_JOB_TIMEOUT,
    SCRUB_STATE_SCANNING,
)
from .coordinator import TrueNASCoordinator, get_truenas_coordinator
from .entity import (
    TrueNASEntity,
    async_add_entities,
    format_device_identifier,
    format_unique_id,
    resolve_entry_identity,
)
from .helper import pool_scrub_state

_LOGGER = getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)

# Updates are centralized in the coordinator; entity actions may run unlimited.
PARALLEL_UPDATES = 0


# ---------------------------
#   async_setup_entry
# ---------------------------
async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    _async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up TrueNAS buttons."""
    dispatcher = {
        "TrueNASButton": TrueNASButton,
        "TrueNASPoolScrubButton": TrueNASPoolScrubButton,
    }
    await async_add_entities(hass, config_entry, dispatcher)

    # The orphaned-statistics cleanup button is a single diagnostic entity per
    # config entry, not tied to a TrueNAS object, so it is added directly.
    coordinator: TrueNASCoordinator | None = get_truenas_coordinator(config_entry)
    if coordinator is None:
        return
    _async_add_entities([TrueNASStatisticsCleanupButton(coordinator)])

    # On-demand data refresh: a diagnostic button that forces an immediate
    # coordinator re-poll (mirrors the system_refresh action). One per entry.
    _async_add_entities([TrueNASRefreshButton(coordinator)])

    # Migration rollback: a safe diagnostic button that only opens the Repairs
    # confirm dialog (it never rolls back directly). Created only after a
    # Community-Edition migration adopted a legacy entry — never on the original
    # "truenas" integration.
    if DOMAIN != LEGACY_DOMAIN and config_entry.data.get(MIGRATION_LEGACY_ENTRY_ID):
        _async_add_entities([TrueNASMigrationRollbackButton(coordinator)])


# ---------------------------
#   TrueNASButton
# ---------------------------
class TrueNASButton(TrueNASEntity, ButtonEntity):
    """Define a TrueNAS run button (one-tap trigger for an on-demand task)."""

    entity_description: TrueNASButtonEntityDescription

    async def async_press(self) -> None:
        """Trigger the configured JSON-RPC method for this object."""
        method = self.entity_description.api_method
        data_path = self.entity_description.data_path
        object_id = self._data.get("id")
        if not method or not data_path or object_id is None:
            _LOGGER.warning(
                "TrueNAS button %s has no api_method or object id; skipping",
                self.entity_id,
            )
            return

        # Trigger the run and show RUNNING immediately (re-synced on next poll).
        await self.coordinator.async_run_task(method, object_id, data_path)


# ---------------------------
#   TrueNASPoolScrubButton
# ---------------------------
class TrueNASPoolScrubButton(TrueNASButton):
    """Scrub button: sends a scrub action (start/pause/resume/stop).

    The action goes to pool.scrub.scrub, or to zpool.scrub.run on TrueNAS 27
    and later, where the former is deprecated (#268). Both act on the pool by
    name, so a scrub runs whether or not the scheduled scrub task is enabled
    -- a disabled schedule only stops TrueNAS from starting scrubs on its own,
    not a manual one (#203).

    Pause, resume and stop (#204) first check the pool's current scrub state:
    resume is START again, which on a pool without a paused scrub would
    silently begin a new one.
    """

    async def async_press(self) -> None:
        """Send this button's scrub action for the task's pool."""
        pool_name = self._data.get("pool_name")
        task_id = self._data.get("id")
        if not pool_name or task_id is None:
            _LOGGER.debug(
                "TrueNAS scrub button %s missing pool_name or task id; skipping",
                self.entity_id,
            )
            return
        # One scrub action at a time: two overlapping presses could both pass
        # the state check, and Stop followed by Resume would then start a new
        # scrub on the pool just stopped.
        async with self.coordinator.scrub_lock:
            result, start_before = await self._send_scrub_action(pool_name, task_id)
        # Following the job can take up to SCRUB_JOB_TIMEOUT s. Hold no lock
        # meanwhile, so a Stop or Pause press is not held up behind it.
        await self._finish_scrub_action(pool_name, task_id, result, start_before)

    async def _send_scrub_action(
        self, pool_name: str, task_id: object
    ) -> tuple[object, object]:
        """Check the scrub state if this button needs one, then send its action.

        Return the job id TrueNAS answered with, and the start time of the
        scrub on record just before the action went out.
        """
        action = self.entity_description.scrub_action
        required_states = self.entity_description.scrub_states
        blocked_states = self.entity_description.scrub_blocked_states
        if required_states or blocked_states:
            # Check the current state, not the last poll's (see
            # coordinator.async_refresh_pools).
            if (error := await self._refresh_pools()) is not None:
                raise self._scrub_failed(pool_name, error)
            state = self._scrub_state(pool_name)
            if (required_states and state not in required_states) or (
                state in blocked_states
            ):
                # One message per button, e.g. "scrub_pause_not_possible".
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key=f"{self.entity_description.key}_not_possible",
                    translation_placeholders={"pool": pool_name},
                )
        method, params = self._scrub_call(pool_name, action)
        start_before = self._scrub_start(pool_name)
        result = await self.coordinator.api.query(method, params)
        if result is None:
            raise self._scrub_failed(
                pool_name, str(self.coordinator.api.error or "unknown error")
            )
        _LOGGER.debug(
            "TrueNAS scrub button %s: sent %s for pool %r",
            self.entity_id,
            action,
            pool_name,
        )
        return result, start_before

    async def _finish_scrub_action(
        self, pool_name: str, task_id: object, result: object, start_before: object
    ) -> None:
        """Follow the job of a sent action, then show its state."""
        action = self.entity_description.scrub_action
        required_states = self.entity_description.scrub_states
        outcome_known = await self._follow_scrub_job(pool_name, result)
        # Re-read the pool so the scrub state and progress follow right away.
        # TrueNAS already took the action, so a failed re-read is only logged;
        # the entities keep the old state until the next poll catches up.
        refresh_error = await self._refresh_pools()
        # Only "Run scrub" marks the task RUNNING; resume is a START too, but
        # continues the paused scrub rather than starting a run. If the job
        # could not be read, the re-read shows the real state instead. A failed
        # re-read says nothing, so the start counts.
        if (
            action == SCRUB_ACTION_START
            and not required_states
            and outcome_known
            and (
                refresh_error is not None
                or self._re_read_is_stale(pool_name, start_before)
            )
        ):
            self.coordinator.set_optimistic_running(
                self.entity_description.data_path or "", task_id
            )

    def _re_read_is_stale(self, pool_name: str, start_before: object) -> bool:
        """Whether the re-read does not show the press's own result yet.

        A scrub not on record yet, or one still scanning, is the start. So is
        a re-read that still holds the scrub from before the press, because
        TrueNAS has not updated it yet. Any other state with a different start
        time is what TrueNAS reports, and must not be overridden. Without a
        readable start time the scrub cannot be matched to the press, so it is
        not taken as the start.
        """
        state = self._scrub_state(pool_name)
        if state in (None, SCRUB_STATE_SCANNING):
            return True
        start_after = self._scrub_start(pool_name)
        return start_after is not None and start_after == start_before

    async def _follow_scrub_job(self, pool_name: str, job_id: object) -> bool:
        """Follow the job of a scrub action; return False if its outcome is unknown.

        TrueNAS returns a job id once it accepted the call, so a failure (for
        example a start while a scrub already runs) only shows in the job. A job
        that is still active after ``SCRUB_JOB_TIMEOUT`` s counts as accepted.
        A job that is no longer reported has an unknown outcome (False). A
        lookup that failed raises, as a failed job does. A failed job re-reads
        the pools, so the entities show what TrueNAS did, and then raises.
        """
        if not isinstance(job_id, int) or isinstance(job_id, bool):
            # Nothing to follow, so the action counts as sent (as before).
            _LOGGER.warning(
                "TrueNAS scrub action on pool %r returned no job id: %r",
                pool_name,
                job_id,
            )
            return True
        job = await async_wait_for_app_job(
            self.coordinator.api, job_id, SCRUB_JOB_TIMEOUT, label="scrub job"
        )
        if job is None:
            # async_wait_for_app_job has already logged why it could not read it.
            # Only a failed lookup is an error; a job TrueNAS no longer reports
            # leaves the outcome open, as before. TrueNAS accepted the action, so
            # the pools are re-read to show what it did, then the error says the
            # result is unknown rather than that the scrub failed.
            if error := self.coordinator.api.error:
                await self._refresh_pools()
                raise self._scrub_result_unknown(pool_name, str(error))
            return False
        state = job.get("state")
        if not isinstance(state, str):
            _LOGGER.warning(
                "TrueNAS scrub job %s on pool %r has no readable state: %r",
                job_id,
                pool_name,
                state,
            )
            return False
        if state in APP_UPDATE_JOB_ACTIVE_STATES or state == "SUCCESS":
            return True
        # The failed action changed nothing, but the pool may have changed under
        # us (e.g. a scrub that just ended); re-read it like a successful action.
        await self._refresh_pools()
        raise self._scrub_failed(
            pool_name,
            summarize_job_error(job.get("error")) or state,
        )

    def _scrub_call(
        self, pool_name: str, action: str
    ) -> tuple[str, dict[str, Any] | list[Any]]:
        """Return the API method and parameters that send ``action`` for a pool."""
        if not self.coordinator.supports_zpool_scrub():
            return API_POOL_SCRUB_SCRUB, [pool_name, action]
        # zpool.scrub.run has no STOP, only CANCEL.
        params: dict[str, Any] = {
            "pool_name": pool_name,
            "action": SCRUB_ACTION_CANCEL if action == SCRUB_ACTION_STOP else action,
        }
        if action == SCRUB_ACTION_START:
            # By default a START returns silently when the last scrub is newer
            # than 35 days; the button must always start one.
            params["threshold"] = 0
        # A dict goes out as the method's single ``data`` argument.
        return API_ZPOOL_SCRUB_RUN, params

    async def _refresh_pools(self) -> str | None:
        """Re-read the pools; return why that failed, or None if it worked."""
        try:
            await self.coordinator.async_refresh_pools()
        except Exception as exc:  # any failure leaves the state unknown
            error = str(exc) or type(exc).__name__
        else:
            # aiotruenas keeps the previous pools when pool.query fails
            # without raising, and reports the pools as stale. Only this
            # refresh counts here, not an earlier poll's failure.
            if "pool" not in self.coordinator.state.stale_endpoints:
                return None
            error = "TrueNAS returned no usable pool data"
        _LOGGER.warning(
            "TrueNAS scrub button %s: could not re-read the pools: %s",
            self.entity_id,
            error,
        )
        return error

    def _scrub_failed(self, pool_name: str, error: str) -> HomeAssistantError:
        """Build the error for a scrub action TrueNAS did not take."""
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="scrub_failed",
            translation_placeholders={
                "pool": pool_name,
                "host": self.coordinator.host,
                "error": error,
            },
        )

    def _scrub_result_unknown(self, pool_name: str, error: str) -> HomeAssistantError:
        """Build the error for a scrub TrueNAS accepted but whose result is unknown."""
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="scrub_result_unknown",
            translation_placeholders={
                "pool": pool_name,
                "host": self.coordinator.host,
                "error": error,
            },
        )

    def _scrub_record(self, pool_name: str) -> dict[str, Any] | None:
        """Return the pool's data if its last scan is a scrub, else None.

        A resilver also reports SCANNING but cannot be paused or stopped
        through the scrub API, so only a scan of function SCRUB counts.
        """
        pools = self.coordinator.data.get("pool")
        if not isinstance(pools, dict):
            return None
        pool = next(
            (
                pool
                for pool in pools.values()
                if isinstance(pool, dict) and pool.get("name") == pool_name
            ),
            None,
        )
        if pool is None or pool.get("scan_function") != SCAN_FUNCTION_SCRUB:
            return None
        return pool

    def _scrub_state(self, pool_name: str) -> str | None:
        """Return the pool's scrub state, or None if no scrub is on record."""
        pool = self._scrub_record(pool_name)
        return None if pool is None else pool_scrub_state(pool)

    def _scrub_start(self, pool_name: str) -> object:
        """Return the start time of the pool's scrub on record, or None."""
        pool = self._scrub_record(pool_name)
        return None if pool is None else pool.get("scrub_start")


# ---------------------------
#   TrueNASStatisticsCleanupButton
# ---------------------------
class TrueNASStatisticsCleanupButton(
    CoordinatorEntity[TrueNASCoordinator], ButtonEntity
):
    """Diagnostic button to delete orphaned recorder statistics.

    Available only while orphans are actually present — independent of whether
    the Repairs issue has been ignored.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = BUTTON_STATISTICS_CLEANUP

    def __init__(self, coordinator: TrueNASCoordinator) -> None:
        """Initialize the cleanup button."""
        super().__init__(coordinator)
        identity = resolve_entry_identity(coordinator.config_entry)
        self._attr_unique_id = format_unique_id(identity, BUTTON_STATISTICS_CLEANUP)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, format_device_identifier(identity))},
        )

    @property
    def available(self) -> bool:
        """Available only while orphaned statistics exist."""
        return bool(self.coordinator.orphaned_statistics)

    async def async_press(self) -> None:
        """Clear the orphaned statistics."""
        await self.coordinator.async_clear_orphaned_statistics()


# ---------------------------
#   TrueNASMigrationRollbackButton
# ---------------------------
class TrueNASMigrationRollbackButton(
    CoordinatorEntity[TrueNASCoordinator], ButtonEntity
):
    """Diagnostic button that opens the Community-Edition rollback confirmation.

    It is intentionally non-destructive: pressing it only raises the rollback
    Repairs issue (a confirm dialog), so an accidental press can never tear the
    integration down — the actual rollback happens only after the user confirms
    in Repairs. Available, and the issue re-raisable, only while the disabled
    legacy "truenas" entry and the old integration's files still exist.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = BUTTON_MIGRATION_ROLLBACK

    def __init__(self, coordinator: TrueNASCoordinator) -> None:
        """Initialize the rollback button."""
        super().__init__(coordinator)
        identity = resolve_entry_identity(coordinator.config_entry)
        self._attr_unique_id = format_unique_id(identity, BUTTON_MIGRATION_ROLLBACK)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, format_device_identifier(identity))},
        )

    @property
    def available(self) -> bool:
        """Available only while a rollback to the legacy entry is still possible."""
        return self.coordinator.rollback_possible()

    async def async_press(self) -> None:
        """Open the rollback confirmation by raising its Repairs issue."""
        self.coordinator.raise_migration_rollback_issue()


# ---------------------------
#   TrueNASRefreshButton
# ---------------------------
class TrueNASRefreshButton(CoordinatorEntity[TrueNASCoordinator], ButtonEntity):
    """Diagnostic button to force an immediate coordinator re-poll of TrueNAS.

    Mirrors the ``system_refresh`` action: it triggers the same update cycle that
    otherwise runs on the poll interval, so the data can be refreshed on demand
    from the UI without waiting for the next poll.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = BUTTON_SYSTEM_REFRESH

    def __init__(self, coordinator: TrueNASCoordinator) -> None:
        """Initialize the refresh button."""
        super().__init__(coordinator)
        identity = resolve_entry_identity(coordinator.config_entry)
        self._attr_unique_id = format_unique_id(identity, BUTTON_SYSTEM_REFRESH)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, format_device_identifier(identity))},
        )

    async def async_press(self) -> None:
        """Force an immediate coordinator re-poll."""
        await self.coordinator.async_refresh()
