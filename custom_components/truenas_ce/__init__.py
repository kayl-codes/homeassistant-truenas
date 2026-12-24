"""The TrueNAS integration."""

from __future__ import annotations

import asyncio
import functools
from logging import getLogger
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType

from .api import SECRET_SCRUB_FILTER
from .binary_sensor_types import SENSOR_TYPES as BINARY_SENSOR_TYPES
from .button_types import SENSOR_TYPES as BUTTON_SENSOR_TYPES
from .const import (
    BEHAVIOR_REMOVE_INACTIVE_NIC,
    CONF_BEHAVIORS,
    CONF_DATA_UNIT,
    CONF_DATASET_PASSPHRASES,
    CONF_MONITORED_GROUPS,
    DEFAULT_ALERT_PROPERTIES,
    DEFAULT_BEHAVIORS,
    DEFAULT_DATA_UNIT,
    DEFAULT_MONITORED_GROUPS,
    DOMAIN,
    GROUP_DATA_PATHS,
    PLATFORMS,
    SCHEMA_SERVICE_ALERT_DISMISS,
    SCHEMA_SERVICE_ALERT_LIST,
    SCHEMA_SERVICE_ALERT_RESTORE,
    SCHEMA_SERVICE_PASSPHRASE_LIST,
    SCHEMA_SERVICE_PASSPHRASE_REMOVE,
    SERVICE_ALERT_CONFIG_ENTRY,
    SERVICE_ALERT_DISMISS,
    SERVICE_ALERT_LIST,
    SERVICE_ALERT_PROPERTIES,
    SERVICE_ALERT_RESTORE,
    SERVICE_ALERT_UUID,
    SERVICE_CONFIG_ENTRY,
    SERVICE_PASSPHRASE_DATASET_PATH,
    SERVICE_PASSPHRASE_LIST,
    SERVICE_PASSPHRASE_REMOVE,
    SIGNAL_UPDATE_SENSORS,
)
from .coordinator import (
    TrueNASConfigEntry,
    TrueNASCoordinator,
    async_withdraw_app_watchdog_issues,
    clear_persisted_connection_failing,
    get_truenas_coordinator,
    migration_rollback_issue_id,
    statistics_issue_id,
    username_issue_id,
)
from .entity import (
    TrueNASEntityDescription,
    _cleanup_orphaned_entities,
    _composite_references,
    _is_uid_excluded,
    format_unique_id,
    migrate_entry_identity_namespace,
    migrate_legacy_device_identifier,
    migrate_legacy_unique_ids,
    register_system_device,
    resolve_entry_identity,
)
from .helper import GB_SCALED_UNITS, alert_action, scaled_data_unit
from .migration import (
    async_adopt_legacy_entities,
    async_notify_migration_result,
    finalize_legacy_adoption,
)
from .sensor_types import SENSOR_TYPES, TrueNASSensorEntityDescription
from .switch_types import SENSOR_TYPES as SWITCH_SENSOR_TYPES
from .update_types import SENSOR_TYPES as UPDATE_SENSOR_TYPES

_LOGGER = getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)

# This integration is config-entry only; it has no configuration.yaml schema.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# All entity descriptions across platforms, used to compute the set of unique_ids
# that legitimately exist for the current TrueNAS objects (orphan cleanup).
_ALL_DESCRIPTIONS = (
    *SENSOR_TYPES,
    *BINARY_SENSOR_TYPES,
    *BUTTON_SENSOR_TYPES,
    *SWITCH_SENSOR_TYPES,
    *UPDATE_SENSOR_TYPES,
)

# Registry option holding the display unit the integration itself last wrote.
# Lives under ``options[DOMAIN]`` so it never collides with the user's choice in
# ``options["sensor"]["unit_of_measurement"]``.
_AUTO_UNIT_OPTION = "auto_unit"
# Marker value meaning "the user pinned a unit; never auto-scale this entity".
_USER_UNIT = ""
# Registry option set once the legacy forced-unit reset has run for an entity.
_UNIT_RESET_DONE_OPTION = "unit_reset_done"
_UNIT_OPTION = "unit_of_measurement"


