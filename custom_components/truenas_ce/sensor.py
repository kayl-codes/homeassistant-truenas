"""TrueNAS sensor platform."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping
from datetime import date, datetime
from decimal import Decimal
from logging import getLogger
from typing import Any, NoReturn

from homeassistant.components.sensor import RestoreSensor, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_platform as ep
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from .api import SECRET_SCRUB_FILTER
from .const import (
    API_CLOUDSYNC_SYNC,
    API_REPLICATION_RUN,
    API_RSYNCTASK_RUN,
    API_SNAPSHOTTASK_RUN,
    CONF_DATA_UNIT,
    CONF_DATASET_PASSPHRASES,
    DEFAULT_DATA_UNIT,
    DOMAIN,
    SCAN_FUNCTION_RESILVER,
    SCAN_FUNCTION_SCRUB,
    SIGNAL_UPDATE_SENSORS,
)
from .coordinator import TrueNASCoordinator, get_truenas_coordinator
from .entity import (
    TrueNASEntity,
    async_add_entities,
    entry_accepts_entities,
    format_unique_id,
    remove_entities_added_during_unload,
    resolve_entry_identity,
)
from .helper import (
    GB_SCALED_UNITS,
    alert_action,
    pool_resilver_progress,
    pool_scan_remaining_time,
    pool_scrub_progress,
    pool_scrub_state,
    scaled_data_unit,
)
from .sensor_types import (  # noqa: F401
    SENSOR_SERVICES,
    SENSOR_TYPES,
    TrueNASSensorEntityDescription,
)

_LOGGER = getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)
_UNKNOWN_DATASET = "<unknown>"

# app_stats descriptions for these keys are composite (one entity per app+interface)
# and stay purely data-driven -- never subject to the restore-on-restart fallback.
NETWORK_SENSOR_KEYS = ("app_stats_network_rx", "app_stats_network_tx")

# Updates are centralized in the coordinator; entity actions may run unlimited.
PARALLEL_UPDATES = 0

# Middleware job polling for dataset lock/unlock operations.
JOB_POLL_INTERVAL = 1
JOB_WAIT_TIMEOUT = 30
JOB_STATES_FAILED = ("FAILED", "ABORTED")
# Tolerate a few empty lookups (the job may not be queryable immediately after
# start) before treating a persistently missing job as a failure.
JOB_MAX_MISSING_POLLS = 5


# ---------------------------
#   async_setup_entry
# ---------------------------
async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    _async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up entry for TrueNAS component."""
    coordinator: TrueNASCoordinator | None = get_truenas_coordinator(config_entry)
    if coordinator is None:
        return

    platform = ep.async_get_current_platform()

    @callback
    def _discover_app_stats_sensors(
        updated_coordinator: TrueNASCoordinator | None = None,
    ) -> None:
        # SIGNAL_UPDATE_SENSORS fires for every config entry on every platform,
        # so with multiple TrueNAS entries this platform would otherwise build
        # the *other* entry's entities too, causing "already exists" spam (#33).
        # __init__ always passes the same coordinator instance per entry, so an
        # identity check reliably tells them apart.
        if updated_coordinator is not None and updated_coordinator is not coordinator:
            _LOGGER.debug(
                "Ignoring app-stats refresh for %s (%s); this platform belongs to "
                "%s (%s)",
                updated_coordinator.name,
                updated_coordinator.config_entry.entry_id,
                coordinator.name,
                coordinator.config_entry.entry_id,
            )
            return
        # A refresh during the unload would re-add the sensors to the already
        # reset platform (#212).
        if not entry_accepts_entities(config_entry, coordinator):
            return
        _discover_app_stats(platform, coordinator, _add_app_stats_sensors)

    async def _async_add_app_stats_sensors(
        entities: list[TrueNASAppStatsSensor],
    ) -> None:
        try:
            await platform.async_add_entities(entities)
        finally:
            # The unload may begin while the batch is being added (#212), also
            # when the add is cancelled after attaching part of the batch.
            await remove_entities_added_during_unload(
                config_entry, coordinator, entities
            )

    pending_adds: set[asyncio.Task[None]] = set()

    @callback
    def _add_app_stats_sensors(entities: list[TrueNASAppStatsSensor]) -> None:
        # Scheduled like Home Assistant's own add callback, but awaits the add so
        # a batch that completes after the platform reset can be removed again.
        task = config_entry.async_create_task(
            hass,
            _async_add_app_stats_sensors(entities),
            "truenas_ce add app-stats sensors",
            eager_start=True,
        )
        pending_adds.add(task)
        task.add_done_callback(pending_adds.discard)

    _discover_app_stats_sensors()
    # Like Home Assistant's own add callback, the platform setup waits for the
    # initial batch.
    if pending_adds:
        await asyncio.gather(*pending_adds)
    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_UPDATE_SENSORS, _discover_app_stats_sensors
        )
    )

    dispatcher = {
        "TrueNASSensor": TrueNASSensor,
        "TrueNASAlertSensor": TrueNASAlertSensor,
        "TrueNASUptimeSensor": TrueNASUptimeSensor,
        "TrueNASCloudsyncSensor": TrueNASCloudsyncSensor,
        "TrueNASDatasetSensor": TrueNASDatasetSensor,
        "TrueNASCertExpirySensor": TrueNASCertExpirySensor,
        "TrueNASDiskSensor": TrueNASDiskSensor,
        "TrueNASPoolScrubStateSensor": TrueNASPoolScrubStateSensor,
        "TrueNASPoolScrubProgressSensor": TrueNASPoolScrubProgressSensor,
        "TrueNASPoolScrubRemainingTimeSensor": TrueNASPoolScrubRemainingTimeSensor,
        "TrueNASPoolResilverProgressSensor": TrueNASPoolResilverProgressSensor,
        TrueNASPoolResilverRemainingTimeSensor.__name__: (
            TrueNASPoolResilverRemainingTimeSensor
        ),
        "TrueNASPoolResilverDetailsSensor": TrueNASPoolResilverDetailsSensor,
        "TrueNASPoolScrubDetailsSensor": TrueNASPoolScrubDetailsSensor,
        "TrueNASRsyncSensor": TrueNASRsyncSensor,
        "TrueNASReplicationSensor": TrueNASReplicationSensor,
        "TrueNASSnapshotTaskSensor": TrueNASSnapshotTaskSensor,
    }
    await async_add_entities(hass, config_entry, dispatcher)


@callback
def _discover_app_stats(
    platform: Any,
    coord: TrueNASCoordinator,
    add_entities: Callable[[list[TrueNASAppStatsSensor]], None],
) -> None:
    """Discover dynamic app stats sensors for the current coordinator state.

    coord.data["app_stats"] is a dict keyed by app name. Each app-stats
    description may yield:
      - one standard sensor per app (e.g. cpu, memory), keyed by app_name
      - one sensor per network interface, keyed by the composite UID
        ``app_name::interface_name`` so apps sharing an NIC name remain unique
    """
    app_stats_data = coord.data.get("app_stats", {})
    if not isinstance(app_stats_data, dict):
        _LOGGER.warning(
            "TrueNAS app stats returned malformed data: %s",
            app_stats_data,
        )
        app_stats_data = {}
    app_stats_entities: list[TrueNASAppStatsSensor] = []

    loaded = {
        entity.unique_id
        for entity in platform.entities.values()
        if entity.unique_id is not None
    }

    identity = resolve_entry_identity(coord.config_entry)

    # Standard (non-network) sensors need only the app's name, which is
    # already known synchronously via get_known_app_names() -- so they're
    # created from that instead of from app_stats_data, closing the gap
    # where they'd otherwise not exist yet (see TrueNASAppStatsSensor's
    # restore-on-restart fallback). Network sensors are keyed by interface
    # name, only known from a previous app.stats payload, so they stay
    # purely data-driven.
    known_app_names = coord.get_known_app_names()
    for description in _app_stats_descriptions():
        if description.data_composite_references:
            for uid, app_data in app_stats_data.items():
                _maybe_discover_app_stats_sensor(
                    description,
                    uid,
                    app_data,
                    identity,
                    loaded,
                    app_stats_entities,
                    coord,
                )
        else:
            for uid in known_app_names:
                _discover_standard_sensor(
                    description, uid, identity, loaded, app_stats_entities, coord
                )

    if app_stats_entities:
        add_entities(app_stats_entities)


def _app_stats_descriptions() -> list[TrueNASSensorEntityDescription]:
    """Sensor descriptions that belong to the app_stats dynamic family."""
    return [d for d in SENSOR_TYPES if d.func == "TrueNASAppStatsSensor"]


def _maybe_discover_app_stats_sensor(
    description: TrueNASSensorEntityDescription,
    uid: str,
    app_data: dict[str, Any],
    identity: str,
    loaded: set[str],
    entities: list[TrueNASAppStatsSensor],
    coord: TrueNASCoordinator,
) -> None:
    """Append a new entity if it is not already loaded.

    Network descriptions branch to ``_discover_network_sensors`` (one composite
    UID per interface). All other descriptions branch to ``_discover_standard_sensor``
    (one entity per app).
    """
    if not app_data:
        return

    if description.key in NETWORK_SENSOR_KEYS:
        _discover_network_sensors(
            description, uid, app_data, identity, loaded, entities, coord
        )
    else:
        _discover_standard_sensor(description, uid, identity, loaded, entities, coord)


# ---------------------------
#   App Stats Network UID Helpers
# ---------------------------
# Composite UIDs for app network sensors use the format ``app_name::interface_name``.
# These helpers centralize composition, parsing, and data resolution so discovery,
# entity refresh, and naming all stay consistent.
_APP_STATS_NETWORK_UID_SEPARATOR = "::"


def _compose_app_network_uid(base_uid: str, interface_name: str) -> str:
    """Compose a unique identifier for an app network interface sensor.

    Network sensors share the same ``app_name`` base UID as other app-stats
    sensors; the ``interface_name`` suffix differentiates per-NIC readings.
    This helper is the canonical way to build composite UIDs so the delimiter
    and formatting stay consistent across discovery and entity construction.
    """
    return f"{base_uid}{_APP_STATS_NETWORK_UID_SEPARATOR}{interface_name}"


def _parse_app_network_uid(uid: str) -> tuple[str | None, str | None]:
    """Parse an app network interface UID into base UID and interface name.

    Uses ``_APP_STATS_NETWORK_UID_SEPARATOR`` to split the UID. Returns:
        A tuple of (base_uid, interface_name). If the UID does not contain
        the expected separator, (None, None) is returned to signal a parse
        failure. Callers should treat a None base_uid as an unknown/malformed
        network sensor and skip/reset the entity.

        Any UID where either the base UID or interface name is empty after
        splitting is also treated as malformed and returns (None, None).
    """
    base_uid, sep, iface = uid.rpartition(_APP_STATS_NETWORK_UID_SEPARATOR)
    return (base_uid, iface) if sep and base_uid and iface else (None, None)