# ---------------------------
#   _migrate_data_size_units
# ---------------------------
def _migrate_data_size_units(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    coordinator: TrueNASCoordinator,
) -> None:
    """Force each GB/GiB-scaled DATA_SIZE sensor's unit from the base and magnitude.

    The unit is derived from the configured base (GB/GiB) and the entity's
    current value, then written directly to the entity registry on every startup
    so the GB/GiB preference takes effect and the unit tracks the value (e.g. a
    pool is shown in TiB once it exceeds 1 TiB). A unit the user pinned in the
    entity settings is left alone (see ``_force_entity_unit``). Only
    descriptions that opt into this scaling
    (``suggested_unit_of_measurement in GB_SCALED_UNITS``) are touched here;
    DATA_SIZE sensors with a deliberately fixed suggested unit (e.g. app
    memory/block I/O in MiB) are handled by ``_reset_stale_forced_unit``
    instead, since an older release forced them onto the GB/GiB scale too.
    """
    data_unit = config_entry.options.get(
        CONF_DATA_UNIT, config_entry.data.get(CONF_DATA_UNIT, DEFAULT_DATA_UNIT)
    )
    binary = data_unit == "GiB"
    identity = resolve_entry_identity(config_entry)
    ent_reg = er.async_get(hass)

    for description in SENSOR_TYPES:
        if getattr(description, "device_class", None) != SensorDeviceClass.DATA_SIZE:
            continue
        if description.suggested_unit_of_measurement in GB_SCALED_UNITS:
            _migrate_description(ent_reg, coordinator, identity, description, binary)
        else:
            _reset_stale_forced_unit(ent_reg, config_entry, identity, description)


def _description_references(
    coordinator: TrueNASCoordinator, description: TrueNASSensorEntityDescription
) -> list[tuple[Any, Any]]:
    """Return (reference, value) pairs for every entity a description produces.

    A keyless description with a ``value_fn`` (the system sensors) takes its
    value from ``coordinator.system_data``.
    """
    data = coordinator.ds.get(description.data_path or "")
    if not isinstance(data, dict):
        return []

    if not description.data_reference:
        if description.value_fn is not None:
            return [(None, description.value_fn(coordinator.system_data, None))]
        return [(None, data.get(description.data_attribute or ""))]

    pairs: list[tuple[Any, Any]] = []
    for uid, vals in data.items():
        if not isinstance(vals, dict):
            continue
        ref = vals.get(description.data_reference)
        pairs.append(
            (ref if ref is not None else uid, vals.get(description.data_attribute))
        )
    return pairs


def _migrate_description(
    ent_reg: er.EntityRegistry,
    coordinator: TrueNASCoordinator,
    identity: str,
    description: TrueNASSensorEntityDescription,
    binary: bool,
) -> None:
    """Force units for all entities produced by a single DATA_SIZE description."""
    for reference, value in _description_references(coordinator, description):
        _force_entity_unit(ent_reg, identity, description, reference, value, binary)


def _force_entity_unit(
    ent_reg: er.EntityRegistry,
    identity: str,
    description: TrueNASSensorEntityDescription,
    reference: Any,
    value: Any,
    binary: bool,
) -> None:
    """Write the magnitude-appropriate display unit of one entity to the registry.

    Home Assistant stores a unit the user picks in the entity settings in the
    same ``options["sensor"]["unit_of_measurement"]`` field. To tell the two
    apart, the unit this function last wrote is remembered under the
    integration's own ``options[DOMAIN]`` key; a current value that differs
    from it was chosen by the user and is left alone. That ownership is then
    pinned (``_USER_UNIT``), so re-picking the remembered unit later does not
    hand the entity back to the automatic scaling. Clearing the unit removes the
    user's override and re-enables it. An entity without a marker (installed
    before the marker existed, or whose first setup has not run yet) counts as
    integration-owned, so a unit chosen in that window is overwritten once.
    A unit pinned by the user also outranks the GB/GiB base option. Picking the
    very unit the integration currently shows changes nothing in the registry,
    so it cannot be told apart from no choice and stays automatic.
    """
    entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, format_unique_id(identity, description.key, reference)
    )
    if entity_id is None or (entry := ent_reg.async_get(entity_id)) is None:
        return

    unit, _ = scaled_data_unit(value, binary)
    sensor_options = dict(entry.options.get("sensor", {}))
    own_options = dict(entry.options.get(DOMAIN, {}))
    current = sensor_options.get(_UNIT_OPTION)
    written = own_options.get(_AUTO_UNIT_OPTION)
    if current is not None and written is not None and current != written:
        _LOGGER.debug("Keeping the user-chosen unit %s of %s", current, entity_id)
        if written != _USER_UNIT:
            own_options[_AUTO_UNIT_OPTION] = _USER_UNIT
            ent_reg.async_update_entity_options(entity_id, DOMAIN, own_options)
        return

    # Two writes on purpose: the public registry API replaces one options domain
    # per call, and the marker must live outside ``options["sensor"]`` (the entity
    # settings UI rewrites that domain). Both run synchronously in one loop tick.
    if current != unit:
        sensor_options[_UNIT_OPTION] = unit
        ent_reg.async_update_entity_options(entity_id, "sensor", sensor_options)
    if written != unit:
        own_options[_AUTO_UNIT_OPTION] = unit
        ent_reg.async_update_entity_options(entity_id, DOMAIN, own_options)