def _resolve_app_network_data(uid: str, app_stats: Any) -> dict[str, Any] | None:
    """Resolve a composite app-network UID to its merged sensor data.

    ``app_stats`` is typed ``Any`` rather than ``dict[str, Any]``: callers
    pass it straight from ``coordinator.data.get("app_stats", {})``, which
    can be a malformed non-dict payload on a broken API response, so this
    function must runtime-check it rather than trust the static type.

    Uses ``_APP_STATS_NETWORK_UID_SEPARATOR`` to split the UID, then looks up
    the base app in ``app_stats`` and merges the matching network interface
    payload. Pure helper that operates on the ``app_stats`` payload directly
    so it can be tested without a full coordinator. Returns the app_stats
    entry merged with the matching network interface payload, or ``None`` if
    the UID is malformed or the interface is unknown.
    """
    base_uid, interface_name = _parse_app_network_uid(uid)
    if base_uid is None or interface_name is None:
        return None
    if not isinstance(app_stats, dict):
        return None
    main_data = app_stats.get(base_uid)
    if not isinstance(main_data, dict) or not isinstance(
        main_data.get("networks"), list
    ):
        return None
    return next(
        (
            {**main_data, "interface_name": interface_name, **net}
            for net in main_data["networks"]
            if (isinstance(net, dict) and net.get("interface_name") == interface_name)
        ),
        None,
    )


def _discover_network_sensors(
    description: TrueNASSensorEntityDescription,
    uid: str,
    app_data: dict[str, Any],
    identity: str,
    loaded: set[str],
    entities: list[TrueNASAppStatsSensor],
    coord: TrueNASCoordinator,
) -> None:
    """Create network interface sensors for one app entry."""
    networks = app_data.get("networks", [])
    if not isinstance(networks, list):
        return
    for net in networks:
        if not isinstance(net, dict):
            continue
        interface_name = net.get("interface_name")
        if not interface_name:
            continue
        composed_uid = _compose_app_network_uid(uid, interface_name)
        unique_id = format_unique_id(identity, description.key, composed_uid)
        if unique_id in loaded:
            continue
        entities.append(TrueNASAppStatsSensor(coord, description, composed_uid))
        loaded.add(unique_id)


def _discover_standard_sensor(
    description: TrueNASSensorEntityDescription,
    uid: str,
    identity: str,
    loaded: set[str],
    entities: list[TrueNASAppStatsSensor],
    coord: TrueNASCoordinator,
) -> None:
    """Create a single standard app stats sensor if not already loaded."""
    unique_id = format_unique_id(identity, description.key, uid)
    if unique_id in loaded:
        return
    entities.append(TrueNASAppStatsSensor(coord, description, uid))
    loaded.add(unique_id)


# ---------------------------
#   TrueNASSensor
# ---------------------------
class TrueNASSensor(TrueNASEntity, SensorEntity):
    """Define an TrueNAS sensor."""

    entity_description: TrueNASSensorEntityDescription

    def __init__(
        self,
        coordinator: TrueNASCoordinator,
        entity_description: TrueNASSensorEntityDescription,
        uid: str | None = None,
    ) -> None:
        super().__init__(coordinator, entity_description, uid)
        self._attr_suggested_unit_of_measurement = (
            self.entity_description.suggested_unit_of_measurement
        )

        if self._attr_suggested_unit_of_measurement in GB_SCALED_UNITS:
            data_unit = self.coordinator.config_entry.options.get(
                CONF_DATA_UNIT,
                self.coordinator.config_entry.data.get(
                    CONF_DATA_UNIT, DEFAULT_DATA_UNIT
                ),
            )
            value = self._raw_value() if self._data else None
            unit, precision = scaled_data_unit(value, data_unit == "GiB")
            self._attr_suggested_unit_of_measurement = unit
            if precision is not None:
                self._attr_suggested_display_precision = precision

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        """Return the value reported by the sensor.

        A description with a ``value_fn`` reads the typed system snapshot.
        Otherwise uses .get() so a transient API failure that empties the
        coordinator data degrades the state to unknown instead of raising a
        KeyError mid-update.
        """
        return self._raw_value()

    def _raw_value(self) -> StateType | date | datetime | Decimal:
        """Return the value from ``value_fn``, else from ``data_attribute``."""
        if (value_fn := self.entity_description.value_fn) is not None:
            return value_fn(self.coordinator.system_data, self._uid)
        value: StateType | date | datetime | Decimal = self._data.get(
            self.entity_description.data_attribute or ""
        )
        return value

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        """Return the state attributes, plus those of ``attributes_fn``."""
        attributes = super().extra_state_attributes
        if (attributes_fn := self.entity_description.attributes_fn) is None:
            return attributes
        return {
            **attributes,
            **attributes_fn(self.coordinator.system_data, self._uid),
        }

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit the value is expressed in."""
        if self.entity_description.native_unit_of_measurement:
            if self.entity_description.native_unit_of_measurement.startswith("data__"):
                uom = self.entity_description.native_unit_of_measurement[6:]
                if uom in self._data:
                    data_uom = self._data[uom]
                    if isinstance(data_uom, str):
                        return data_uom
                    _LOGGER.debug(
                        "Sensor %s: data-derived UOM %s is %r, expected str",
                        self.entity_description.key,
                        uom,
                        data_uom,
                    )
                    return None

            return self.entity_description.native_unit_of_measurement

        return None


# ---------------------------
#   TrueNASCertExpirySensor
# ---------------------------
_DAYS_PER_YEAR = 365.25


class TrueNASCertExpirySensor(TrueNASSensor):
    """Certificate expiry sensor with adaptive unit (years ≥ 365 d, else days)."""

    @property
    def native_value(self) -> StateType:
        """Return days or fractional years depending on magnitude."""
        days: float | None = self._data.get(
            self.entity_description.data_attribute or ""
        )
        if days is None:
            return None
        return round(days / _DAYS_PER_YEAR, 1) if days >= 365 else days

    @property
    def native_unit_of_measurement(self) -> UnitOfTime:
        """Switch unit between days and years based on the raw value."""
        days: float | None = self._data.get(
            self.entity_description.data_attribute or ""
        )
        if days is not None and days >= 365:
            return UnitOfTime.YEARS
        return UnitOfTime.DAYS


# ---------------------------
#   TrueNASDiskSensor
# ---------------------------
_DISK_TYPE_ICONS = {
    "HDD": "mdi:harddisk",
    "SSD": "mdi:chip",
    "SED": "mdi:chip",
}


class TrueNASDiskSensor(TrueNASSensor):
    """Disk temperature sensor.

    force_update ensures HA records every poll value even when the temperature
    is stable, so the history graph never appears frozen.
    """

    _attr_force_update = True

    @property
    def icon(self) -> str:
        """Return an icon based on the disk type (HDD / SSD / NVMe).

        TrueNAS reports NVMe drives as type=SSD, so devname prefix takes
        priority over the type field.
        """
        if (self._data.get("devname") or "").lower().startswith("nvme"):
            return "mdi:expansion-card-variant"
        disk_type = (self._data.get("type") or "").upper()
        return _DISK_TYPE_ICONS.get(disk_type, "mdi:harddisk")


# ---------------------------
#   TrueNASPoolScrubStateSensor
# ---------------------------
class TrueNASPoolScrubStateSensor(TrueNASSensor):
    """Pool scrub state, with PAUSED for a paused scrub (#204)."""

    @property
    def native_value(self) -> StateType:
        """Return the scrub state as TrueNAS reports it, or PAUSED.

        A pool keeps one scan record, so after a resilver it holds the
        resilver's state; that is not a scrub state.
        """
        if self._data.get("scan_function") != SCAN_FUNCTION_SCRUB:
            return None
        return pool_scrub_state(self._data)


# ---------------------------
#   TrueNASPoolScrubDetailsSensor
# ---------------------------
class TrueNASPoolScrubDetailsSensor(TrueNASSensor):
    """Scrub start and end time, reported only for a scrub scan."""

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        """Return the timestamp, or None while the scan record is a resilver."""
        if self._data.get("scan_function") != SCAN_FUNCTION_SCRUB:
            return None
        return super().native_value


# ---------------------------
#   TrueNASPoolScrubProgressSensor
# ---------------------------
class TrueNASPoolScrubProgressSensor(TrueNASSensor):
    """Pool scrub progress in percent (#204)."""

    @property
    def native_value(self) -> StateType:
        """Return the scrub progress, or None when no scrub has run."""
        return pool_scrub_progress(self._data)


class TrueNASPoolResilverProgressSensor(TrueNASSensor):
    """Read-only pool resilver progress in percent."""

    @property
    def native_value(self) -> StateType:
        """Return resilver progress when TrueNAS reports a resilver scan."""
        return pool_resilver_progress(self._data)


class TrueNASPoolResilverDetailsSensor(TrueNASSensor):
    """Report state and timestamps only for a resilver scan."""

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        """Do not report scrub data as resilver details."""
        if self._data.get("scan_function") != SCAN_FUNCTION_RESILVER:
            return None
        return super().native_value


class TrueNASPoolResilverRemainingTimeSensor(TrueNASSensor):
    """Read-only estimated pool resilver time remaining."""

    @property
    def native_value(self) -> StateType:
        """Return the estimated resilver time remaining in seconds."""
        return pool_scan_remaining_time(self._data, SCAN_FUNCTION_RESILVER)


class TrueNASPoolScrubRemainingTimeSensor(TrueNASSensor):
    """Read-only estimated pool scrub time remaining."""

    @property
    def native_value(self) -> StateType:
        """Return the estimated scrub time remaining in seconds."""
        return pool_scan_remaining_time(self._data, SCAN_FUNCTION_SCRUB)


# ---------------------------
#   TrueNASUptimeSensor
# ---------------------------
class TrueNASUptimeSensor(TrueNASSensor):
    """Define an TrueNAS Uptime sensor (its state comes from ``value_fn``)."""

    async def restart(self) -> None:
        """Restart TrueNAS systen."""
        await self.coordinator.api.query(
            "system.reboot", ["Home Assistant Integration"]
        )
        self._raise_if_api_error("restart")
        self.coordinator.note_expected_disconnect("reboot")

    async def stop(self) -> None:
        """Shutdown TrueNAS systen."""
        await self.coordinator.api.query(
            "system.shutdown", ["Home Assistant Integration"]
        )
        self._raise_if_api_error("stop")
        self.coordinator.note_expected_disconnect("shutdown")

    async def refresh(self) -> None:
        """Force an immediate coordinator re-poll of TrueNAS.

        Triggers the same update cycle that otherwise runs on the poll interval,
        so automations can act on current data without waiting for the next poll.
        """
        await self.coordinator.async_refresh()


# ---------------------------
#   TrueNASAlertSensor
# ---------------------------
class TrueNASAlertSensor(TrueNASSensor):
    """Define a TrueNAS Alert sensor with dismiss/restore actions."""

    async def dismiss(self, **kwargs: Any) -> None:
        """Dismiss a TrueNAS alert by its UUID."""
        if uuid := kwargs.get("uuid"):
            await alert_action(self.coordinator, uuid, "dismiss")
        else:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="missing_uuid"
            )

    async def restore(self, **kwargs: Any) -> None:
        """Restore (un-dismiss) a previously dismissed TrueNAS alert by UUID."""
        if uuid := kwargs.get("uuid"):
            await alert_action(self.coordinator, uuid, "restore")
        else:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="missing_uuid"
            )