def _reset_stale_forced_unit(
    ent_reg: er.EntityRegistry,
    config_entry: TrueNASConfigEntry,
    identity: str,
    description: TrueNASSensorEntityDescription,
) -> None:
    """Undo a stale GB/GiB unit a past bug forced onto a fixed-unit description.

    The entities are found in the entity registry, not in the coordinator data:
    the reset needs no value, and the data of the app-stat sensors is still
    empty when the setup runs (``app.stats`` samples only arrive after the
    subscription), which would skip exactly the sensors this reset is for.
    """
    base = format_unique_id(identity, description.key)
    for entry in er.async_entries_for_config_entry(ent_reg, config_entry.entry_id):
        if entry.domain != "sensor" or entry.platform != DOMAIN:
            continue
        if entry.unique_id == base:
            _reset_entity_unit(ent_reg, identity, description, None)
        elif entry.unique_id.startswith(f"{base}-"):
            reference = entry.unique_id[len(base) + 1 :]
            _reset_entity_unit(ent_reg, identity, description, reference)


def _reset_entity_unit(
    ent_reg: er.EntityRegistry,
    identity: str,
    description: TrueNASSensorEntityDescription,
    reference: Any,
) -> None:
    """Clear a unit the pre-fix migration bug forced, back to the description's
    own unit.

    Before the GB_SCALED_UNITS scoping fix, every DATA_SIZE sensor -- including
    fixed-unit ones like app memory/block I/O -- was force-written to a
    GB/GiB-scaled unit on every startup. Since that bug no longer runs for
    these descriptions, any entity still holding a mismatched unit is a
    leftover from it; reset it and log the correction so it isn't a silent,
    permanent inconsistency for already-affected installs.

    The reset runs once per entity (``_UNIT_RESET_DONE_OPTION``): the bug it
    undoes is gone, so a unit the user picks afterwards must survive restarts.
    An entity created after the fix has no marker until its first setup, so a
    unit picked in that window is cleared once as well (the same one-off window
    ``_force_entity_unit`` documents).
    """
    entity_id = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, format_unique_id(identity, description.key, reference)
    )
    if entity_id is None or (entry := ent_reg.async_get(entity_id)) is None:
        return

    own_options = dict(entry.options.get(DOMAIN, {}))
    if own_options.get(_UNIT_RESET_DONE_OPTION):
        return

    target_unit = description.suggested_unit_of_measurement
    options = dict(entry.options.get("sensor", {}))
    current_unit = options.get(_UNIT_OPTION)
    if current_unit is not None and current_unit != target_unit:
        del options[_UNIT_OPTION]
        ent_reg.async_update_entity_options(entity_id, "sensor", options)
        _LOGGER.info(
            "Reset %s from a stale forced unit (%s) back to %s; a prior release's "
            "unit migration incorrectly applied the GB/GiB scale to this sensor",
            entity_id,
            current_unit,
            target_unit,
        )

    # Recorded last: a failed clean-up above is retried on the next setup.
    own_options[_UNIT_RESET_DONE_OPTION] = True
    ent_reg.async_update_entity_options(entity_id, DOMAIN, own_options)


# ---------------------------
#   _collect_active_unique_ids / _cleanup_orphaned_entities
# ---------------------------
def _handle_keyless(
    base: str, is_disabled: bool, active: set[str], live_bases: set[str]
) -> None:
    """Route a keyless entity base to the correct set for the cleanup decision."""
    if is_disabled:
        live_bases.add(base)
    else:
        active.add(base)


def _referenced_unique_ids(
    identity: str,
    description: TrueNASEntityDescription,
    data: dict[str, Any],
    honor_exclude: bool = True,
) -> set[str]:
    """Unique_ids the integration would create for one referenced description.

    Mirrors entity creation; the ``data_exclude`` filter (e.g. traffic sensors
    of a down interface) is only applied when ``honor_exclude`` is True.
    """
    ids: set[str] = set()
    for uid, vals in data.items():
        if honor_exclude and _is_uid_excluded(description, vals):
            continue
        ref = vals.get(description.data_reference)
        reference = ref if ref is not None else uid
        ids.add(format_unique_id(identity, description.key, reference))

    return ids


def _collect_active_unique_ids(
    identity: str, coordinator: TrueNASCoordinator
) -> tuple[set[str], set[str]]:
    """Return (active unique_ids, live bases) for the current TrueNAS objects.

    ``active`` is every unique_id the integration would create right now (see
    ``_referenced_unique_ids``). The ``data_exclude`` filter (e.g. traffic
    sensors of down interfaces) is only honoured when the
    BEHAVIOR_REMOVE_INACTIVE_NIC option is active; otherwise excluded entities
    are kept. ``live bases`` are the per-description id prefixes whose data
    domain currently holds data, so cleanup never wipes a whole group on a
    transient empty fetch.
    """
    behaviors = coordinator.config_entry.options.get(CONF_BEHAVIORS, DEFAULT_BEHAVIORS)
    honor_exclude = BEHAVIOR_REMOVE_INACTIVE_NIC in behaviors

    monitored = coordinator.config_entry.options.get(
        CONF_MONITORED_GROUPS, DEFAULT_MONITORED_GROUPS
    )
    disabled_data_paths = _build_disabled_data_paths(monitored)

    active: set[str] = set()
    live_bases: set[str] = set()
    known_app_names = coordinator.get_known_app_names()

    for description in _ALL_DESCRIPTIONS:
        _process_static_description(
            identity,
            description,
            disabled_data_paths,
            honor_exclude,
            active,
            live_bases,
            coordinator.data,
        )

    for description in _ALL_DESCRIPTIONS:
        new_active, new_live_bases = _process_dynamic_description(
            identity,
            description,
            coordinator.data,
            honor_exclude,
            disabled_data_paths,
            known_app_names,
        )
        active |= new_active
        live_bases |= new_live_bases

    return active, live_bases


def _build_disabled_data_paths(monitored: list[str]) -> set[str]:
    """Return the set of data paths for groups that are not monitored.

    GROUP_DATA_PATHS maps each monitor group to its top-level coordinator data
    key(s). Any group absent from ``monitored`` contributes its paths here so
    downstream entity creation can skip disabled domains.
    """
    disabled: set[str] = set()
    for group, paths in GROUP_DATA_PATHS.items():
        if group not in monitored:
            disabled.update(paths)
    return disabled


def _process_static_description(
    identity: str,
    description: TrueNASEntityDescription,
    disabled_data_paths: set[str],
    honor_exclude: bool,
    active: set[str],
    live_bases: set[str],
    data: dict[str, Any],
) -> None:
    """Process one static (data_dynamic_keys=False) description.

    Populates ``active`` with unique_ids for referenced objects that currently
    exist, and ``live_bases`` with the base unique_id when the data path is
    present. Keyless descriptions are handled by ``_handle_keyless``; referenced
    descriptions are expanded via ``_referenced_unique_ids``.
    """
    base = format_unique_id(identity, description.key)
    is_disabled_group = description.data_path in disabled_data_paths

    if not getattr(description, "data_reference", None):
        _handle_keyless(base, is_disabled_group, active, live_bases)
        return

    sub_data = data.get(description.data_path or "")
    if not sub_data and not is_disabled_group:
        return

    live_bases.add(base)
    if sub_data and not is_disabled_group:
        active |= _referenced_unique_ids(identity, description, sub_data, honor_exclude)