# ---------------------------
#   TrueNASDatasetSensor
# ---------------------------
class TrueNASDatasetSensor(TrueNASSensor):
    """Define an TrueNAS Dataset sensor."""

    def _raise_dataset_action_failed(
        self, action: str, reason: str, *, cause: BaseException | None = None
    ) -> NoReturn:
        """Raise a uniform, translated error for a failed dataset action."""
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="dataset_action_failed",
            translation_placeholders={
                "action": action,
                "dataset": self._data.get("name", _UNKNOWN_DATASET),
                "host": self.coordinator.host,
                "reason": str(reason),
            },
        ) from cause

    async def _poll_job(self, job_id: int) -> dict[str, Any] | None:
        """Fetch a single middleware job by id."""
        jobs = await self.coordinator.api.query(
            "core.get_jobs", [[["id", "=", job_id]]]
        )
        if isinstance(jobs, list):
            jobs = jobs[0] if jobs else None
        return jobs if isinstance(jobs, dict) else None

    def _job_finished(self, job: dict[str, Any], action: str) -> bool:
        """Return True if the job succeeded, raise on failure, False if running."""
        state = job.get("state")
        if state == "SUCCESS":
            return True
        if state in JOB_STATES_FAILED:
            reason = job.get("error") or job.get("exception") or "unknown error"
            self._raise_dataset_action_failed(action, reason)
        return False

    async def _wait_for_job(self, job_id: int, action: str) -> dict[str, Any]:
        """Poll a middleware job until it succeeds, fails or times out."""
        missing = 0
        try:
            # asyncio.timeout() raises TimeoutError (the builtin is asyncio's
            # TimeoutError on py3.11+; the alias is avoided per ruff UP041).
            async with asyncio.timeout(JOB_WAIT_TIMEOUT):
                while True:
                    job = await self._poll_job(job_id)
                    if job is None:
                        missing += 1
                        if missing >= JOB_MAX_MISSING_POLLS:
                            self._raise_dataset_action_failed(
                                action, f"job {job_id} not found"
                            )
                    elif self._job_finished(job, action):
                        return job
                    else:
                        missing = 0
                    await asyncio.sleep(JOB_POLL_INTERVAL)
        except TimeoutError as err:
            self._raise_dataset_action_failed(
                action, "timed out waiting for completion", cause=err
            )

    async def _run_dataset_job(
        self, method: str, payload: list[Any], action: str
    ) -> Any:
        """Start a dataset middleware job, wait for it, and return its result."""
        job_id = await self.coordinator.api.query(method, payload)
        if not isinstance(job_id, int):
            self._raise_dataset_action_failed(action, "invalid job id")
        job = await self._wait_for_job(job_id, action)
        return job.get("result")

    def _raise_on_unlock_failure(self, result: Any, action: str) -> None:
        """Raise if pool.dataset.unlock reported per-dataset failures.

        A wrong passphrase makes the job *succeed* (state SUCCESS) but lists the
        dataset under ``failed`` with an error, so the job state alone is not
        enough to tell the user it actually worked.
        """
        if not isinstance(result, dict):
            return
        failed = result.get("failed")
        if not isinstance(failed, dict) or not failed:
            return
        reasons = "; ".join(
            f"{name}: {info.get('error', 'unknown error')}"
            if isinstance(info, dict)
            else str(name)
            for name, info in failed.items()
        )
        self._raise_dataset_action_failed(action, reasons)

    async def snapshot(self) -> None:
        """Create dataset snapshot."""
        ts = datetime.now().isoformat(sep="_", timespec="microseconds")
        payload = {"dataset": f"{self._data['name']}", "name": f"custom-{ts}"}
        result = await self.coordinator.api.query("pool.snapshot.create", payload)
        if result is None:
            result = await self.coordinator.api.query("zfs.snapshot.create", payload)
        if result is None and self.coordinator.api.error:
            self._raise_dataset_action_failed(
                "snapshot", str(self.coordinator.api.error)
            )

    def _raise_if_not_encrypted(self, action: str) -> None:
        """Reject lock/unlock on a dataset that is not encrypted.

        Short-circuits before any middleware call: only encrypted datasets can
        be locked/unlocked, so a non-encrypted target is a user error.
        """
        if not self._data.get("encrypted"):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="dataset_not_encrypted",
                translation_placeholders={
                    "dataset": self._data.get("name", _UNKNOWN_DATASET),
                    "action": action,
                },
            )

    def _log_already(self, state: str) -> None:
        """Log that a dataset is already in the requested lock state."""
        _LOGGER.debug(
            "Dataset id=%s Name=%s Locked=%s Encrypted=%s is already %s",
            self._data.get("id"),
            self._data.get("name"),
            self._data.get("locked"),
            self._data.get("encrypted"),
            state,
        )

    async def lock(self, force_umount: bool = False) -> None:
        """Lock a dataset.

        Args:
            force_umount: Force umount dataset mountpoints before locking.
        """
        self._raise_if_not_encrypted("lock")
        # async_refresh (not async_request_refresh) so the locked state is read
        # fresh here: request_refresh is debounced and may still return stale data
        # when automations toggle datasets in quick succession.
        await self.coordinator.async_refresh()
        if self._data.get("locked", True):
            self._log_already("locked")
            return

        payload = [self._data.get("id"), {"force_umount": force_umount}]
        await self._run_dataset_job("pool.dataset.lock", payload, "lock")
        await self.coordinator.async_refresh()

    def _stored_passphrase(self) -> str | None:
        """Return the stored passphrase for this dataset, or None."""
        dataset_name = self._data.get("name")
        if not dataset_name:
            return None
        stored = self.coordinator.config_entry.data.get(CONF_DATASET_PASSPHRASES, {})
        return stored.get(dataset_name) if isinstance(stored, dict) else None

    async def unlock(
        self,
        passphrase: str | None = None,
        recursive: bool = False,
        force: bool = False,
    ) -> None:
        """Unlock a dataset.

        Uses ``passphrase`` if supplied, otherwise falls back to the passphrase
        stored in the config entry via ``passphrase_set``.
        """
        self._raise_if_not_encrypted("unlock")

        effective_passphrase = (
            passphrase if passphrase is not None else self._stored_passphrase()
        )
        if not effective_passphrase:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="missing_passphrase",
                translation_placeholders={
                    "dataset": self._data.get("name", _UNKNOWN_DATASET),
                },
            )

        # See lock(): async_refresh forces fresh data before the idempotency check.
        await self.coordinator.async_refresh()
        if not self._data.get("locked", True):
            self._log_already("unlocked")
            return

        payload = [
            self._data.get("id"),
            {
                # Top-level "recursive" is what actually unlocks the child tree
                # (the per-dataset flag alone does not), verified against 25.04.
                "recursive": recursive,
                "datasets": [
                    {
                        "name": self._data.get("name"),
                        "passphrase": effective_passphrase,
                        "recursive": recursive,
                        "force": force,
                    }
                ],
            },
        ]
        result = await self._run_dataset_job("pool.dataset.unlock", payload, "unlock")
        self._raise_on_unlock_failure(result, "unlock")
        await self.coordinator.async_refresh()

    async def passphrase_set(self, passphrase: str) -> None:
        """Store a passphrase for this dataset in the config entry."""
        dataset_name = self._data.get("name")
        if not dataset_name:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unknown_dataset_name"
            )
        existing = self.coordinator.config_entry.data.get(CONF_DATASET_PASSPHRASES, {})
        updated = (
            {**existing, dataset_name: passphrase}
            if isinstance(existing, dict)
            else {dataset_name: passphrase}
        )
        self.hass.config_entries.async_update_entry(
            self.coordinator.config_entry,
            data={
                **self.coordinator.config_entry.data,
                CONF_DATASET_PASSPHRASES: updated,
            },
        )
        _LOGGER.debug("Stored passphrase for dataset %s", dataset_name)