def _process_dynamic_description(
    identity: str,
    description: TrueNASEntityDescription,
    data: dict[str, Any],
    honor_exclude: bool,
    disabled_data_paths: set[str],
    known_app_names: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Return (new active ids, live bases) for one dynamic-key description.

    For ``data_dynamic_keys=True`` descriptions the top-level data mapping key
    becomes the entity uid. If ``data_composite_references`` is set, the leaf
    key from each nested object is appended (``uid::ref``); otherwise the
    referenced unique_ids are computed directly.
    """
    if not getattr(description, "data_dynamic_keys", False):
        return set(), set()

    base = format_unique_id(identity, description.key)
    live_bases: set[str] = {base}

    is_disabled_group = description.data_path in disabled_data_paths
    if is_disabled_group:
        return set(), live_bases

    if description.func == "TrueNASAppStatsSensor" and not getattr(
        description, "data_composite_references", ()
    ):
        # Standard (non-network) app_stats sensors are eagerly created from
        # get_known_app_names() rather than from app_stats data -- see
        # sensor.py's _discover_app_stats -- so cleanup must judge them by
        # the same source. Judging them by app_stats data here instead (as
        # every other dynamic description is) would treat every eagerly
        # created sensor without its own app_stats entry yet as an orphan
        # and delete+recreate it on every single poll.
        if not known_app_names:
            return set(), set()
        active_app_names = {
            format_unique_id(identity, description.key, name)
            for name in known_app_names
        }
        return active_app_names, live_bases

    ref = getattr(description, "data_reference", None)
    if not ref:
        return set(), live_bases

    sub_data = data.get(description.data_path or "")
    if not sub_data:
        # Transient empty fetch of the whole domain: report no live base, so
        # cleanup leaves the existing entities alone (same rule as
        # ``_process_static_description``). Reporting the base as live here
        # wiped every registry entry of the domain on each restart, because
        # "live but nothing active" means "all of them are orphans".
        return set(), set()

    active: set[str] = set()
    if getattr(description, "data_composite_references", ()):
        active |= _composite_references(identity, description, sub_data, honor_exclude)
    else:
        active |= _referenced_unique_ids(identity, description, sub_data, honor_exclude)

    return active, live_bases


# ---------------------------
#   Alert Service Handlers
# ---------------------------
def _resolve_config_entry(
    hass: HomeAssistant, entry_id: str | None
) -> tuple[TrueNASConfigEntry | None, dict[str, Any]]:
    """Resolve the target config entry; return (entry, {}) or (None, error_dict).

    Services are registered in ``async_setup`` (before any entry exists), so the
    target entry is validated here at call time: it must exist and be loaded.
    """
    entries: list[TrueNASConfigEntry] = hass.config_entries.async_entries(DOMAIN)
    loaded = [entry for entry in entries if entry.state is ConfigEntryState.LOADED]

    if entry_id:
        for entry in entries:
            if entry.entry_id != entry_id:
                continue
            if entry.state is not ConfigEntryState.LOADED:
                return None, {
                    "error": (
                        f"TrueNAS instance {entry_id} is not loaded "
                        f"(state: {entry.state.value})"
                    ),
                    "translation_key": "config_entry_not_loaded",
                    "translation_placeholders": {
                        "entry_id": entry_id,
                        "state": entry.state.value,
                    },
                }
            return entry, {}
        return None, {
            "error": f"TrueNAS instance {entry_id} not found",
            "translation_key": "config_entry_not_found",
            "translation_placeholders": {"entry_id": entry_id},
        }

    if not loaded:
        return None, {
            "error": "No TrueNAS instances configured",
            "translation_key": "no_config_entries",
            "translation_placeholders": {},
        }
    if len(loaded) != 1:
        return (
            None,
            {
                "error": (
                    f"Multiple TrueNAS instances ({len(loaded)}); "
                    "please specify config_entry"
                ),
                "translation_key": "multiple_config_entries",
                "translation_placeholders": {"count": str(len(loaded))},
            },
        )
    return loaded[0], {}


def _require_config_entry(
    hass: HomeAssistant, entry_id: str | None
) -> TrueNASConfigEntry:
    """Resolve the target config entry for a void service, raising on failure.

    Centralizes the error-dict-to-exception translation that every void
    service handler previously repeated after calling ``_resolve_config_entry``.
    """
    entry, error = _resolve_config_entry(hass, entry_id)
    if error or entry is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=error["translation_key"],
            translation_placeholders=error["translation_placeholders"],
        )
    return entry


async def _handle_alert_list(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """List all TrueNAS alerts with selectable properties."""
    entry, error = _resolve_config_entry(
        hass, call.data.get(SERVICE_ALERT_CONFIG_ENTRY)
    )
    if error or entry is None:
        return {"alerts": [], "error": error["error"]}

    alerts = await entry.runtime_data.api.query("alert.list")
    if not isinstance(alerts, list):
        return {"alerts": [], "error": "Unexpected alert.list response"}

    # Filter properties if specified
    props = call.data.get(SERVICE_ALERT_PROPERTIES, DEFAULT_ALERT_PROPERTIES)
    if props == "*":
        return {"alerts": alerts}

    prop_list = [p.strip() for p in props.split(",")]
    filtered = [{k: a[k] for k in prop_list if k in a} for a in alerts]
    return {"alerts": filtered}


async def _handle_alert_dismiss(hass: HomeAssistant, call: ServiceCall) -> None:
    """Dismiss a TrueNAS alert by UUID."""
    entry = _require_config_entry(hass, call.data.get(SERVICE_ALERT_CONFIG_ENTRY))

    if uuid := call.data.get(SERVICE_ALERT_UUID):
        await alert_action(entry.runtime_data, uuid, "dismiss")
    else:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="missing_alert_uuid",
            translation_placeholders={"action": "dismiss"},
        )


async def _handle_alert_restore(hass: HomeAssistant, call: ServiceCall) -> None:
    """Restore a TrueNAS alert by UUID."""
    entry = _require_config_entry(hass, call.data.get(SERVICE_ALERT_CONFIG_ENTRY))

    if uuid := call.data.get(SERVICE_ALERT_UUID):
        await alert_action(entry.runtime_data, uuid, "restore")
    else:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="missing_alert_uuid",
            translation_placeholders={"action": "restore"},
        )


async def _handle_passphrase_remove(hass: HomeAssistant, call: ServiceCall) -> None:
    """Remove a stored dataset passphrase by dataset path."""
    entry = _require_config_entry(hass, call.data.get(SERVICE_CONFIG_ENTRY))

    dataset_path = call.data.get(SERVICE_PASSPHRASE_DATASET_PATH, "").strip()
    if not dataset_path:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="missing_dataset_path"
        )

    existing = entry.data.get(CONF_DATASET_PASSPHRASES, {})
    if not isinstance(existing, dict) or dataset_path not in existing:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="passphrase_not_found",
            translation_placeholders={"dataset": dataset_path},
        )
    updated = {k: v for k, v in existing.items() if k != dataset_path}
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_DATASET_PASSPHRASES: updated},
    )


async def _handle_passphrase_list(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any]:
    """Return the dataset names that have a stored passphrase (no values)."""
    entry, error = _resolve_config_entry(hass, call.data.get(SERVICE_CONFIG_ENTRY))
    if error or entry is None:
        return {"datasets": [], "error": error["error"]}

    stored = entry.data.get(CONF_DATASET_PASSPHRASES, {})
    datasets = sorted(stored.keys()) if isinstance(stored, dict) else []
    return {"datasets": datasets}


# ---------------------------
#   async_setup
# ---------------------------
async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the domain-level services.

    Registration happens at integration setup (not per config entry) so the
    services exist independently of any entry; the handlers resolve and
    validate the target entry at call time (see ``_resolve_config_entry``).

    Each ``_handle_*`` function takes ``hass`` as its first argument only to
    receive it as a bound ``functools.partial`` here; the domain-level
    handlers below are thin wrappers with no logic of their own beyond that.
    """
    hass.services.async_register(
        DOMAIN,
        SERVICE_ALERT_DISMISS,
        functools.partial(_handle_alert_dismiss, hass),
        schema=SCHEMA_SERVICE_ALERT_DISMISS,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ALERT_RESTORE,
        functools.partial(_handle_alert_restore, hass),
        schema=SCHEMA_SERVICE_ALERT_RESTORE,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ALERT_LIST,
        functools.partial(_handle_alert_list, hass),
        schema=SCHEMA_SERVICE_ALERT_LIST,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PASSPHRASE_REMOVE,
        functools.partial(_handle_passphrase_remove, hass),
        schema=SCHEMA_SERVICE_PASSPHRASE_REMOVE,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PASSPHRASE_LIST,
        functools.partial(_handle_passphrase_list, hass),
        schema=SCHEMA_SERVICE_PASSPHRASE_LIST,
        supports_response=SupportsResponse.OPTIONAL,
    )

    return True


async def _async_teardown_failed_setup(coordinator: TrueNASCoordinator) -> None:
    """Stop the snapshot clean-up and close the API after a failed first refresh.

    The clean-up task may already be running (the refresh starts it before its
    last step can fail), so it is stopped before the connection it uses goes
    away. Each step logs its own failure; ``close()`` runs even if stopping
    raises or is cancelled, and a cancellation is never replaced by a
    ``close()`` error.
    """
    try:
        await coordinator.stop_snapshot_cleanup()
    except Exception:
        _LOGGER.exception("Error stopping the snapshot clean-up after failed setup")
    finally:
        try:
            await coordinator.api.close()
        except Exception:
            _LOGGER.exception("Error closing TrueNAS connection after failed setup")


# ---------------------------
#   async_setup_entry
# ---------------------------
async def async_setup_entry(
    hass: HomeAssistant, config_entry: TrueNASConfigEntry
) -> bool:
    """Set up TrueNAS config entry."""
    coordinator = TrueNASCoordinator(hass, config_entry)
    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        # _async_ensure_connected() opens the websocket before this failure
        # point, but runtime_data (which async_unload_entry needs to find the
        # coordinator) is only set below, after first refresh succeeds -- so a
        # failed first refresh would otherwise leak the open connection on
        # every retry. Whatever ends the refresh (ConfigEntryNotReady, a
        # rejected key, a cancelled setup) leaves the clean-up task and the
        # connection to be released here. The teardown is guarded so a hiccup
        # can't mask the exception HA needs to see (e.g. to schedule a retry).
        await _async_teardown_failed_setup(coordinator)
        raise
    config_entry.runtime_data = coordinator
    migrate_entry_identity_namespace(hass, config_entry)
    unique_id_renames = migrate_legacy_unique_ids(
        hass, config_entry, coordinator, _ALL_DESCRIPTIONS
    )
    migrate_legacy_device_identifier(
        hass,
        config_entry.entry_id,
        resolve_entry_identity(config_entry),
        coordinator.data["system_info"]["hostname"],
    )
    coordinator.system_device_id = register_system_device(
        hass, config_entry, coordinator
    )

    # Community-Edition rename: free the legacy "truenas" entity_ids before the
    # platforms create the new entities (no-op until the domain is renamed).
    adopted = await async_adopt_legacy_entities(hass, config_entry, unique_id_renames)

    _migrate_data_size_units(hass, config_entry, coordinator)
    _cleanup_orphaned_entities(hass, config_entry, coordinator)

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    # Re-attach the freed legacy entity_ids now that the new entities exist, then
    # report the outcome once (validation checks + guide link + rollback hint).
    finalize_legacy_adoption(hass, adopted)
    async_notify_migration_result(hass, config_entry, adopted)

    # Re-run entity discovery on every coordinator refresh so entities for newly
    # appearing objects (e.g. a network interface coming up, a new pool/dataset)
    # are created without requiring an integration reload. The discovery handler
    # (entity.async_add_entities) expects the coordinator as its argument and does
    # not request another refresh, so this does not create a refresh loop.
    @callback
    def _handle_coordinator_refresh() -> None:
        async_dispatcher_send(hass, SIGNAL_UPDATE_SENSORS, coordinator)

    config_entry.async_on_unload(
        coordinator.async_add_listener(_handle_coordinator_refresh)
    )

    async def _handle_push_action(event: Event) -> None:
        """Start an app when the "start" button of a watchdog push is tapped."""
        await coordinator.async_handle_watchdog_notification(
            str(event.data.get("action", ""))
        )

    config_entry.async_on_unload(
        hass.bus.async_listen("mobile_app_notification_action", _handle_push_action)
    )

    return True


async def _async_stop_coordinator(coordinator: TrueNASCoordinator) -> None:
    """Stop the coordinator's background work and close its connection.

    Every step runs even when another one fails or Home Assistant cancels the
    unload meanwhile (the clean-up stop waits for its task): the platforms are
    already unloaded, so a skipped stop would leave a consumer running and a
    skipped close the connection open. A failure is logged and a cancellation
    is raised again once everything has run.
    """
    stops = (
        coordinator.stop_snapshot_cleanup,
        coordinator.stop_app_stats,
        coordinator.stop_alerts,
        coordinator.stop_service_push,
        coordinator.stop_pool_push,
        coordinator.stop_cloudsync_push,
        coordinator.stop_replication_push,
        coordinator.stop_rsync_push,
        coordinator.stop_vm_push,
        coordinator.stop_container_push,
        coordinator.stop_app_push,
        coordinator.api.close,
    )
    cancelled: asyncio.CancelledError | None = None
    for stop in stops:
        try:
            await stop()
        except asyncio.CancelledError as err:  # NOSONAR re-raised after the loop
            cancelled = cancelled or err
        except Exception:
            _LOGGER.exception(
                "Error during TrueNAS unload step %s", getattr(stop, "__name__", "?")
            )
    if cancelled is not None:
        raise cancelled


# ---------------------------
#   async_unload_entry
# ---------------------------
async def async_unload_entry(
    hass: HomeAssistant, config_entry: TrueNASConfigEntry
) -> bool:
    """Unload TrueNAS config entry."""

    if unload_ok := await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    ):
        coordinator = get_truenas_coordinator(config_entry)
        try:
            if coordinator is not None:
                await _async_stop_coordinator(coordinator)
        finally:
            # Also on a cancelled unload: every stop and the close have been
            # attempted, so runtime_data must not keep handing out the coordinator.
            if hasattr(config_entry, "runtime_data"):
                del config_entry.runtime_data
            clear_persisted_connection_failing(hass, config_entry.entry_id)
            # Last, so a failure here cannot skip the cleanup above. No poll runs
            # after unload, so the issue is withdrawn here, also on a cancelled stop.
            if coordinator is not None:
                try:
                    coordinator.withdraw_statistics_issue_if_spook()
                except Exception:  # noqa: BLE001 - never replace an in-flight unload error
                    _LOGGER.exception(
                        "Could not withdraw the statistics repair for entry %s",
                        config_entry.entry_id,
                    )

    return unload_ok


# ---------------------------
#   async_remove_entry
# ---------------------------
# S7503 false positive: Home Assistant awaits this hook, so it must be async.
async def async_remove_entry(  # NOSONAR
    hass: HomeAssistant, config_entry: TrueNASConfigEntry
) -> None:
    """Withdraw the entry's Repairs issues that nothing else would clear.

    Home Assistant before 2026.11 does not tie issues to their config entry,
    and the rollback issue is not tied to it on any version. The entry is
    unloaded here; a refresh that was still running finds the entry gone and no
    longer raises the statistics issue.

    The orphaned legacy entry issue stays on purpose: it names the old entry
    itself, so its repair still works once this entry is gone.
    """
    entry_id = config_entry.entry_id
    ir.async_delete_issue(hass, DOMAIN, username_issue_id(entry_id))
    ir.async_delete_issue(hass, DOMAIN, statistics_issue_id(entry_id))
    ir.async_delete_issue(hass, DOMAIN, migration_rollback_issue_id(entry_id))
    async_withdraw_app_watchdog_issues(hass, entry_id)