# ---------------------------
#   TrueNASRsyncSensor
# ---------------------------
class TrueNASRsyncSensor(TrueNASSensor):
    """Define a TrueNAS Rsync task sensor."""

    async def start(self) -> None:
        """Run an rsync task."""
        if self._data.get("state") in ("RUNNING", "WAITING"):
            _LOGGER.warning(
                "Rsync task %s (%s) is already running",
                self._data.get("desc"),
                self._data.get("id"),
            )
            return

        await self.coordinator.async_run_task(
            API_RSYNCTASK_RUN, self._data["id"], "rsynctask"
        )


# ---------------------------
#   TrueNASReplicationSensor
# ---------------------------
class TrueNASReplicationSensor(TrueNASSensor):
    """Define a TrueNAS Replication task sensor."""

    async def start(self) -> None:
        """Run a replication task."""
        if self._data.get("state") in ("RUNNING", "WAITING"):
            _LOGGER.warning(
                "Replication %s (%s) is already running",
                self._data.get("name"),
                self._data.get("id"),
            )
            return

        await self.coordinator.async_run_task(
            API_REPLICATION_RUN, self._data["id"], "replication"
        )


# ---------------------------
#   TrueNASSnapshotTaskSensor
# ---------------------------
_SNAPSHOT_SCHEMA_TOKEN_RE = re.compile(r"%[A-Za-z]")

# Best-effort cadence labels guessed from TrueNAS's cron `schedule` field,
# matching its known periodic-snapshot-task presets (dom set -> monthly, dow
# set -> weekly, hour set -> daily, else hourly). This is unverified against
# real daily/weekly/monthly schedules (issue #55) -- HA debug logs of
# pool.snapshottask.query were truncated when this was written, so only an
# hourly example was available. Only used as a fallback when naming_schema
# carries no literal suffix of its own.
_SCHEDULE_LABEL_HOURLY = "Hourly"
_SCHEDULE_LABEL_DAILY = "Daily"
_SCHEDULE_LABEL_WEEKLY = "Weekly"
_SCHEDULE_LABEL_MONTHLY = "Monthly"

# The cron fields read off a snapshot task's `schedule` dict, centralised
# here so the field names are typed once rather than repeated at each call
# site that inspects the dict.
_SCHEDULE_FIELDS = ("minute", "dom", "dow", "hour", "month")


def _is_pinned_schedule_field(value: Any) -> bool:
    """Return True if a cron schedule field is a single fixed number.

    TrueNAS's simple Hourly/Daily/Weekly/Monthly presets only ever pin a
    field to one plain number. The API is expected to send these as
    digit-only strings, but plain ints are accepted too in case a future
    or unexpected response shape uses them (bools are excluded since
    `isinstance(True, int)` is True in Python).
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and value.isdigit()


def _is_wildcard_schedule_field(value: Any) -> bool:
    """Return True if a cron schedule field is unset ("*" or absent)."""
    return value in ("*", None)


class TrueNASSnapshotTaskSensor(TrueNASSensor):
    """Define a TrueNAS periodic snapshot task sensor."""

    @property
    def name(self) -> str | None:
        """Disambiguate same-dataset tasks via naming_schema or schedule.

        Several snapshot tasks (hourly/daily/weekly, ...) commonly share one
        dataset, so the dataset-only name collides and HA appends
        non-deterministic _2/_3 to the generated entity id (issue #55). When
        naming_schema carries literal text after its last strftime token
        (e.g. "auto-%Y-%m-%d_%H-%M_daily" -> "daily"), append it. Otherwise
        fall back to a cadence label guessed from the task's cron `schedule`
        (see _schedule_suffix). Tasks matching neither keep today's
        dataset-only name, so single-task-per-dataset setups aren't
        force-renamed.
        """
        base_name = super().name
        suffix = self._naming_schema_suffix() or self._schedule_suffix()
        return f"{base_name} {suffix}" if base_name and suffix else base_name

    def _naming_schema_suffix(self) -> str | None:
        """Return the literal text trailing naming_schema's last %-token."""
        schema = self._data.get("naming_schema") if self._data else None
        if not isinstance(schema, str):
            return None
        matches = list(_SNAPSHOT_SCHEMA_TOKEN_RE.finditer(schema))
        if not matches:
            return None
        return schema[matches[-1].end() :].strip("-_ ") or None

    def _schedule_suffix(self) -> str | None:
        """Return a best-effort Hourly/Daily/Weekly/Monthly label, or None.

        TrueNAS's Daily/Weekly/Monthly periodic-snapshot-task presets each
        pin exactly one of dom/dow/hour plus `minute` to a single fixed
        number, leaving `month` and the rest wildcarded. The Hourly preset
        pins only `minute`; `dom`, `dow`, and `hour` remain wildcarded. A
        step/range/list value on any field, a pinned `month`, or an
        all-wildcard schedule (minute included -- a genuine Hourly preset
        always pins minute to its run time) falls outside every known preset
        and is left unclassified rather than guessed at. Standard cron
        OR-semantics also apply when `dom` and `dow` are pinned at the same
        time: the job then runs on either match, not just monthly on the
        `dom` days, so that combination isn't a real preset either and is
        left unclassified rather than mislabeled "Monthly".
        """
        schedule = self._data.get("schedule") if self._data else None
        if not isinstance(schedule, dict) or not schedule:
            return None
        minute, dom, dow, hour, month = (
            schedule.get(field) for field in _SCHEDULE_FIELDS
        )
        fields = (minute, dom, dow, hour, month)
        if any(
            not (_is_pinned_schedule_field(f) or _is_wildcard_schedule_field(f))
            for f in fields
        ):
            return None
        if _is_pinned_schedule_field(month):
            return None
        dom_pinned = _is_pinned_schedule_field(dom)
        dow_pinned = _is_pinned_schedule_field(dow)
        if dom_pinned and dow_pinned:
            return None
        if dom_pinned:
            return _SCHEDULE_LABEL_MONTHLY
        if dow_pinned:
            return _SCHEDULE_LABEL_WEEKLY
        if _is_pinned_schedule_field(hour):
            return _SCHEDULE_LABEL_DAILY
        # The `any(...)` guard above guarantees every field is pinned or
        # wildcard, and hour didn't match the pinned branch above, so hour
        # is wildcard here -- no need to re-check it. Hourly still requires
        # `minute` to be pinned; see the docstring note on fully wildcard
        # schedules above.
        if _is_pinned_schedule_field(minute):
            return _SCHEDULE_LABEL_HOURLY
        return None

    async def start(self) -> None:
        """Run a periodic snapshot task on demand."""
        if self._data.get("state") == "RUNNING":
            _LOGGER.warning(
                "Snapshot task %s (%s) is already running",
                self._data.get("dataset"),
                self._data.get("id"),
            )
            return

        await self.coordinator.async_run_task(
            API_SNAPSHOTTASK_RUN, self._data["id"], "snapshottask"
        )


# ---------------------------
#   TrueNASCloudsyncSensor
# ---------------------------
class TrueNASCloudsyncSensor(TrueNASSensor):
    """Define an TrueNAS Cloudsync sensor."""

    async def start(self) -> None:
        """Run cloudsync job."""
        jobs = await self.coordinator.api.query(
            "cloudsync.query", [[["id", "=", self._data["id"]]]]
        )
        self._raise_if_api_error("start")
        tmp_job = jobs[0] if isinstance(jobs, list) and jobs else None

        if not isinstance(tmp_job, dict) or "job" not in tmp_job:
            _LOGGER.error(
                "Cloudsync job %s (%s) invalid",
                self._data["description"],
                self._data["id"],
            )
            return
        job_state = tmp_job.get("job")
        state = job_state.get("state") if isinstance(job_state, dict) else None
        if state in ["WAITING", "RUNNING"]:
            _LOGGER.warning(
                "Cloudsync job %s (%s) is already running",
                self._data["description"],
                self._data["id"],
            )
            return

        await self.coordinator.async_run_task(
            API_CLOUDSYNC_SYNC, self._data["id"], "cloudsync"
        )

    async def stop(self) -> None:
        """Abort cloudsync job."""
        jobs = await self.coordinator.api.query(
            "cloudsync.query", [[["id", "=", self._data["id"]]]]
        )
        self._raise_if_api_error("stop")
        tmp_job = jobs[0] if isinstance(jobs, list) and jobs else None

        if not isinstance(tmp_job, dict) or "job" not in tmp_job:
            _LOGGER.error(
                "Cloudsync job %s (%s) invalid",
                self._data["description"],
                self._data["id"],
            )
            return
        job_state = tmp_job.get("job")
        state = job_state.get("state") if isinstance(job_state, dict) else None
        if state not in ["WAITING", "RUNNING"]:
            _LOGGER.warning(
                "Cloudsync job %s (%s) is not running",
                self._data["description"],
                self._data["id"],
            )
            return

        await self.coordinator.api.query("cloudsync.abort", [self._data["id"]])
        self._raise_if_api_error("stop")


# ---------------------------
#   TrueNASAppStatsSensor
# ---------------------------
class TrueNASAppStatsSensor(TrueNASEntity, RestoreSensor):
    """Define a TrueNAS App Statistics sensor."""

    entity_description: TrueNASSensorEntityDescription

    def __init__(
        self,
        coordinator: TrueNASCoordinator,
        entity_description: TrueNASSensorEntityDescription,
        uid: str | None = None,
    ) -> None:
        """Initialize the app stats sensor."""
        # Set before super().__init__() -- it calls _refresh_data(), which
        # touches this attribute -- so the instance always has it, even on
        # the very first refresh done during construction.
        self._restored_native_value: StateType | date | datetime | Decimal | None = None
        self._awaiting_first_app_stats_event = False
        super().__init__(coordinator, entity_description, uid)

    async def async_added_to_hass(self) -> None:
        """Seed a restored value for the startup gap before the first app.stats push.

        Fetched before super().async_added_to_hass() so the restored value
        is already in place for that call's first state write; see
        ``_seed_restored_value_if_needed`` for why this gap exists at all.
        """
        await self._seed_restored_value_if_needed()
        await super().async_added_to_hass()

    async def _seed_restored_value_if_needed(self) -> None:
        """Stage a restored value to show until the first real app.stats event.

        TrueNAS's app.stats event source needs a full poll interval after
        (re)subscribing before it can send its first event at all (a CPU%
        reading requires two time-separated samples) -- see coordinator.py's
        ``start_app_stats``. Every HA/integration restart re-subscribes, so
        without this these sensors would show "unavailable" for a full
        interval (default 60s) after every restart. Cleared again by
        _refresh_data() the moment real data arrives, so a genuinely removed
        app still goes unavailable normally afterwards -- and left alone
        (returns early) if real data is already present, so a fast restart
        never overwrites live data with a stale restored one. Network (rx/tx)
        sensors are intentionally excluded via ``NETWORK_SENSOR_KEYS`` -- they
        stay purely data-driven, see _refresh_network_data() below.
        """
        if self._data or self.entity_description.key in NETWORK_SENSOR_KEYS:
            return
        restored = await self.async_get_last_sensor_data()
        if restored is not None and restored.native_value is not None:
            self._restored_native_value = restored.native_value
            self._awaiting_first_app_stats_event = True

    def _refresh_network_data(self) -> str | None:
        """Resolve composite network (rx/tx) sensor data; return the base app name."""
        base_uid, interface_name = _parse_app_network_uid(self._uid or "")
        resolved = None
        if base_uid is not None and interface_name is not None:
            resolved = _resolve_app_network_data(
                self._uid or "", self.coordinator.data.get("app_stats", {})
            )
        self._data = resolved or {}
        if not resolved:
            _LOGGER.debug(
                "Network sensor %s (%s) could not resolve interface data",
                self.entity_description.key,
                self._uid,
            )
        return base_uid

    def _refresh_standard_data(self) -> None:
        """Resolve a standard (per-app) sensor's data from app_stats."""
        app_stats = self.coordinator.data.get("app_stats")
        if isinstance(app_stats, dict):
            self._data = app_stats.get(self._uid, {})
        else:
            self._data = {}
            _LOGGER.debug(
                "App stats sensor %s: coordinator app_stats is %r, expected dict",
                self._uid,
                app_stats,
            )

    def _refresh_data(self) -> None:
        """Refresh cached data specifically from the app_stats directory structure."""
        if self.entity_description.key in NETWORK_SENSOR_KEYS:
            app_name = self._refresh_network_data()
        else:
            app_name = self._uid
            self._refresh_standard_data()

        # Clear the restored-placeholder flag once real data arrives, or once an
        # eagerly-created standard sensor's app is confirmed gone (see
        # get_known_app_names()) -- otherwise a removed app would show a frozen
        # stale value forever instead of going unavailable like any other
        # deleted app.
        if self._data or (
            self._awaiting_first_app_stats_event
            and app_name not in self.coordinator.get_known_app_names()
        ):
            self._awaiting_first_app_stats_event = False

    def _data_missing_is_available(self) -> bool:
        """Stay available on a restored value until the first real event lands."""
        return self._awaiting_first_app_stats_event

    @property
    def available(self) -> bool:
        """Return True if entity is available.

        Network sensors of a stopped app resolve to a stale interface stub (see
        ``TrueNASCoordinator._stale_app_networks``); report them unavailable
        rather than showing a stale or unknown rate.
        """
        if isinstance(self._data, dict) and self._data.get("stale"):
            return False
        return super().available

    @property
    def unique_id(self) -> str:
        """Return a truly unique id, preventing conflict between apps sharing eth0."""
        return format_unique_id(self._identity, self.entity_description.key, self._uid)

    @property
    def name(self) -> str | None:
        """Return the dynamic friendly name for the entity."""
        desc_name = self._translated_description_name() or self.entity_description.key
        if self.entity_description.key in NETWORK_SENSOR_KEYS:
            base_uid, interface_name = _parse_app_network_uid(self._uid or "")
            if base_uid is not None and interface_name is not None:
                if resolved := _resolve_app_network_data(
                    self._uid or "", self.coordinator.data.get("app_stats", {})
                ):
                    return (
                        f"{resolved.get('app_name', self._uid)} "
                        f"{resolved.get('interface_name')} "
                        f"{desc_name}"
                    )
                return f"{base_uid} {desc_name}"
            return None

        app_name = self._data.get("app_name", self._uid)
        return f"{app_name} {desc_name}"

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        if not self._data:
            if self._awaiting_first_app_stats_event:
                return self._restored_native_value
            return None

        description = self.entity_description
        data_attribute = description.data_attribute
        if data_attribute is None:
            return None

        val = self._data.get(data_attribute)
        if val is None:
            return None

        if description.key in NETWORK_SENSOR_KEYS:
            try:
                # Backend provides bytes/sec; convert to KiB/s to match
                # the declared unit.
                return float(val) / 1024.0
            except (ValueError, TypeError):
                # Parsing failed; avoid returning a value with incorrect units.
                # Returning None keeps the state consistent with the declared unit.
                return None

        return val

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        """Return extra state attributes for advanced card telemetry."""
        attrs = dict(super().extra_state_attributes or {})
        if not self._data:
            return attrs

        app_name = self._data.get("app_name")
        if app_name is not None:
            attrs["app_name"] = app_name
            if "interface_name" in self._data:
                interface_name = self._data.get("interface_name")
                if interface_name is not None:
                    attrs["interface_name"] = interface_name

        return attrs
