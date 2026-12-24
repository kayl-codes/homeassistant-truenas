"""TrueNAS Controller."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection, Hashable, Mapping
from dataclasses import dataclass, fields, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from typing import Any

from aiotruenas import (
    InterfaceTraffic,
    NetworkInterface,
    SystemInfo,
    SystemStats,
    TrueNASState,
    TrueNASSystem,
)
from aiotruenas.exceptions import (
    TrueNASCallError,
    TrueNASError,
    TrueNASMalformedResponseError,
)
from homeassistant.components.recorder.statistics import (
    get_last_statistics,
    list_statistic_ids,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_API_KEY,
    CONF_HOST,
    CONF_NAME,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    HomeAssistantError,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .api import SECRET_SCRUB_FILTER, TrueNASAPI, _summarize_payload, scrub_exception
from .apiparser import ApiValueSpec, parse_api
from .app_watchdog import (
    AppWatchdog,
    WatchAction,
    watchdog_mode,
    watchdog_start_action_id,
)
from .const import (
    APP_ON_STATES,
    APP_UPDATE_JOB_ACTIVE_STATES,
    APP_UPGRADE_SNAPSHOT_PREFIX,
    BEHAVIOR_SKIP_DISABLED_CRONJOBS,
    CONF_BEHAVIORS,
    CONF_MONITORED_GROUPS,
    CONF_POLL_INTERVAL,
    CONF_SNAPSHOT_RETENTION_DAYS,
    CONF_STATISTICS_CLEANUP_IGNORED,
    CONF_WATCHDOG_AUTO_START_APPS,
    CONF_WATCHDOG_MONITOR_APPS,
    CONF_WATCHDOG_NOTIFY,
    DEFAULT_MONITORED_GROUPS,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_SNAPSHOT_RETENTION_DAYS,
    DOMAIN,
    ERR_INVALID_KEY,
    ISSUE_APP_START_FAILED,
    ISSUE_APP_STOPPED,
    ISSUE_LEGACY_ENTRY_ORPHANED,
    ISSUE_MIGRATION_ROLLBACK,
    ISSUE_STATISTICS_ORPHANED,
    ISSUE_USERNAME_UNKNOWN,
    LEGACY_DOMAIN,
    MAX_SNAPSHOT_RETENTION_DAYS,
    MIGRATION_LEGACY_ENTRY_ID,
    MIGRATION_RECORDS,
    MONITOR_GROUP_CLOUDSYNC,
    MONITOR_GROUP_CONTAINERS,
    MONITOR_GROUP_CRONJOBS,
    MONITOR_GROUP_DATASETS,
    MONITOR_GROUP_DIRECTORY_SERVICES,
    MONITOR_GROUP_REPLICATION,
    MONITOR_GROUP_RSYNC,
    MONITOR_GROUP_SNAPSHOTS,
    MONITOR_GROUP_UPS,
    MONITOR_GROUP_VMS,
    SPOOK_DOMAIN,
    WATCHDOG_BOOT_GRACE_SEC,
    WATCHDOG_PUSH_MAX_ATTEMPTS,
)
from .event_push import SubscriptionCircuitBreaker, SubscriptionPushConsumer
from .helper import async_legacy_code_installed, async_legacy_integration_resolvable

_LOGGER = logging.getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)

_CORE_GET_JOBS = "core.get_jobs"


def _supports_config_entry_id(func: Callable[..., Any]) -> bool:
    """Return True when ``func`` accepts a ``config_entry_id`` keyword."""
    return "config_entry_id" in inspect.signature(func).parameters


# Home Assistant 2026.11+ accepts config_entry_id on async_create_issue and removes
# the issue together with the entry; older releases raise TypeError on that keyword.
_ISSUE_SUPPORTS_CONFIG_ENTRY_ID = _supports_config_entry_id(ir.async_create_issue)


def username_issue_id(entry_id: str) -> str:
    """Return the per-entry Repairs issue id for an unknown API key owner."""
    return f"{ISSUE_USERNAME_UNKNOWN}_{entry_id}"


def statistics_issue_id(entry_id: str) -> str:
    """Return the per-entry Repairs issue id for orphaned statistics."""
    return f"{ISSUE_STATISTICS_ORPHANED}_{entry_id}"


def migration_rollback_issue_id(entry_id: str) -> str:
    """Return the per-entry Repairs issue id for the migration rollback."""
    return f"{ISSUE_MIGRATION_ROLLBACK}_{entry_id}"


# How long note_expected_disconnect()'s dedup pre-arming stays valid; see
# TrueNASCoordinator._expected_disconnect_reason.
_EXPECTED_DISCONNECT_GRACE = timedelta(minutes=15)

# How often the optional app-upgrade snapshot clean-up may run, how soon it is
# retried after a failed listing or a capped run, and how many snapshots one run
# deletes (see TrueNASCoordinator.cleanup_upgrade_snapshots). The time budget
# (seconds) starts before the listing and stops a run from starting further
# deletions when TrueNAS answers slowly (checked between deletions), which keeps
# a run short; the rest follows with the hourly retry.
_SNAPSHOT_CLEANUP_INTERVAL = timedelta(hours=24)
_SNAPSHOT_CLEANUP_RETRY = timedelta(hours=1)
_SNAPSHOT_DELETE_LIMIT = 20
_SNAPSHOT_DELETE_BUDGET = 30.0
# How long an unload waits for a running clean-up to follow its cancellation
# (seconds); a call stuck in the client must not hold up the unload.
_SNAPSHOT_CLEANUP_STOP_TIMEOUT = 10.0


def _snapshot_creation_epoch(snapshot: Mapping[str, Any]) -> int | None:
    """Return a snapshot's creation time (epoch seconds), or None if unknown."""
    props = snapshot.get("properties")
    creation = props.get("creation") if isinstance(props, Mapping) else None
    raw = creation.get("rawvalue") if isinstance(creation, Mapping) else None
    # bool is an int subclass: ``True`` would read as "created at epoch 1".
    if raw is None or isinstance(raw, bool):
        return None
    # int() would truncate 1.5 to 1; a text value like "1.5" is already rejected
    # by int(), so a fractional float is held to the same standard.
    if isinstance(raw, float) and not raw.is_integer():
        return None
    try:
        created = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    # A snapshot cannot predate the epoch: 0 or less is malformed, not ancient.
    return created if created > 0 else None


def _expired_upgrade_snapshot_name(snap: Any, cutoff_epoch: float) -> str | None:
    """Return the snapshot's name if it is an expired, unheld app-upgrade snapshot."""
    if not isinstance(snap, Mapping):
        return None
    holds = snap.get("holds")
    if not isinstance(holds, Mapping | list | tuple):
        _LOGGER.debug(
            "Not deleting app upgrade snapshot %s: hold information is "
            "missing or malformed",
            snap.get("name"),
        )
        return None
    name = snap.get("name")
    if (
        holds
        or not isinstance(name, str)
        or not name.partition("@")[2].startswith(APP_UPGRADE_SNAPSHOT_PREFIX)
    ):
        return None
    created = _snapshot_creation_epoch(snap)
    return name if created is not None and created < cutoff_epoch else None


def _expired_upgrade_snapshots(snapshots: Any, cutoff_epoch: float) -> list[str]:
    """Return the names of app-upgrade snapshots created before the cutoff.

    Deliberately strict, because deleting a snapshot cannot be undone: only
    ``<dataset>@ix-app-upgrade-...`` names qualify (re-checked here even though
    the query already filters server-side), snapshots with holds are left to
    their owner, and one whose age is unknown is never deleted. The hold
    information must be present and empty: a snapshot whose ``holds`` key is
    missing or malformed is treated as possibly held and skipped.
    """
    if not isinstance(snapshots, list):
        return []
    names = (_expired_upgrade_snapshot_name(snap, cutoff_epoch) for snap in snapshots)
    return [name for name in names if name is not None]


# hass.data[DOMAIN] key for the cross-instance _connection_failing marker; see
# TrueNASCoordinator._set_connection_failing.
_DATA_CONNECTION_FAILING = "connection_failing_by_entry"

# Shown when system.info itself is denied (EACCES) -- typically an API key
# whose user lost its TrueNAS role after setup. The config flow catches the
# same condition at setup time (see TrueNASAPI.connection_test).
_INTERFACE_QUERY_MALFORMED = "Malformed 'interface.query' response: %s"
_INTERFACE_QUERY_NO_USABLE_ENTRY = (
    "'interface.query' returned no usable interface; keeping the previous interfaces"
)
_INTERFACE_QUERY_RECOVERED = "'interface.query' response recovered"

_SYSTEM_INFO_PERMISSION_DENIED = (
    "The TrueNAS API key's user is not allowed to read system information"
    " (EACCES). Give that user at least the Read-Only Administrator privilege"
    " in TrueNAS"
)


def _connection_fingerprint(config_entry: ConfigEntry) -> str:
    """Fingerprint the connection-identifying parts of config_entry.data.

    Stored alongside the persisted _connection_failing marker (see
    _seed_connection_failing) so the marker self-invalidates when the user
    reconfigures the entry to a different host/API key, instead of relying
    on the marker being explicitly cleared. That reliance would be broken:
    Home Assistant's own ConfigEntry.async_unload returns early WITHOUT
    calling this integration's async_unload_entry whenever the entry isn't
    currently ConfigEntryState.LOADED -- which is exactly the state
    (SETUP_RETRY) a reconfigure-while-unreachable happens from, so
    clear_persisted_connection_failing would never run for the one case
    this whole mechanism is meant to protect. The API key is hashed rather
    than stored so it isn't duplicated in hass.data in recoverable form.
    CONF_VERIFY_SSL is included alongside host/API key: it's set via the
    same reconfigure flow (config_flow.py) and changes how the connection
    is actually established, so a reconfigure that flips it while the host
    stays unreachable should also get a fresh ERROR diagnostic rather than
    silently inheriting the previous setting's dedup state (caught by
    Sourcery on PR #153). CONF_USERNAME is included for the same reason: it
    selects the login method and can be changed on its own.
    """
    raw = (
        f"{config_entry.data[CONF_HOST]}|{config_entry.data[CONF_API_KEY]}"
        f"|{config_entry.data[CONF_VERIFY_SSL]}"
        f"|{config_entry.data.get(CONF_USERNAME, '')}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _seed_connection_failing(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> str | None:
    """Read the persisted connection-failure marker for config_entry, if any.

    Returns the last-seen TrueNAS ERR_* code, so a coordinator recreated by a
    Home Assistant setup retry not only remembers *that* it was failing (see
    TrueNASCoordinator._connection_failing) but *why* (see
    TrueNASCoordinator._connection_failing_error) -- letting it re-log ERROR
    once if the failure reason changes mid-outage, instead of silently
    freezing on whatever error was first seen. Returns None both when never
    failing and when the persisted marker's fingerprint no longer matches
    config_entry's current host/API key -- see _connection_fingerprint --
    since that means the previous failure was against a different,
    now-irrelevant target. A genuine HA restart also sees None, since
    hass.data is wiped with the process.
    """
    by_entry = hass.data.get(DOMAIN, {}).get(_DATA_CONNECTION_FAILING, {})
    marker = by_entry.get(config_entry.entry_id)
    if marker is None or marker[0] != _connection_fingerprint(config_entry):
        return None
    return marker[1]  # type: ignore[no-any-return]


def clear_persisted_connection_failing(hass: HomeAssistant, entry_id: str) -> None:
    """Drop entry_id's persisted _connection_failing marker, if any.

    Best-effort hygiene call from async_unload_entry, for the entries it
    does run for (unloading a currently-LOADED entry): frees the marker a
    little sooner than waiting for the next successful reconnect or an HA
    restart. NOT relied upon for correctness -- see _connection_fingerprint
    for why a reconfigure away from a stuck SETUP_RETRY entry bypasses
    async_unload_entry entirely, and is instead handled by the fingerprint
    check in _seed_connection_failing.
    """
    hass.data.get(DOMAIN, {}).get(_DATA_CONNECTION_FAILING, {}).pop(entry_id, None)


# Job-progress fields shared by the cloudsync, replication and rsync queries.
_JOB_PROGRESS_VALS: list[ApiValueSpec] = [
    {
        "name": "time_started",
        "source": "job/time_started/$date",
        "default": 0,
        "convert": "utc_from_timestamp",
    },
    {
        "name": "time_finished",
        "source": "job/time_finished/$date",
        "default": 0,
        "convert": "utc_from_timestamp",
    },
    {"name": "job_percent", "source": "job/progress/percent", "default": 0},
    {
        "name": "job_description",
        "source": "job/progress/description",
        "default": "unknown",
    },
]

# Cloudsync and rsync report their status via the last job (job/state).
# Replication has its own persistent ``state`` object (``state/state``) — the
# value shown in the TrueNAS WebUI — and overrides this (see get_replication, #34).
_JOB_STATUS_VALS: list[ApiValueSpec] = [
    {"name": "state", "source": "job/state", "default": "unknown"},
    *_JOB_PROGRESS_VALS,
]

# Certificate expiry monitoring (certificate.query).
_CERTIFICATE_VALS: list[ApiValueSpec] = [
    {"name": "id", "default": 0},
    {"name": "name", "default": "unknown"},
    {"name": "identity", "source": "_identity", "default": "unknown"},
    {"name": "cert_type", "default": "unknown"},
    {"name": "common", "default": ""},
    {
        "name": "until",
        "default": None,
        "convert": "human_date_to_utc",
    },
    {"name": "expired", "type": "bool", "default": False},
    {"name": "renew_days", "default": 0},
]


def _assign_certificate_identities(
    certificates: list[Any], poisoned_commons: set[str]
) -> None:
    """Set each raw certificate entry's ``_identity`` key in place.

    Uses ``common`` when it is both non-empty and has never collided across
    a poll, else falls back to the always-unique ``name`` -- see
    ``get_certificates`` for why a shared ``common`` cannot be used as-is.

    A common shared by more than one certificate in this poll is added to
    ``poisoned_commons`` (mutated in place) and stays poisoned on every
    later poll, even once the collision disappears (e.g. one of the
    certificates is deleted). Without that persistence, the surviving
    certificate's identity would flip from ``name`` back to ``common`` as
    soon as it becomes unique again, changing its unique_id and orphaning
    its own recorder statistics -- the exact failure this migration exists
    to prevent (Sourcery finding on an earlier version of this fix).
    """
    common_counts: dict[str, int] = {}
    for cert in certificates:
        if isinstance(cert, dict) and cert.get("common"):
            common_counts[cert["common"]] = common_counts.get(cert["common"], 0) + 1
    poisoned_commons.update(
        common for common, count in common_counts.items() if count > 1
    )
    for cert in certificates:
        if not isinstance(cert, dict):
            continue
        common = cert.get("common")
        cert["_identity"] = (
            common if common and common not in poisoned_commons else cert.get("name")
        )


# ---------------------------
#   misc helpers
# ---------------------------
def _as_str_keyed(data: dict[Hashable, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Convert a TrueNASState endpoint map's uid-typed keys to str for self.ds.

    ``TrueNASState`` types object ids as ``Hashable`` (some uids, e.g. cronjob
    ids, are ints at the API level); ``self.ds`` has always been str-keyed
    end to end here, so convert at the boundary rather than widening self.ds's
    declared type for every not-yet-migrated endpoint.
    """
    return {str(uid): values for uid, values in data.items()}


@dataclass(frozen=True, slots=True)
class TrueNASData:
    """Typed system snapshot the system sensors' ``value_fn`` read.

    Built from the last valid ``TrueNASSystem`` results. A value TrueNAS did
    not report keeps the one it reported before, as the ``ds`` keys these
    sensors read before did, and stays ``None`` until it is first known.
    """

    info: SystemInfo | None = None
    interfaces: Mapping[str, NetworkInterface] = dataclass_field(default_factory=dict)
    stats: SystemStats | None = None


def _keep_known[T: (SystemInfo, SystemStats, InterfaceTraffic)](
    previous: T | None, current: T
) -> T:
    """Return ``current`` with every ``None`` field filled in from ``previous``."""
    if previous is None:
        return current
    known = {
        item.name: getattr(previous, item.name)
        for item in fields(current)
        if getattr(current, item.name) is None
    }
    return replace(current, **known)


_UNKNOWN = "unknown"

# Netdata graphs get_system_stats() queries; cputemp only on a system not
# known to be virtual (see _systemstats_graphs).
_SYSTEMSTATS_GRAPHS = ("cpu", "memory", "arcsize", "interface")
_GRAPH_CPUTEMP = "cputemp"


def _apply_system_info(info: dict[str, Any], system_info: SystemInfo) -> None:
    """Write the device-info fields of ``system_info`` onto ``ds["system_info"]``.

    Keeps the keys and resting value ("unknown") of the former ``TrueNASState``
    endpoint, which the device info, the update entity and the version parsing
    read. The system sensors read ``system_data`` instead.
    """
    info["version"] = system_info.version or _UNKNOWN
    info["hostname"] = system_info.hostname or _UNKNOWN
    info["system_serial"] = system_info.serial or _UNKNOWN
    info["system_product"] = system_info.product or _UNKNOWN
    info["system_manufacturer"] = system_info.manufacturer or _UNKNOWN


def _retain_known_system_info(
    previous: SystemInfo | None, current: SystemInfo
) -> SystemInfo:
    """Return ``current`` with the values ``previous`` already knew.

    A field ``system.info`` did not report keeps its previous value, as the
    former ``ds`` keys did. That includes ``is_virtual`` (whether
    ``get_system_stats`` queries ``cputemp``) and ``physical_memory`` (memory
    usage percent), so a later ``system.info`` that lacks them does not flip
    the stats to a VM-less or memory-less view; a ``physical_memory`` of 0
    counts as missing too.
    """
    if current.physical_memory == 0:
        current = replace(current, physical_memory=None)
    return _keep_known(previous, current)


def _retain_known_system_stats(
    previous: SystemStats | None,
    current: SystemStats,
    interface_ids: Collection[str],
) -> SystemStats:
    """Return ``current`` with the readings ``previous`` already had.

    A graph that failed or had no reading leaves its fields ``None``; like
    the former ``ds`` keys, they keep their previous reading, and so does
    the throughput of an interface missing from ``current`` while TrueNAS
    still reports that interface. Like ``ds["interface"]``, the result only
    holds throughput of the interfaces TrueNAS reports (``interface_ids``).
    """
    known = previous.interfaces if previous else {}
    interfaces = {
        interface_id: traffic
        for interface_id, traffic in known.items()
        if interface_id in interface_ids
    }
    for interface_id, traffic in current.interfaces.items():
        if interface_id in interface_ids:
            interfaces[interface_id] = _keep_known(known.get(interface_id), traffic)
    return replace(_keep_known(previous, current), interfaces=interfaces)


def _systemstats_graphs(system_info: SystemInfo | None) -> tuple[str, ...]:
    """Return the netdata graphs ``get_system_stats(system_info)`` queries."""
    if system_info is not None and system_info.is_virtual is True:
        return _SYSTEMSTATS_GRAPHS
    return (*_SYSTEMSTATS_GRAPHS, _GRAPH_CPUTEMP)


def _graphs_without_reading(
    stats: SystemStats, graphs: tuple[str, ...], interface_ids: Collection[str]
) -> set[str]:
    """Return the queried ``graphs`` that answered without a usable reading.

    The caller reports them as stale like failed ones. ``interface`` counts
    as without reading when no interface TrueNAS reports (``interface_ids``)
    got a receive or transmit rate; with no interface at all it is left out.
    """
    no_reading = {
        graph
        for graph, value in (
            ("cpu", stats.cpu_usage_percent),
            ("arcsize", stats.arc_size),
            ("memory", stats.memory_available),
            (_GRAPH_CPUTEMP, stats.cpu_temperature),
        )
        if value is None
    }
    if interface_ids and not any(
        traffic.rx_kbps is not None or traffic.tx_kbps is not None
        for interface_id, traffic in stats.interfaces.items()
        if interface_id in interface_ids
    ):
        no_reading.add("interface")
    return no_reading.intersection(graphs) - stats.failed_graphs.keys()


def _stale_graph_reason(error: TrueNASError | None) -> str:
    """Describe why a netdata graph is stale, for the staleness warning."""
    return "no usable reading" if error is None else str(scrub_exception(error))


def _apply_network_interfaces(
    current: dict[str, dict[str, Any]], interfaces: Mapping[str, NetworkInterface]
) -> dict[str, dict[str, Any]]:
    """Build ``ds["interface"]`` from a ``get_network_interfaces`` result.

    Keeps the keys and values of the former ``TrueNASState`` endpoint, which
    passed TrueNAS's values through: TrueNAS always sends the text keys,
    blank when unset (e.g. most descriptions), and aiotruenas maps blank to
    ``None``, so ``None`` text becomes ``""`` again; an unknown MTU stays
    ``None``. An interface that is still reported keeps its entry dict; one
    TrueNAS no longer reports is dropped. Throughput is in ``system_data``.
    """
    result: dict[str, dict[str, Any]] = {}
    for interface_id, interface in interfaces.items():
        entry = current.get(interface_id)
        if entry is None:
            entry = {}
        entry.update(
            id=interface.id,
            name=interface.name or "",
            description=interface.description or "",
            mtu=interface.mtu,
            link_state=interface.link_state or "",
            active_media_type=interface.active_media_type or "",
            active_media_subtype=interface.active_media_subtype or "",
            link_address=interface.link_address or "",
            link_up=interface.link_up is True,
        )
        result[interface_id] = entry
    return result


def _upgrade_job_app(job: Any) -> str | None:
    """App name of a still-active ``app.upgrade`` job, else ``None``.

    ``app.upgrade`` takes the app name as its first argument; anything that
    is not a well-formed active job is skipped.
    """
    if (
        not isinstance(job, dict)
        or not job.get("id")
        or job.get("method") != "app.upgrade"
        or job.get("state") not in APP_UPDATE_JOB_ACTIVE_STATES
    ):
        return None
    args = job.get("arguments")
    return str(args[0]) if isinstance(args, list) and args and args[0] else None


def _is_truenas_sensor_id(statistic_id: str, device_slug: str) -> bool:
    """Return True if a recorder statistic_id looks like *this entry's* sensor.

    Entity ids vary across versions and instance names (``sensor.truenas_...``,
    ``sensor.system_truenas_...`` and custom names whose slug merges the domain
    into a longer token, e.g. ``sensor.truenasviacfnoauth_...``). Match the
    per-entry device-name slug as a substring of the id's remainder after
    ``sensor.`` rather than as an exact token or fixed prefix, so every
    orphaned variant is caught.

    ``device_slug`` must be ``slugify(config_entry.data[CONF_NAME])`` for the
    entry doing the detection, not a fixed constant: entity ids are slugged
    from the *device* name, which is user-chosen per entry (e.g. "TrueNAS
    nuc13" vs "TrueNAS x11dpu" to tell multiple instances apart). Matching a
    single global slug instead used to make every entry's coordinator flag
    every *other* entry's orphaned statistics too, since all of them contain
    the same "truenas" substring -- producing one duplicate Repairs issue per
    config entry for the same global orphan list on multi-entry installs
    (#61). An empty ``device_slug`` (e.g. a blank device name) is rejected
    outright, since an empty string would otherwise match every id.
    """
    if not device_slug or not statistic_id.startswith("sensor."):
        return False
    return device_slug in statistic_id[len("sensor.") :]


def _count_statistics_with_data(hass: HomeAssistant, statistic_ids: list[str]) -> int:
    """Return how many of the given statistic_ids still hold data points.

    Runs inside the recorder executor: one indexed ``LIMIT 1`` lookup per id, so
    the cost stays flat even for a large orphan backlog. The requested column
    types are irrelevant for the mere existence check, and the set literal must
    stay inside the loop rather than becoming a shared constant: every
    ``get_last_statistics`` call discards impossible columns from the set it is
    handed, *in place*, so a reused set would erode with each id.
    """
    return sum(
        1
        for statistic_id in statistic_ids
        if get_last_statistics(hass, 1, statistic_id, False, {"mean", "state", "sum"})
    )


# Typed alias: a TrueNAS config entry carries its coordinator as runtime_data.
type TrueNASConfigEntry = ConfigEntry[TrueNASCoordinator]


def async_withdraw_app_watchdog_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Withdraw the app watchdog repairs of an entry that is being removed."""
    prefixes = (
        f"{ISSUE_APP_STOPPED}_{entry_id}_",
        f"{ISSUE_APP_START_FAILED}_{entry_id}_",
    )
    own = [
        issue_id
        for domain, issue_id in ir.async_get(hass).issues
        if domain == DOMAIN and issue_id.startswith(prefixes)
    ]
    for issue_id in own:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


def get_truenas_coordinator(
    config_entry: ConfigEntry[Any] | None,
) -> TrueNASCoordinator | None:
    """Return the coordinator stored as ``runtime_data``, or ``None`` if unset.

    ``runtime_data`` is a bare annotation on ``ConfigEntry`` with no default, so
    direct attribute access raises ``AttributeError`` before ``__init__`` has
    assigned it (or after ``async_unload_entry`` has cleared it). Centralizing
    the ``getattr`` fallback here keeps every call site safe without repeating
    the same guard.
    """
    return getattr(config_entry, "runtime_data", None)


def _unwrap_app_stats_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Unwrap collection_update envelope; return inner params/fields dict or None."""
    params = msg.get("params")
    if (
        msg.get("method") == "collection_update"
        and isinstance(params, dict)
        and isinstance(params.get("fields"), list)
    ):
        return params
    return msg if isinstance(msg.get("fields"), list) else None


# Maps each coordinator job (by method name) to the self.ds key(s) it owns,
# used by is_data_path_failing() to decide which entities go unavailable
# while a job is persistently failing (see _run_job/self._job_failing).
# get_smb and get_ups are included here even though their TrueNASState
# methods never raise for a failed/malformed API response (that case is
# covered via _STALE_ENDPOINT_DATA_PATHS/stale_endpoints instead, below) --
# kept as defense in depth for an exception that isn't a TrueNASError (e.g.
# a bug in the domain layer itself, or something below aiotruenas's own
# TrueNASError wrapping) and so does propagate out of the get_*() call:
# TrueNASState.stale_endpoints's own docstring is explicit that "a primary
# get_* that fails by raising is not reflected here", so without a
# _JOB_DATA_PATHS entry that case would go entirely untracked.
# get_systemstats is intentionally omitted: it writes nothing onto ds (its
# readings live in system_data), so mapping it to "system_info"/"interface"
# would wrongly mark unrelated entities (hostname, version, uptime, ...)
# unavailable whenever only a netdata-graph fetch fails -- it tracks its own
# graph failures via _log_systemstats_staleness instead. get_updatecheck
# (throttled, not in the regular jobs list) is likewise omitted: a failed
# update check only skips this poll's check
# (see _async_update_data), it never wipes update_* out of system_info.
_JOB_DATA_PATHS: dict[str, tuple[str, ...]] = {
    "get_systeminfo": ("system_info",),
    "get_interface": ("interface",),
    "get_pool": ("pool",),
    "get_dataset": ("dataset",),
    "get_disk": ("disk",),
    "get_vm": ("vm",),
    "get_container": ("container",),
    "get_directoryservices": ("directoryservices",),
    "get_alerts": ("alerts",),
    "get_certificates": ("certificate",),
    "get_arc": ("arc",),
    "get_smb": ("smb",),
    "get_ups": ("ups",),
    "get_service": ("service",),
    "get_cloudsync": ("cloudsync",),
    "get_replication": ("replication",),
    "get_rsync": ("rsynctask",),
    "get_snapshottask": ("snapshottask",),
    "get_scrub": ("scrub",),
    "get_app": ("app",),
    "get_app_stats": ("app_stats",),
    "get_cronjob": ("cronjob",),
}

# self.ds keys whose backing TrueNASState.get_*() method can silently fall
# back to a cached/malformed-primary-result snapshot without raising -- see
# TrueNASState.stale_endpoints's docstring (aiotruenas>=1.5.5, the first
# release where its known gaps -- e.g. "dataset" below -- were closed).
# Checked by is_data_path_failing() in addition to _JOB_DATA_PATHS so these
# entities don't stay "available" forever on a stuck upstream fetch.
# Deliberately an explicit allowlist, not "any name state.stale_endpoints
# returns": every name stale_endpoints can report for an endpoint this
# coordinator still reads through TrueNASState is listed below.
# "system_info" and "interface" are not: they come from TrueNASSystem, which
# raises on a malformed response; get_systeminfo()/get_interface() then keep
# the previous values and set self._system_info_stale/self._interface_stale
# instead, which is_data_path_failing() checks directly. Unlike the ha-core
# fork of this integration, "service"/"vm" are ALSO included below: this
# coordinator (unlike that fork) already calls TrueNASState.get_service()/
# get_vm() directly, and their malformed-but-non-raising
# primary responses are tracked by aiotruenas the same way as pool/dataset/
# etc. Endpoints aiotruenas deliberately never reports here (disk-temp,
# interface-throughput, the systemstats netdata graphs, TrueNAS version/
# virtualization detection) stay available-by-design; see stale_endpoints's
# own docstring for the design rationale.
#
# Known accepted over-report for "dataset": TrueNASState.get_pool() also
# flags "dataset" stale on a malformed 'pool.query' response, even in a poll
# where get_dataset()'s own 'pool.dataset.query' call -- which this
# coordinator runs every cycle via asyncio.gather alongside get_pool -- just
# freshly republished it (see stale_endpoints's own "dataset" docstring
# section). A 'pool.query'-only outage therefore marks dataset entities
# unavailable too, even though their data is current; self-corrects as soon
# as 'pool.query' recovers. Left in rather than dropped because the
# alternative -- no tracking at all for a genuine 'pool.dataset.query'
# outage, which get_dataset() also never raises for -- is the more likely
# and more important failure to catch.
#
# Known accepted over-report for "ups": unlike every other name here,
# TrueNASState folds its own per-graph enrichment into "ups" too (see
# stale_endpoints's own "the one place the two layers meet" docstring
# section) -- a single UPS netdata graph (e.g. just "upscurrent") that keeps
# failing on every poll after once succeeding keeps "ups" in stale_endpoints
# indefinitely, marking every UPS entity unavailable even though the other
# graphs stay fresh (real-world precedent: issue #142). This is narrower
# than the "best-effort enrichment never counts" rule stated above for disk-
# temp/interface-throughput/systemstats graphs -- aiotruenas's own design
# deliberately does fold UPS graph staleness in, since (unlike those other
# three) a UPS's very presence is itself in question once one of its few
# graphs goes stale, not just one optional metric among many on an
# otherwise well-populated entity. Kept in rather than excluded because the
# alternative -- no stale-fetch tracking for UPS at all, since get_ups()
# never raises -- was one of the two failure modes (job-raises,
# domain-swallows) this feature exists to close in the first place.
_STALE_ENDPOINT_DATA_PATHS: frozenset[str] = frozenset(
    {
        "pool",
        "dataset",
        "directoryservices",
        "alerts",
        "smb",
        "ups",
        "scrub",
        "service",
        "vm",
    }
)


class _PushSourceState:
    """Per-source push-subscription bookkeeping (sub_id + consumer + breaker).

    One instance per pushed ``coordinator.ds`` source (alerts, service, ...),
    used by the generic ``_ensure_push_subscription``/``_stop_push_subscription``
    helpers below so each new source only wires a handful of lines instead of
    duplicating the full subscribe/consume/breaker lifecycle.
    """

    def __init__(self) -> None:
        self.sub_id: str | None = None
        self.event: str | None = None
        self.consumer: SubscriptionPushConsumer | None = None
        self.breaker = SubscriptionCircuitBreaker()
        self.refresh_lock = asyncio.Lock()


# ---------------------------
#   TrueNASControllerData
# ---------------------------
class TrueNASCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """TrueNASCoordinator Class."""

    # Set once the watchdog options were checked for their types.
    _watchdog_options_checked = False

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry):
        """Initialize TrueNASCoordinator."""
        self.hass = hass
        self.config_entry: ConfigEntry = config_entry

        poll = int(config_entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL))
        super().__init__(
            self.hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=poll),
        )

        self.name = config_entry.data[CONF_NAME]
        self.host = config_entry.data[CONF_HOST]
        # Computed once: a config-entry rename goes through a full entry
        # reload (new coordinator instance), so this never goes stale.
        self._device_slug = slugify(self.name)
        # Set by entity.register_system_device() in async_setup_entry, after the
        # first refresh and before platforms create entities.
        self.system_device_id: str | None = None

        self.ds: dict[str, dict[str, Any]] = {
            "interface": {},
            "disk": {},
            "pool": {},
            "dataset": {},
            "system_info": {},
            "service": {},
            "vm": {},
            "container": {},
            "directoryservices": {},
            "cloudsync": {},
            "replication": {},
            "rsynctask": {},
            "snapshottask": {},
            "scrub": {},
            "app": {},
            "app_stats": {},
            "cronjob": {},
            "ups": {},
            "smb": {},
            "alerts": {
                "count": 0,
                "messages": [],
                "uuids": [],
                "levels": [],
                "highest_level": None,
                "emergency": 0,
                "alert": 0,
                "critical": 0,
                "error": 0,
                "warning": 0,
                "notice": 0,
                "info": 0,
                "unknown": 0,
                "disk_issues": False,
            },
        }

        try:
            self.api = TrueNASAPI(
                config_entry.data[CONF_HOST],
                config_entry.data[CONF_API_KEY],
                config_entry.data[CONF_VERIFY_SSL],
                username=config_entry.data.get(CONF_USERNAME),
            )
        except ValueError:
            # aiotruenas validates the host and rejects strings an older release
            # accepted (e.g. "user@nas", a space). Without this, a stored host
            # like that ends setup in an unexplained "unexpected error" instead
            # of a message that says what to fix. The message leaves the host
            # out on purpose: sanitize_host keeps URL userinfo ("user:key@"),
            # which must not reach the UI or the log. The ValueError is not
            # chained either (``from None``): Home Assistant logs the setup
            # traceback including the cause, and the library's wording is not
            # ours to rely on to keep the host out of it.
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="invalid_host"
            ) from None
        # Normalized TrueNAS domain state (aiotruenas.domain.state.TrueNASState),
        # incrementally taking over the parse_api(...) normalization this
        # coordinator used to do inline -- see MIGRATION_PLAN.md in the
        # aiotruenas repo. Endpoints not yet migrated still compute their own
        # self.ds[...] entries directly below.
        self.state = TrueNASState(self.api.client)
        # Typed reader for system info and netdata stats (aiotruenas
        # TrueNASSystem); its snapshots make up system_data, and
        # get_systeminfo also writes the device-info fields onto ds.
        self.system = TrueNASSystem(self.api.client)
        # Last valid system.info snapshot, needed by get_system_stats() for
        # the memory percentage and to skip cputemp on a VM.
        self._system_info: SystemInfo | None = None
        # Last valid interface.query and netdata snapshots; together with
        # _system_info they make up system_data.
        self._network_interfaces: Mapping[str, NetworkInterface] = {}
        self._system_stats: SystemStats | None = None
        # True while system.info keeps answering malformed: the previous
        # ds["system_info"] values are kept and its entities go unavailable
        # (see is_data_path_failing).
        self._system_info_stale = False
        # Same for interface.query and the ds["interface"] entries.
        self._interface_stale = False

        self.datasets_hass_device_id = None
        self.last_updatecheck_update = datetime(1970, 1, 1, tzinfo=UTC)
        # Throttle for the opt-in app-upgrade snapshot clean-up, and whether its
        # last listing failed (so that is warned about once, not every retry).
        self.last_snapshot_cleanup = datetime(1970, 1, 1, tzinfo=UTC)
        self._snapshot_cleanup_failing = False
        # Snapshots whose deletion failed during the current hourly backlog
        # streak; skipped until the next full run so they cannot block it.
        self._snapshot_delete_failed: set[str] = set()
        # The clean-up runs beside the poll, one run at a time; stopped on unload.
        self._snapshot_cleanup_task: asyncio.Task[bool] | None = None
        self._snapshot_cleanup_stopped = False

        # (major, minor) TrueNAS version from system.info; None while unknown
        # (never parsed successfully). See _parse_version/_version_at_least.
        self._version: tuple[int, int] | None = None
        # Whether the current unparseable-version streak was already warned
        # about, so a persistently malformed string logs once, not every poll.
        self._version_parse_warned: bool = False

        # Common names that have ever been shared by more than one certificate
        # in a poll -- see ``_assign_certificate_identities`` for why this
        # must persist across polls instead of being recomputed each time.
        self._poisoned_certificate_commons: set[str] = set()

        # Netdata graph names already warned about as stale (deduped so a
        # persistently-failing graph doesn't re-log every 60s poll) -- see
        # get_systemstats()/_log_systemstats_staleness().
        self._systemstats_stale_graphs_logged: frozenset[str] = frozenset()

        # Job names (see _run_job) currently failing, deduped so a
        # persistently-failing job (e.g. an endpoint unsupported on the
        # user's TrueNAS version) logs one ERROR traceback instead of one
        # every 60s poll -- see issue #134.
        self._job_failing: set[str] = set()

        # Subset of _job_failing whose latest failure was a permission error
        # (EACCES), so callers can report a lost role instead of a generic
        # failure -- see _run_job and the system.info hostname check.
        self._job_permission_denied: set[str] = set()

        # The ERR_* code of the last failed _async_ensure_connected attempt,
        # deduped so a persistently unreachable host (e.g. deliberately
        # powered off via truenas_ce.system_shutdown) logs one ERROR instead
        # of one every 60s poll -- see issue #145. Seeded from hass.data
        # instead of always None: a failed first refresh raises
        # ConfigEntryNotReady, which makes Home Assistant retry setup with a
        # brand-new TrueNASCoordinator instance (see async_setup_entry) --
        # without this, the in-memory state can never survive that recreation
        # and every retry re-logs a fresh ERROR, forever, every ~10 min (the
        # setup-retry backoff cap). hass.data persists across that
        # recreation (only reset by an actual HA restart, where one fresh
        # ERROR is correct) -- see _set_connection_failing. Kept as the
        # error code rather than a bare bool so a cause change mid-outage
        # (e.g. connection_refused turning into certificate_verify_failed)
        # can still be re-logged once at ERROR instead of staying pinned to
        # whichever code was first seen -- see _async_ensure_connected.
        self._connection_failing_error: str | None = _seed_connection_failing(
            hass, config_entry
        )
        # Derived from the error above rather than a second seeded field: a
        # persisted failure always carries the ERR_* code that caused it (see
        # _set_connection_failing), so "was failing" and "has a remembered
        # error" are the same fact. Kept as its own bool anyway (rather than
        # spelling `is not None` at each call site) since it reads like the
        # dedup flag it conceptually is.
        self._connection_failing: bool = self._connection_failing_error is not None
        # Human-readable cause of the current _connection_failing episode,
        # surfaced once in the recovery INFO line and then cleared; see
        # _note_connection_recovered. Populated either directly (see below)
        # or via a consumed _expected_disconnect_reason.
        self._connection_failing_reason: str | None = None
        # Set by note_expected_disconnect() ahead of a self-triggered
        # shutdown/reboot so the *first* reconnect failure that follows is
        # deduped to DEBUG like a repeat, instead of ERROR like a genuine
        # first-time one -- see issue #145's follow-up report. Deliberately
        # NOT folded into _connection_failing immediately: TrueNAS keeps the
        # websocket alive for a few seconds to tens of seconds after the
        # shutdown/reboot RPC returns while it exports pools/stops services,
        # so a poll landing in that window would see api.connected() still
        # True and _note_connection_recovered() would misreport a "recovery"
        # from a failure that never happened -- clearing this flag right
        # when the *real* disconnect follows and defeating the dedup. Instead
        # this is only consumed (see _consume_expected_disconnect_reason)
        # once a reconnect is actually attempted and found necessary, and
        # expires after _EXPECTED_DISCONNECT_GRACE so a shutdown/reboot that
        # never actually happened (e.g. cancelled on the TrueNAS side) does
        # not mislabel an unrelated, much later failure as expected.
        self._expected_disconnect_reason: str | None = None
        self._expected_disconnect_deadline: datetime | None = None

        # Set while the last login left the API key's owner unknown; see
        # _store_learned_username.
        self._username_unknown = False
        # With self.host, what a login's result belongs to; see
        # _login_is_outdated.
        self._api_key = config_entry.data[CONF_API_KEY]
        # Reconfigure may have saved a username while the reloaded entry cannot
        # connect, so withdrawing the notice must not wait for a login.
        if config_entry.data.get(CONF_USERNAME):
            ir.async_delete_issue(
                hass, DOMAIN, username_issue_id(config_entry.entry_id)
            )

        # Orphaned recorder statistic_ids (no live entity) detected each poll.
        self.orphaned_statistics: list[str] = []
        # Whether the old "truenas" integration's files are installed; None
        # until first checked (see _async_update_legacy_entry_issue).
        self._legacy_code_installed: bool | None = None

        self._app_stats_event_name: str | None = None
        self._app_stats_sub_id: str | None = None
        # Root cause of the most recent failed _subscribe_to_app_stats
        # attempt, surfaced via get_app_stats()'s UpdateFailed (see there).
        self._app_stats_subscribe_error: BaseException | str | None = None

        self._alerts_sub_id: str | None = None
        self._alerts_push_consumer: SubscriptionPushConsumer | None = None
        self._alerts_breaker = SubscriptionCircuitBreaker()

        self._service_push = _PushSourceState()
        self._pool_push = _PushSourceState()
        # Serializes the scrub buttons' check-then-act (#204), see
        # TrueNASPoolScrubButton.async_press.
        self.scrub_lock = asyncio.Lock()
        self._cloudsync_push = _PushSourceState()
        self._replication_push = _PushSourceState()
        self._rsync_push = _PushSourceState()
        self._vm_push = _PushSourceState()
        self._container_push = _PushSourceState()
        self._app_push = _PushSourceState()
        # App id -> states shown for this integration's running jobs, newest last.
        self._app_transitions: dict[str, list[str]] = {}
        # Running app upgrade jobs are looked up once after setup, so an
        # upgrade that outlived an HA restart or entry reload is tracked again.
        self._app_upgrade_jobs_adopted = False
        # Decisions of the app watchdog, and the apps held while a restart is pending.
        self.app_watchdog = AppWatchdog()
        self._app_restart_holds: dict[str, int] = {}
        # Repairs whose push did not get through yet; pushed again on the next poll.
        # token -> (attempts so far, targets that still failed; None = all targets)
        self._pending_watchdog_pushes: dict[str, tuple[int, frozenset[str] | None]] = {}
        # Auto starts wait a while after Home Assistant starts, not after a reload.
        self._watchdog_started = (
            time.monotonic() if not hass.is_running else -float("inf")
        )
        # Set when this poll read the apps; the watchdog judges nothing from older data.
        self._app_fresh = False

    # ---------------------------
    #   connected
    # ---------------------------
    def connected(self) -> bool:
        """Return connected state."""
        return self.api.connected()

    # ---------------------------
    #   _is_group_monitored
    # ---------------------------
    def _is_group_monitored(self, group: str) -> bool:
        """Return True when the given sensor group is enabled in options."""
        config_entry = getattr(self, "config_entry", None)
        if config_entry is None:
            return True
        monitored = getattr(config_entry, "options", {}).get(
            CONF_MONITORED_GROUPS, DEFAULT_MONITORED_GROUPS
        )
        return group in monitored

    # ---------------------------
    #   set_optimistic_running
    # ---------------------------
    def set_optimistic_running(self, data_path: str, object_id: Any) -> None:
        """Optimistically mark a task's state as RUNNING for instant UI feedback.

        Run actions/buttons often complete a task faster than the poll interval,
        so the transient RUNNING state is gone before the next poll samples it and
        the sensor stays on its previous value with no sign the trigger worked.
        Setting RUNNING in-memory and notifying listeners gives that feedback; the
        next regular poll re-syncs the state to whatever TrueNAS reports.

        ``object_id`` is looked up as a str: callers (button/sensor ``start()``
        methods) pass the object's raw ``id`` field, which for migrated
        endpoints (e.g. rsynctask, replication, snapshottask, scrub) is still
        int-typed at the API level, while ``self.ds`` is str-keyed end to end
        (see ``_as_str_keyed``) -- the original ``object_id`` is left
        untouched for the middleware call in ``async_run_task``.
        """
        group = self.ds.get(data_path)
        uid = str(object_id)
        if isinstance(group, dict) and isinstance(group.get(uid), dict):
            group[uid]["state"] = "RUNNING"
            self.async_update_listeners()
        else:
            _LOGGER.debug(
                "set_optimistic_running: no '%s' object with id %r to mark RUNNING",
                data_path,
                object_id,
            )

    # ---------------------------
    #   async_run_task
    # ---------------------------
    async def async_run_task(self, method: str, object_id: Any, data_path: str) -> None:
        """Trigger a task's run method, then optimistically mark it RUNNING.

        Shared by the run buttons (button.py) and the *_run sensor actions
        (sensor.py) so the trigger + optimistic-state logic lives in one place.

        Raises:
            HomeAssistantError: if the middleware call itself failed. ``query()``
                swallows connection/middleware errors and returns None instead of
                raising, recording the failure in ``api.error`` -- checking that
                (rather than the return value, which is legitimately None on
                success for many of these fire-and-forget methods) is what
                distinguishes a real failure from a normal null response.
        """
        await self.api.query(method, [object_id])
        if self.api.error:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="run_task_failed",
                translation_placeholders={
                    "host": self.host,
                    "error": str(self.api.error),
                },
            )
        self.set_optimistic_running(data_path, object_id)

    # ---------------------------
    #   _store_learned_username
    # ---------------------------
    def _store_learned_username(self) -> None:
        """Save the API key's owner in the entry once a login has learned it.

        An entry set up before the username existed logs in without one;
        aiotruenas then asks TrueNAS who owns the key. Keeping the answer lets
        the next start log in with ``auth.login_ex``, which TrueNAS keeps,
        instead of ``auth.login_with_api_key``, which it is removing. No reload
        follows: the entry has no update listener for data changes.

        A login that learns nothing raises a Repairs issue, withdrawn by the
        next one that has a username, whether looked up or entered by the user.
        """
        if self._login_is_outdated():
            _LOGGER.debug("Ignoring a login for a removed or changed config entry")
            return
        issue_id = username_issue_id(self.config_entry.entry_id)
        if not self.config_entry.data.get(CONF_USERNAME):
            username = self.api.username
            if not username:
                _LOGGER.warning(
                    "TrueNAS %s: could not look up the user that owns the API key, "
                    "so the login still uses a method TrueNAS is removing; enter "
                    "the username under Reconfigure (the lookup is also retried "
                    "after the next reconnect)",
                    self.host,
                )
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_USERNAME_UNKNOWN,
                    translation_placeholders={"host": self.host},
                    **self._issue_entry_kwargs(),
                )
                self._username_unknown = True
                return
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_USERNAME: username},
            )
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self._username_unknown = False

    def _login_is_outdated(self) -> bool:
        """Whether the entry is gone or now holds another host or API key.

        Neither cancels a requested refresh, so its login may finish afterwards,
        and what it learned then says nothing about the entry any more.
        """
        if not self.hass.config_entries.async_get_entry(self.config_entry.entry_id):
            return True
        data = self.config_entry.data
        current = (data.get(CONF_HOST), data.get(CONF_API_KEY))
        return current != (self.host, self._api_key)

    def _pick_up_learned_username(self) -> None:
        """Store an owner learned by a login the coordinator did not see.

        api.query() reconnects on its own, so a login that learned the owner may
        never have passed _store_learned_username. Storing it needs no
        connection: the one that learned it may be gone again.
        """
        if self._username_unknown and self.api.username:
            self._store_learned_username()

    def _issue_entry_kwargs(self) -> dict[str, Any]:
        """Tie a Repairs issue to this entry where Home Assistant supports it."""
        if _ISSUE_SUPPORTS_CONFIG_ENTRY_ID:
            return {"config_entry_id": self.config_entry.entry_id}
        return {}

    # ---------------------------
    #   _async_ensure_connected
    # ---------------------------
    async def _async_ensure_connected(self) -> None:
        """Connect if needed, raising the appropriate coordinator error on failure.

        For the common case where ``api.connect()`` returns False (e.g.
        TrueNAS unreachable), deduped like ``_run_job``/``self._job_failing``:
        a persistently unreachable host (e.g. deliberately powered off via
        ``truenas_ce.system_shutdown``, see #145) logs one ERROR instead of
        one every 60s poll, plus an INFO line once the connection recovers.
        If the ERR_* code changes while still failing (e.g. the host comes
        back only far enough to fail TLS instead of refusing the connection
        outright), one fresh ERROR is logged for that change too, instead of
        silently staying pinned to whichever code was first seen -- see
        _connection_failing_error. ``quiet`` is threaded into ``api.connect()``
        on repeat (or expected,
        see ``note_expected_disconnect``) failures so its own ERROR-level
        traceback is deduped too, not just the shorter follow-up line below.
        An unexpected exception from ``api.connect()`` itself (rather than a
        normal False return) bypasses this dedup and relies on the
        DataUpdateCoordinator's own success/failure-transition logging
        instead -- that path is rare enough not to warrant its own
        bookkeeping here.
        """
        self._pick_up_learned_username()

        if self.api.connected():
            self._note_connection_recovered()
            return

        expected_reason = self._consume_expected_disconnect_reason()
        quiet = self._connection_failing or expected_reason is not None

        try:
            connected = await self.api.connect(quiet=quiet)
        except Exception as e:
            raise UpdateFailed(f"Error connecting to TrueNAS: {e}") from e

        if connected:
            if expected_reason is not None and not self._connection_failing:
                # The reconnect succeeded on this very first attempt after the
                # disconnect was observed, so _connection_failing was never
                # set True for this episode and _note_connection_recovered
                # below would otherwise stay silent -- discarding the reason
                # note_expected_disconnect recorded. Guarded on
                # not self._connection_failing so an already-ongoing,
                # unrelated outage (that happened to have a reason armed on
                # top of it) still reports through the existing
                # _connection_failing_reason path instead of double-logging.
                _LOGGER.info(
                    "TrueNAS connection recovered (following requested %s)",
                    expected_reason,
                )
            self._note_connection_recovered()
            self._store_learned_username()
            return

        if self.api.error == ERR_INVALID_KEY:
            raise ConfigEntryAuthFailed("TrueNAS rejected the API key or the username")
        if self._connection_failing:
            if self.api.error != self._connection_failing_error:
                # The persisted marker survives coordinator recreation (see
                # _set_connection_failing), so without this, a failure whose
                # cause changes mid-outage (e.g. connection_refused turning
                # into certificate_verify_failed) would stay silently pinned
                # to DEBUG at the *first* error code for the rest of the
                # outage instead of surfacing the new one.
                _LOGGER.error(
                    "TrueNAS connection failure changed (error code: %s -> %s)",
                    self._connection_failing_error,
                    self.api.error,
                )
                self._set_connection_failing(True, self.api.error)
            else:
                _LOGGER.debug(
                    "TrueNAS connection still failing (error code: %s)",
                    self.api.error,
                )
        elif expected_reason is not None:
            _LOGGER.debug(
                "TrueNAS connection failed following requested %s (error code: %s)",
                expected_reason,
                self.api.error,
            )
            self._set_connection_failing(True, self.api.error)
            self._connection_failing_reason = expected_reason
        else:
            _LOGGER.error("TrueNAS connection failed (error code: %s)", self.api.error)
            self._set_connection_failing(True, self.api.error)
        raise UpdateFailed(f"Error connecting to TrueNAS: {self.api.error}")

    def _set_connection_failing(self, value: bool, error: str | None = None) -> None:
        """Set _connection_failing/_connection_failing_error and mirror into hass.data.

        The mirror is what lets the dedup -- and the last known ERR_* code,
        see _connection_failing_error -- survive a TrueNASCoordinator
        recreated by a Home Assistant setup retry -- see _connection_failing
        and async_setup_entry. Keyed by config_entry.entry_id so multiple
        TrueNAS instances don't share dedup state, and validated against a
        fingerprint of the current host/API key (see _connection_fingerprint)
        so a later reconfigure to a different target can't be misread as
        still-failing. Cleared entirely on recovery rather than left as a
        stale entry, keeping hass.data free of long-lived clutter for
        entries that never fail again. ``error`` is required whenever
        ``value`` is True -- see the call sites in _async_ensure_connected.
        """
        self._connection_failing = value
        self._connection_failing_error = error if value else None
        by_entry = self.hass.data.setdefault(DOMAIN, {}).setdefault(
            _DATA_CONNECTION_FAILING, {}
        )
        if value:
            by_entry[self.config_entry.entry_id] = (
                _connection_fingerprint(self.config_entry),
                error,
            )
        else:
            by_entry.pop(self.config_entry.entry_id, None)

    def _consume_expected_disconnect_reason(self) -> str | None:
        """Return and clear a still-valid pending expected-disconnect reason.

        Called exactly once per reconnect attempt in _async_ensure_connected,
        right before that attempt runs -- never while ``api.connected()`` is
        still True, so a shutdown/reboot RPC that hasn't actually dropped the
        websocket yet leaves the pending reason untouched for a later poll
        to consume instead of misfiring _note_connection_recovered(). See
        _expected_disconnect_reason for why this is a separate, expiring
        piece of state rather than folded directly into _connection_failing.
        """
        reason = self._expected_disconnect_reason
        deadline = self._expected_disconnect_deadline
        if reason is not None and (deadline is None or dt_util.utcnow() >= deadline):
            reason = None
        self._expected_disconnect_reason = None
        self._expected_disconnect_deadline = None
        return reason

    def _note_connection_recovered(self) -> None:
        """Log recovery once and clear the dedup flag; see _async_ensure_connected."""
        if self._connection_failing:
            if self._connection_failing_reason:
                _LOGGER.info(
                    "TrueNAS connection recovered (following requested %s)",
                    self._connection_failing_reason,
                )
            else:
                _LOGGER.info("TrueNAS connection recovered")
            self._set_connection_failing(False)
            self._connection_failing_reason = None

    def note_expected_disconnect(self, reason: str) -> None:
        """Arm the connection-failure dedup ahead of a self-triggered disconnect.

        Call right after a successful system.shutdown/system.reboot RPC (never
        before -- if the RPC itself failed, the resulting disconnect, if any,
        is not expected and should log normally). The websocket typically
        stays up for a few seconds to tens of seconds after the RPC returns
        while TrueNAS exports pools/stops services, so this does NOT set
        _connection_failing directly (see _expected_disconnect_reason for why
        that would misfire _note_connection_recovered on a poll that still
        sees api.connected() == True); _async_ensure_connected consumes it
        once a reconnect is actually attempted, treating even that *first*
        failure as a dedup repeat (DEBUG, quiet api.connect()) instead of a
        first-time ERROR. ``reason`` is echoed once in the recovery INFO
        line. See issue #145.
        """
        self._expected_disconnect_reason = reason
        self._expected_disconnect_deadline = (
            dt_util.utcnow() + _EXPECTED_DISCONNECT_GRACE
        )

    # ---------------------------
    #   _run_job
    # ---------------------------
    async def _run_job(self, job: Callable[[], Awaitable[None]]) -> bool:
        """Run one coordinator job, isolating its failure from the rest of the poll.

        Per-endpoint jobs whose callers do not perform mandatory postconditions
        (and, since #134, the throttled update check) are routed through here so
        a single failing endpoint degrades to a stale/missing value instead of
        failing the whole coordinator refresh. ``get_systeminfo`` is a
        deliberate fail-fast exception because its hostname is required by the
        caller. Logs a full ERROR traceback only the first time a given job starts
        failing (deduped via ``self._job_failing``) and an INFO line once it
        recovers, rather than a traceback on every 60s poll for a
        persistently-failing job -- mirrors ``_log_systemstats_staleness``.
        A permission error (``TrueNASCallError`` with errname ``EACCES``) is
        a configuration issue instead: it logs one WARNING without a
        traceback -- also when an already-failing job's cause turns into
        EACCES -- and is tracked in ``self._job_permission_denied``.
        Returns True if the job completed without raising, False otherwise,
        so callers with their own success-gated bookkeeping (e.g. the
        update-check throttle) can tell the two apart.
        """
        name = getattr(job, "__name__", str(job))
        try:
            await job()
        except Exception as err:
            permission_denied = (
                isinstance(err, TrueNASCallError) and err.errname == "EACCES"
            )
            if permission_denied and name not in self._job_permission_denied:
                # A missing TrueNAS privilege is a configuration issue, not an
                # integration bug: say so plainly instead of a traceback --
                # also when the job was already failing for another reason.
                _LOGGER.warning(
                    "TrueNAS job %s failed: the API key's user lacks the TrueNAS"
                    " privilege for this call (%s). Check that user's roles in"
                    " TrueNAS",
                    name,
                    scrub_exception(err),
                )
                self._job_failing.add(name)
            elif name in self._job_failing:
                _LOGGER.debug(
                    "TrueNAS job %s still failing: %s", name, scrub_exception(err)
                )
            else:
                _LOGGER.exception(
                    "Error running TrueNAS job %s: %s", name, scrub_exception(err)
                )
                self._job_failing.add(name)
            if permission_denied:
                self._job_permission_denied.add(name)
            else:
                self._job_permission_denied.discard(name)
            return False
        else:
            if name in self._job_failing:
                _LOGGER.info("TrueNAS job %s recovered", name)
                self._job_failing.discard(name)
            self._job_permission_denied.discard(name)
            return True

    @property
    def system_data(self) -> TrueNASData:
        """Typed system snapshot the system sensors' ``value_fn`` read."""
        return TrueNASData(
            self._system_info, self._network_interfaces, self._system_stats
        )

    # ---------------------------
    #   is_data_path_failing
    # ---------------------------
    def is_data_path_failing(self, data_path: str) -> bool:
        """Return True if any job owning this ds key is currently failing.

        Also true when aiotruenas itself reports the ds key as stale (see
        _STALE_ENDPOINT_DATA_PATHS/TrueNASState.stale_endpoints) -- the
        job-level check alone (``self._job_failing``, populated by
        ``_run_job``) can't see a domain method that swallows a failed/
        malformed primary RPC result and returns the previous snapshot
        instead of raising -- or, for ``system_info``/``interface``, while
        get_systeminfo()/get_interface() keep the previous values over a
        malformed ``system.info``/``interface.query`` response. Used by
        TrueNASEntity.available (entity.py) to mark entities unavailable once
        their backing data has gone stale, not merely once it has gone empty.
        """
        if data_path == "system_info" and self._system_info_stale:
            return True
        if data_path == "interface" and self._interface_stale:
            return True
        if (
            data_path in _STALE_ENDPOINT_DATA_PATHS
            and data_path in self.state.stale_endpoints
        ):
            return True
        return any(
            job_name in self._job_failing
            for job_name, data_paths in _JOB_DATA_PATHS.items()
            if data_path in data_paths
        )

    # ---------------------------
    #   _async_update_data
    # ---------------------------
    async def _async_update_data(self) -> dict[str, Any]:
        """Update TrueNAS data."""
        self._app_fresh = False

        # First, so a failing check or poll below cannot leave a duplicate issue.
        self._sync_statistics_issue_before_poll()

        # Home Assistant-side only, so run before anything that needs the NAS:
        # offer to remove a legacy entry whose integration files are gone, then
        # withdraw a lingering rollback issue once the old integration is gone.
        # (The rollback issue is only ever raised on demand by the button.)
        await self._async_update_legacy_entry_issue()
        self._clear_stale_migration_rollback_issue()

        await self._async_ensure_connected()

        jobs = [
            self.get_systemstats,
            self.get_service,
            self.get_disk,
            self.get_dataset,
            self.get_vm,
            self.get_container,
            self.get_directoryservices,
            self.get_cloudsync,
            self.get_replication,
            self.get_rsync,
            self.get_snapshottask,
            self.get_scrub,
            self.get_app,
            self.get_cronjob,
            self.get_alerts,
            self.get_certificates,
            self.get_arc,
            self.get_smb,
            self.get_ups,
        ]

        if self.api.connected():
            # get_systemstats needs the system.info snapshot (memory
            # percentage, cputemp skipped on a VM) and a populated
            # ds["interface"] (it keeps throughput only for those interfaces),
            # so both are fetched before the concurrent jobs -- otherwise the
            # first cycle would have no RX/TX readings until the next poll.
            await self._run_job(self.get_systeminfo)

            # A middleware error leaves ds["system_info"] at its empty initial
            # value (query() returns None on failure without dropping the
            # socket). register_system_device() indexes "hostname" out of it
            # right after the first refresh, so failing fast here -- instead of
            # returning ds with that key missing -- is what turns this into a
            # retried setup instead of a crash. Checking mere key-presence is
            # not enough: get_systeminfo() stores a missing or blank hostname
            # as the "unknown" sentinel. Rejecting any falsy/non-str value as
            # well keeps the check independent of that mapping. Accepted
            # residual risk: a host actually named "unknown" would collide
            # with the sentinel and fail every poll -- judged not worth a
            # second-field check for a name TrueNAS itself never assigns by
            # default.
            hostname = self.ds["system_info"].get("hostname", "unknown")
            if not isinstance(hostname, str) or not hostname or hostname == "unknown":
                if "get_systeminfo" in self._job_permission_denied:
                    raise UpdateFailed(_SYSTEM_INFO_PERMISSION_DENIED)
                raise UpdateFailed(
                    "Essential system information (hostname) was missing, empty,"
                    " or invalid in the response from TrueNAS"
                )

            await self._run_job(self.get_interface)

            await asyncio.gather(*(self._run_job(job) for job in jobs))

            # get_pool computes pool + dataset capacity internally via
            # TrueNASState now, so it no longer depends on get_dataset()
            # having already run; kept after gather() anyway to avoid
            # reordering the job list for this migration step.
            if self.api.connected():
                await self._run_job(self.get_pool)

            # get_app_stats only subscribes to app.stats once ds["app"] is
            # populated, so it must run after get_app(). Inside the gather it
            # saw an empty ds["app"] on the first refresh and skipped the
            # subscription, leaving the app network sensors unavailable for
            # an extra poll interval after every restart.
            await self._run_job(self.get_app_stats)

        now = datetime.now(UTC).replace(microsecond=0)
        delta = now - self.last_updatecheck_update
        if self.api.connected() and delta.total_seconds() > 60 * 60 * 12:
            # Routed through _run_job (like every other job above) so a
            # failure here -- e.g. a middleware hiccup on "update.status" --
            # only skips this poll's update check instead of failing the
            # entire coordinator refresh and taking every entity
            # unavailable with it (#134). The throttle is only advanced on
            # success: advancing it unconditionally would let a single
            # transient failure silently suppress update checks for a full
            # 12h instead of retrying on the next poll.
            if await self._run_job(self.get_updatecheck):
                self.last_updatecheck_update = now

        if not self.api.connected():
            raise UpdateFailed("TrueNAS disconnected")

        await self._async_run_app_watchdog()

        # Before the statistics check: an error there must not starve the clean-up.
        self._start_snapshot_cleanup()

        # Re-check orphaned recorder statistics each poll so the diagnostic
        # button and Repairs issue track the current state automatically.
        await self.async_detect_orphaned_statistics()

        return self.ds

    # ---------------------------
    #   Orphaned statistics cleanup
    # ---------------------------
    def _statistics_issue_id(self) -> str:
        """Return the per-entry Repairs issue id for orphaned statistics."""
        return statistics_issue_id(self.config_entry.entry_id)

    async def async_detect_orphaned_statistics(self) -> None:
        """Find recorder statistic_ids of this config entry with no live entity.

        After an entity-id rename the recorder can leave the old long-term
        statistics behind when the target name already exists. We list the
        recorder-sourced statistics matching this entry's device-name slug and
        keep those whose entity is no longer in the registry. Scoping by this
        entry's own slug (not a fixed integration-wide one) matters on
        multi-entry installs: without it, every entry's coordinator would flag
        every other entry's orphans too, each raising its own duplicate
        Repairs issue for the same statistics (#61).

        Older leftovers are often *metadata-only* (their data points were purged
        long ago), which is why they can be reported here without being visible
        in Developer Tools → Statistics — see ``async_count_orphans_with_data``.
        """
        if "recorder" not in self.hass.config.components:
            return

        try:
            stat_ids = await get_instance(self.hass).async_add_executor_job(
                list_statistic_ids, self.hass
            )
        except Exception:  # noqa: BLE001 - never let detection break a poll
            _LOGGER.debug(
                "Could not list statistic ids for orphan detection", exc_info=True
            )
            return

        ent_reg = er.async_get(self.hass)
        previous = self.orphaned_statistics
        # Sorted once here so log output, the repair dialog and the change check
        # below all share one order: ``list_statistic_ids`` makes no ordering
        # promise, so an unsorted list could "change" without any orphan doing so.
        self.orphaned_statistics = sorted(
            meta["statistic_id"]
            for meta in stat_ids
            if isinstance(meta, dict)
            and meta.get("source") == "recorder"
            and isinstance(meta.get("statistic_id"), str)
            and _is_truenas_sensor_id(meta["statistic_id"], self._device_slug)
            and ent_reg.async_get(meta["statistic_id"]) is None
        )
        # Logged only on change: detection runs every poll, and the full id list
        # is what a user needs for a bug report before deleting anything.
        if self.orphaned_statistics != previous:
            _LOGGER.debug(
                "Orphaned TrueNAS statistics (%d): %s",
                len(self.orphaned_statistics),
                ", ".join(self.orphaned_statistics) or "none",
            )
        try:
            self._update_statistics_issue()
        except Exception:  # noqa: BLE001 - a Repairs side effect must not fail a poll
            _LOGGER.exception(
                "Could not update the statistics repair after the poll (entry %s)",
                self.config_entry.entry_id,
            )

    async def async_count_orphans_with_data(self) -> int:
        """Return how many orphaned statistics still hold recorded data points.

        Long-standing orphans are frequently metadata-only: the recorder purged
        their data points long ago and only the (invisible) metadata row keeps
        them listed, so they cannot be found in Developer Tools → Statistics.
        The Repairs dialog probes this on demand to word its explanation
        correctly — never per poll, since it queries the database.

        Falls back to "all of them" when the probe fails, which is the
        conservative assumption the dialog made unconditionally before.
        """
        if not self.orphaned_statistics:
            return 0
        if "recorder" not in self.hass.config.components:
            return len(self.orphaned_statistics)

        try:
            return await get_instance(self.hass).async_add_executor_job(
                _count_statistics_with_data, self.hass, list(self.orphaned_statistics)
            )
        except Exception:  # noqa: BLE001 - the dialog must open regardless
            _LOGGER.debug(
                "Could not probe orphaned statistics for data points", exc_info=True
            )
            return len(self.orphaned_statistics)

    def _sync_statistics_issue_before_poll(self) -> None:
        """Withdraw the issue while Spook is loaded, else restore it from known orphans.

        Runs before the poll, so the Repairs state does not depend on the poll
        succeeding. An empty orphan list (before the first detection) is left
        alone, so nothing flickers at startup. A failing Repairs call is logged and
        never fails the poll.
        """
        try:
            if SPOOK_DOMAIN in self.hass.config.components:
                self.withdraw_statistics_issue_if_spook()
            elif self.orphaned_statistics:
                self._update_statistics_issue()
        except Exception:  # noqa: BLE001 - a Repairs side effect must not fail a poll
            _LOGGER.exception(
                "Could not sync the statistics repair before the poll (entry %s)",
                self.config_entry.entry_id,
            )

    def withdraw_statistics_issue_if_spook(self) -> None:
        """Remove the Repairs issue while Spook is loaded (also used on unload)."""
        if SPOOK_DOMAIN in self.hass.config.components:
            ir.async_delete_issue(self.hass, DOMAIN, self._statistics_issue_id())

    def _update_statistics_issue(self) -> None:
        """Create or clear the Repairs issue based on the current orphan state.

        Stays silent while Spook is loaded: it raises the same repair, and two
        Repairs entries for one problem only confuse the user. The diagnostic
        button and the detection keep working either way.
        """
        ignored = self.config_entry.options.get(CONF_STATISTICS_CLEANUP_IGNORED, False)
        spook_loaded = SPOOK_DOMAIN in self.hass.config.components
        if spook_loaded and self.orphaned_statistics and not ignored:
            _LOGGER.debug(
                "Repairs issue for %d orphaned statistic(s) suppressed (spook loaded)",
                len(self.orphaned_statistics),
            )
        # A refresh requested before the entry was removed may finish afterwards
        # (nothing cancels it); it must not bring the issue back, see
        # async_remove_entry.
        entry_removed = (
            self.hass.config_entries.async_get_entry(self.config_entry.entry_id) is None
        )
        if (
            self.orphaned_statistics
            and not ignored
            and not spook_loaded
            and not entry_removed
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._statistics_issue_id(),
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_STATISTICS_ORPHANED,
                translation_placeholders={"count": str(len(self.orphaned_statistics))},
                **self._issue_entry_kwargs(),
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, self._statistics_issue_id())

    # ---------------------------
    #   Community-Edition migration rollback
    # ---------------------------
    def _migration_rollback_issue_id(self) -> str:
        """Return the per-entry Repairs issue id for the migration rollback."""
        return migration_rollback_issue_id(self.config_entry.entry_id)

    def rollback_possible(self) -> bool:
        """Whether a rollback to the disabled legacy entry is still possible.

        Needs the legacy entry *and* the old integration's files: uninstalling it
        only in HACS keeps the entry, but a rollback would then re-enable an entry
        that can never load (#201). Until the first poll has checked the files
        this falls back to the entry check; the rollback itself re-checks them.
        """
        if DOMAIN == LEGACY_DOMAIN or self._legacy_code_installed is False:
            return False
        return self._legacy_entry() is not None

    def _legacy_entry(self) -> ConfigEntry | None:
        """Return the disabled legacy entry recorded by the migration, if any."""
        if legacy_id := self.config_entry.data.get(MIGRATION_LEGACY_ENTRY_ID):
            return self.hass.config_entries.async_get_entry(legacy_id)
        return None

    def _legacy_entry_issue_id(self) -> str:
        """Return the per-entry Repairs issue id for an orphaned legacy entry."""
        return f"{ISSUE_LEGACY_ENTRY_ORPHANED}_{self.config_entry.entry_id}"

    async def _async_update_legacy_entry_issue(self) -> None:
        """Offer to remove the legacy entry once its integration files are gone.

        Re-checks the files each poll while they are installed, so an uninstall
        in HACS blocks the rollback within one poll. Once missing they stay
        missing: Home Assistant caches the custom-component list at startup, so
        re-adding the old integration takes a restart (and a new coordinator)
        to show up. The removal itself is offered only after that restart.
        """
        if DOMAIN == LEGACY_DOMAIN:
            return
        legacy_entry = self._legacy_entry()
        if legacy_entry is not None and self._legacy_code_installed is not False:
            self._legacy_code_installed = await async_legacy_code_installed(self.hass)
        if (
            legacy_entry is None
            or self._legacy_code_installed
            # Uninstalled since startup: removing the entry fails until a restart.
            or await async_legacy_integration_resolvable(self.hass)
        ):
            ir.async_delete_issue(self.hass, DOMAIN, self._legacy_entry_issue_id())
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._legacy_entry_issue_id(),
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_LEGACY_ENTRY_ORPHANED,
            translation_placeholders={"title": legacy_entry.title},
            # Kept on the issue so the repair still finds the legacy entry if
            # this TrueNAS CE entry is removed before the repair is submitted.
            data={MIGRATION_LEGACY_ENTRY_ID: legacy_entry.entry_id},
        )

    def raise_migration_rollback_issue(self) -> None:
        """Raise the rollback confirm issue on demand (from the diagnostic button).

        The issue is never shown automatically; it is only opened when the user
        presses the rollback button. Creating it is idempotent (stable id), so
        re-pressing after a dismiss simply re-opens it. No-op while a rollback is
        not possible.
        """
        if not self.rollback_possible():
            return
        count = len(self.config_entry.data.get(MIGRATION_RECORDS, []))
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._migration_rollback_issue_id(),
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_MIGRATION_ROLLBACK,
            translation_placeholders={"count": str(count)},
        )

    def _clear_stale_migration_rollback_issue(self) -> None:
        """Withdraw a lingering rollback issue once a rollback is no longer possible.

        Runs each poll. It only ever *deletes* — the issue is raised solely by the
        diagnostic button — so a leftover dialog is cleared after the user removes
        the old "truenas" integration (the bridge is then permanently burned).
        """
        if DOMAIN == LEGACY_DOMAIN:
            return
        if not self.rollback_possible():
            ir.async_delete_issue(
                self.hass, DOMAIN, self._migration_rollback_issue_id()
            )

    async def async_clear_orphaned_statistics(self) -> None:
        """Delete the detected orphaned statistics and refresh entities/issue."""
        if not self.orphaned_statistics:
            return

        get_instance(self.hass).async_clear_statistics(list(self.orphaned_statistics))
        _LOGGER.info(
            "Cleared %d orphaned TrueNAS statistic(s)", len(self.orphaned_statistics)
        )
        self.orphaned_statistics = []
        ir.async_delete_issue(self.hass, DOMAIN, self._statistics_issue_id())
        # Push the empty state so the diagnostic button updates immediately.
        self.async_set_updated_data(self.ds)

    # ---------------------------
    #   get_systeminfo
    # ---------------------------
    _SYSTEM_INFO_CARRY_DEFAULTS: dict[str, Any] = {
        "update_available": False,
        "update_progress": 0,
        "update_jobid": 0,
        "update_state": _UNKNOWN,
        "update_version": _UNKNOWN,
    }

    async def get_systeminfo(self) -> None:
        """Get system info via aiotruenas ``TrueNASSystem``.

        Updates ``ds["system_info"]`` in place, so the update-job fields
        (owned by ``get_updatecheck``/``_handle_update_job``) keep their
        values between polls.
        A malformed ``system.info`` response keeps the previous values and
        marks ``system_info`` stale (see ``is_data_path_failing``), as the
        former ``TrueNASState`` endpoint did; any other error is raised.
        """
        info = self.ds["system_info"]
        try:
            system_info = await self.system.get_system_info()
        except TrueNASMalformedResponseError as err:
            if not self._system_info_stale:
                _LOGGER.warning(
                    "Malformed 'system.info' response: %s", scrub_exception(err)
                )
            self._system_info_stale = True
        else:
            if self._system_info_stale:
                _LOGGER.info("'system.info' response recovered")
            self._system_info_stale = False
            self._system_info = _retain_known_system_info(
                self._system_info, system_info
            )
            _apply_system_info(info, system_info)
        for field, default in self._SYSTEM_INFO_CARRY_DEFAULTS.items():
            info.setdefault(field, default)

        if not self.api.connected():
            return

        # Ensure update_version is not unknown if no update is available
        if not self.ds["system_info"].get("update_available"):
            self.ds["system_info"]["update_version"] = self.ds["system_info"].get(
                "version", "unknown"
            )

        await self._handle_update_job()
        if not self.api.connected():
            return

        self._parse_version()
        self._sync_state_version()

    def _sync_state_version(self) -> None:
        """Hand the parsed TrueNAS version to ``TrueNASState``.

        ``TrueNASState.get_container()`` picks the container API (26.0+ or
        legacy) by version, which it caches from its first ``system.info``
        call. Its own ``get_systeminfo()`` used to refresh that cache every
        poll; with system info now read through ``TrueNASSystem`` it is set
        here, so an upgrade to TrueNAS 26 while Home Assistant keeps running
        still switches to the new container API. aiotruenas has no public
        setter for it yet, hence the private attribute.
        """
        if self._version is not None:
            self.state._version = self._version

    # ---------------------------
    #   get_interface
    # ---------------------------
    async def get_interface(self) -> None:
        """Get network interfaces via aiotruenas ``TrueNASSystem``.

        A malformed ``interface.query`` response keeps the previous entries
        and marks ``interface`` stale (see ``is_data_path_failing``), as the
        former ``TrueNASState`` endpoint did; any other error is raised.
        """
        try:
            interfaces = await self.system.get_network_interfaces()
        except TrueNASMalformedResponseError as err:
            self._mark_interface_stale(_INTERFACE_QUERY_MALFORMED, scrub_exception(err))
            return
        if not interfaces and self.ds["interface"]:
            # TrueNAS is reached over one of its interfaces, so it always has
            # one: an empty result after earlier ones means its entries were
            # unusable (e.g. without an id, which aiotruenas warns about), and
            # TrueNASState treated a list without usable entries as malformed.
            self._mark_interface_stale(_INTERFACE_QUERY_NO_USABLE_ENTRY)
            return
        current = _apply_network_interfaces(self.ds["interface"], interfaces)
        if self._interface_stale:
            _LOGGER.info(_INTERFACE_QUERY_RECOVERED)
        self._interface_stale = False
        self.ds["interface"] = current
        self._network_interfaces = interfaces

    def _mark_interface_stale(self, message: str, *args: object) -> None:
        """Keep the previous ``ds["interface"]`` and mark it stale, warning once."""
        if not self._interface_stale:
            _LOGGER.warning(message, *args)
        self._interface_stale = True

    # ---------------------------
    #   _handle_update_job
    # ---------------------------
    async def _handle_update_job(self) -> None:
        """Refresh progress/state for a running update job, if any."""
        if not self.ds["system_info"].get("update_jobid"):
            return

        self.ds["system_info"] = parse_api(
            data=self.ds["system_info"],
            source=await self.api.query(
                _CORE_GET_JOBS,
                params=[[["id", "=", self.ds["system_info"].get("update_jobid")]]],
            ),
            vals=[
                {
                    "name": "update_progress",
                    "source": "progress/percent",
                    "default": 0,
                },
                {
                    "name": "update_state",
                    "source": "state",
                    "default": "unknown",
                },
            ],
        )
        if not self.api.connected():
            return

        if self.ds["system_info"].get("update_state") != "RUNNING" or not self.ds[
            "system_info"
        ].get("update_available"):
            self.ds["system_info"]["update_progress"] = 0
            self.ds["system_info"]["update_jobid"] = 0
            self.ds["system_info"]["update_state"] = "unknown"

    # ---------------------------
    #   _parse_version
    # ---------------------------
    def _parse_version(self) -> None:
        """Parse major/minor version numbers from the reported version string.

        On a missing, empty or unparseable string the last successfully parsed
        version is kept (it cannot change without a reboot, after which the
        next poll re-parses it) and a WARNING is logged once per failure
        streak. If no version was ever parsed it stays unknown (``None``) --
        never a fake ``(0, 0)`` that would silently select the legacy API.
        """
        version_str = str(self.ds["system_info"].get("version", "") or "")
        clean_version = version_str.replace("TrueNAS-", "").replace("SCALE-", "")

        # Bounded quantifiers ({1,9}) avoid unbounded backtracking (Sonar S5852);
        # version components never have that many digits.
        if match := re.search(r"(\d{1,9})\.(\d{1,9})", clean_version):
            self._version = (int(match[1]), int(match[2]))
            if self._version_parse_warned:
                self._version_parse_warned = False
                _LOGGER.info(
                    "TrueNAS version detection recovered: %s.%s", *self._version
                )
            return

        if not self._version_parse_warned:
            self._version_parse_warned = True
            _LOGGER.warning(
                "Could not determine the TrueNAS version from %r; %s",
                version_str,
                (
                    f"keeping the last known version {self._version[0]}."
                    f"{self._version[1]}"
                    if self._version is not None
                    else "assuming the newest API for update and service"
                    " control, legacy API for containers"
                ),
            )

    # ---------------------------
    #   _version_at_least
    # ---------------------------
    def _version_at_least(
        self, minimum: tuple[int, int], *, if_unknown: bool = True
    ) -> bool:
        """Return True if the TrueNAS version is at least ``minimum``.

        An unknown version returns ``if_unknown``. By default that fails
        forward to the newest API: TrueNAS 25.10/26 are the actively
        maintained releases, and _parse_version has already warned, so a
        wrong guess surfaces as a visible API error instead of silently
        picking methods TrueNAS 26 removed.
        """
        if self._version is None:
            return if_unknown
        return self._version >= minimum

    # ---------------------------
    #   supports_update_run
    # ---------------------------
    def supports_update_run(self) -> bool:
        """Return True if the "update.run" API method is available.

        TrueNAS 25.10 split the legacy "update.update" method: it now only
        writes update *settings*, while installing an update (with the
        optional reboot) moved to the new "update.run" method.
        """
        return self._version_at_least((25, 10))

    # ---------------------------
    #   supports_container_api
    # ---------------------------
    def supports_container_api(self) -> bool:
        """Return True if containers live under the ``container.*`` namespace.

        TrueNAS 26.0 dropped the Incus-based ``virt.*`` API; LXC containers
        are now managed through ``container.query`` / ``container.start`` /
        ``container.stop`` (libvirt), with a different entry shape.

        Unlike the other gates, an unknown version selects the legacy API:
        aiotruenas' ``TrueNASState.get_container()`` falls back to
        ``virt.instance.query`` in that case, and the push topic and the
        container actions must match the API the container data came from.
        """
        return self._version_at_least((26, 0), if_unknown=False)

    # ---------------------------
    #   supports_service_control
    # ---------------------------
    def supports_service_control(self) -> bool:
        """Return True if the "service.control" API method is available.

        TrueNAS 26.0 removed the legacy "service.start"/"service.stop"/
        "service.restart"/"service.reload" methods entirely, replacing them
        with a single "service.control"(VERB, service) method.
        """
        return self._version_at_least((26, 0))

    # ---------------------------
    #   supports_zpool_scrub
    # ---------------------------
    def supports_zpool_scrub(self) -> bool:
        """Return True if the "zpool.scrub.run" API method is available.

        TrueNAS 27.0 added "zpool.scrub.run" and deprecated "pool.scrub.scrub"
        (#268). An unknown version keeps the deprecated method, which still
        works on 27.0 and is the only one 25.x and 26.x have. Once TrueNAS
        announces the removal version of "pool.scrub.scrub", an unknown
        version must fall forward to "zpool.scrub.run" instead.
        """
        return self._version_at_least((27, 0), if_unknown=False)

    # ---------------------------
    #   cleanup_upgrade_snapshots
    # ---------------------------
    def _snapshot_retention_days(self) -> int:
        """Return the configured retention in days; 0 (off) when unset or invalid."""
        raw = self.config_entry.options.get(
            CONF_SNAPSHOT_RETENTION_DAYS, DEFAULT_SNAPSHOT_RETENTION_DAYS
        )
        if isinstance(raw, bool):  # int(True) would read as one day
            return DEFAULT_SNAPSHOT_RETENTION_DAYS
        # int() would truncate 1.5 to one day, i.e. delete earlier than configured.
        if isinstance(raw, float) and not raw.is_integer():
            return DEFAULT_SNAPSHOT_RETENTION_DAYS
        try:
            days = int(raw)
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_SNAPSHOT_RETENTION_DAYS
        return min(max(days, 0), MAX_SNAPSHOT_RETENTION_DAYS)

    def _defer_snapshot_cleanup(self, now: datetime) -> None:
        """Make the next clean-up attempt due after the short retry delay."""
        self.last_snapshot_cleanup = (
            now - _SNAPSHOT_CLEANUP_INTERVAL + _SNAPSHOT_CLEANUP_RETRY
        )

    def _snapshot_cleanup_due(self, days: int, now: datetime) -> bool:
        """Whether a clean-up run is due; with the option off, drop its run state."""
        if days <= 0:
            self._snapshot_cleanup_failing = False
            self._snapshot_delete_failed.clear()
            return False
        return now - self.last_snapshot_cleanup >= _SNAPSHOT_CLEANUP_INTERVAL

    def _start_snapshot_cleanup(self) -> None:
        """Run the clean-up as a background task, unless one is still running.

        Never awaited by the poll: a slow listing or deletion on TrueNAS must
        not delay the entities' refresh (or, at setup, the first one). No task
        is created while the option is off or the next run is not due yet.
        """
        task = self._snapshot_cleanup_task
        if self._snapshot_cleanup_stopped or (task is not None and not task.done()):
            return
        if not self._snapshot_cleanup_due(
            self._snapshot_retention_days(), datetime.now(UTC)
        ):
            return
        self._snapshot_cleanup_task = self.config_entry.async_create_background_task(
            self.hass,
            self._run_job(self.cleanup_upgrade_snapshots),
            f"{DOMAIN}_snapshot_cleanup_{self.config_entry.entry_id}",
        )

    async def stop_snapshot_cleanup(self) -> None:
        """Cancel a running clean-up and start no further one (unload)."""
        self._snapshot_cleanup_stopped = True
        task = self._snapshot_cleanup_task
        if task is None or task.done():
            return
        task.cancel()
        # wait() rather than await: the task's own cancellation is expected and
        # must not surface here, while a cancelled unload still does.
        _, pending = await asyncio.wait((task,), timeout=_SNAPSHOT_CLEANUP_STOP_TIMEOUT)
        if pending:
            _LOGGER.warning(
                "TrueNAS %s: the app upgrade snapshot clean-up did not stop in time",
                self.host,
            )

    async def cleanup_upgrade_snapshots(self) -> None:
        """Delete app-upgrade snapshots older than the configured retention.

        Opt-in (retention 0 = off). Only the ``ix-app-upgrade-*`` snapshots
        that TrueNAS creates for the update dialog's Backup switch are touched.
        A completed run is followed by the next one after 24 hours; the
        timestamp is kept in memory, so a restart or reload runs it again.
        When the snapshot list cannot be read, more than
        ``_SNAPSHOT_DELETE_LIMIT`` snapshots are due, or the run (listing and
        deletions) uses up ``_SNAPSHOT_DELETE_BUDGET`` seconds, loses the
        connection or sees the retention option change (no further delete is
        started then), the next attempt follows after an hour. A snapshot
        that cannot be deleted (missing role, a clone depends on it) is logged
        and skipped for the rest of that backlog, then retried with the next
        full run, 24 hours later.
        """
        days = self._snapshot_retention_days()
        now = datetime.now(UTC)
        if not self._snapshot_cleanup_due(days, now):
            return
        # Due again in an hour unless the run below completes: a failed
        # listing, a cancellation or an unexpected error then leaves the
        # clean-up due soon (not on every poll, not only in 24 h).
        self._defer_snapshot_cleanup(now)
        # The budget covers the listing too: a slow one leaves less time to delete.
        deadline = time.monotonic() + _SNAPSHOT_DELETE_BUDGET

        snapshots = await self.api.query(
            "pool.snapshot.query",
            [
                [["snapshot_name", "^", APP_UPGRADE_SNAPSHOT_PREFIX]],
                {"extra": {"properties": ["creation"], "holds": True}},
            ],
        )
        if not isinstance(snapshots, list):
            # query() logs some failures only at debug level (e.g. a key
            # without snapshot roles), so say so once per failing streak.
            if not self._snapshot_cleanup_failing:
                self._snapshot_cleanup_failing = True
                _LOGGER.warning(
                    "TrueNAS %s could not list app upgrade snapshots, retrying "
                    "hourly: %s",
                    self.host,
                    self.api.error or "unknown error",
                )
            return
        self._snapshot_cleanup_failing = False

        cutoff = (now - timedelta(days=days)).timestamp()
        pending = [
            name
            for name in _expired_upgrade_snapshots(snapshots, cutoff)
            if name not in self._snapshot_delete_failed
        ]
        capped = len(pending) > _SNAPSHOT_DELETE_LIMIT
        if capped:
            _LOGGER.debug(
                "TrueNAS %s: %d expired app upgrade snapshots, deleting %d now, "
                "the rest follows hourly",
                self.host,
                len(pending),
                _SNAPSHOT_DELETE_LIMIT,
            )
            pending = pending[:_SNAPSHOT_DELETE_LIMIT]
        failed, finished = await self._delete_upgrade_snapshots(pending, days, deadline)
        self._snapshot_delete_failed.update(failed)
        if capped or not finished:
            return  # a backlog is left: the hourly retry continues
        # Full run done: the next one retries every failed snapshot again.
        self._snapshot_delete_failed.clear()
        self.last_snapshot_cleanup = now

    def _snapshot_batch_stop_reason(
        self, days: int, deadline: float, *, first: bool
    ) -> str | None:
        """Return why no further snapshot may be deleted now, or None to go on.

        Checked before every deletion, because each one is irreversible and the
        world can change while the batch runs: the time budget (which started
        before the listing) may be used up, the user may have saved another
        retention (the run's cutoff is then out of date), or the connection may
        be gone (every further call would only try to reconnect). The first
        deletion of a run ignores the budget, so a slow listing cannot starve
        the clean-up into an hourly run that never deletes anything. A stop
        (unload) wins over everything: a call that swallowed the cancellation
        and returned must not let the run go on deleting.
        """
        if self._snapshot_cleanup_stopped:
            return "unloading"
        if not first and time.monotonic() >= deadline:
            return "time budget used up"
        if self._snapshot_retention_days() != days:
            return "retention option changed"
        if not self.api.connected():
            return "connection lost"
        return None

    async def _delete_upgrade_snapshots(
        self, names: list[str], days: int, deadline: float
    ) -> tuple[set[str], bool]:
        """Delete the named snapshots one by one until ``deadline``.

        Returns the names that failed and whether every name was attempted
        (False when the run had to stop first, see
        ``_snapshot_batch_stop_reason``, or when a failed delete left the
        connection lost). A failure of one snapshot, reported or raised, never
        stops the others.
        """
        failed: set[str] = set()
        for index, name in enumerate(names):
            if reason := self._snapshot_batch_stop_reason(
                days, deadline, first=index == 0
            ):
                _LOGGER.debug(
                    "TrueNAS %s: snapshot clean-up stopped (%s), %d snapshot(s) "
                    "left, retrying hourly",
                    self.host,
                    reason,
                    len(names) - index,
                )
                return failed, False
            if await self._delete_upgrade_snapshot(name, days):
                continue
            if not self.api.connected():
                # A delete that failed on a dead connection says nothing about
                # the snapshot: it is not marked failed, and the run counts as
                # unfinished (also for the last name, which no later check
                # would catch), so the hourly retry tries it again.
                _LOGGER.debug(
                    "TrueNAS %s: snapshot clean-up stopped (connection lost), "
                    "retrying hourly",
                    self.host,
                )
                return failed, False
            failed.add(name)
        return failed, True

    async def _delete_upgrade_snapshot(self, name: str, days: int) -> bool:
        """Delete one snapshot, log the outcome and return whether it is gone."""
        try:
            result = await self.api.query("pool.snapshot.delete", [name])
        except asyncio.CancelledError:
            # The request may already be on its way: every deletion is logged.
            # The next run lists the snapshots again, so the outcome self-heals.
            _LOGGER.info(
                "TrueNAS %s: deleting app upgrade snapshot %s was interrupted, "
                "it may or may not be gone",
                self.host,
                name,
            )
            raise
        except Exception:
            _LOGGER.warning(
                "TrueNAS %s failed deleting app upgrade snapshot %s",
                self.host,
                name,
                exc_info=True,
            )
            return False
        if result is None:
            _LOGGER.warning(
                "TrueNAS %s could not delete app upgrade snapshot %s: %s",
                self.host,
                name,
                self.api.error or "unknown error",
            )
            return False
        _LOGGER.info(
            "TrueNAS %s deleted app upgrade snapshot %s (older than %d day(s))",
            self.host,
            name,
            days,
        )
        return True

    # ---------------------------
    #   get_updatecheck
    # ---------------------------
    async def get_updatecheck(self) -> None:
        """Check for pending updates via the aiotruenas domain layer.

        ``TrueNASState.get_update()`` returns a standalone flat map (its
        "no update pending" resting state already matches this coordinator's
        prior defaults: ``update_state="IDLE"``, ``update_version=
        "up-to-date"``); merged into ``system_info`` here so the update
        sensors' data paths are unchanged. Falls back to the current running
        version, matching the previous local default, when no update is
        pending and ``system_info`` already has one.
        """
        update = await self.state.get_update()
        if update["update_version"] == "up-to-date" and self.ds["system_info"].get(
            "version"
        ):
            update = {**update, "update_version": self.ds["system_info"]["version"]}
        self.ds["system_info"].update(update)
        if update["update_available"]:
            _LOGGER.debug("TrueNAS Update found: %s", update["update_version"])

    # ---------------------------
    #   get_systemstats
    # ---------------------------
    async def get_systemstats(self) -> None:
        """Get system statistics via aiotruenas ``TrueNASSystem`` (partial mode).

        Stores the readings in ``system_data``. A graph that fails or has no
        reading keeps its previous values there and is reported by
        ``_log_systemstats_staleness`` -- so is every graph when the whole
        call fails (e.g. the connection drops mid-poll).
        """
        interfaces = self.ds["interface"]
        graphs = _systemstats_graphs(self._system_info)
        stale: dict[str, TrueNASError | None]
        try:
            stats = await self.system.get_system_stats(self._system_info, partial=True)
        except TrueNASError as err:
            stale = dict.fromkeys(graphs, err)
        else:
            self._system_stats = _retain_known_system_stats(
                self._system_stats, stats, interfaces.keys()
            )
            stale = dict(stats.failed_graphs)
            for graph in _graphs_without_reading(stats, graphs, interfaces.keys()):
                stale[graph] = None
        if not interfaces:
            # No interfaces to attribute throughput to yet: as with the former
            # TrueNASState endpoint, "interface" is neither stale nor recovered
            # (dropping it from the logged set first suppresses the recovery log).
            stale.pop("interface", None)
            self._systemstats_stale_graphs_logged -= {"interface"}
        self._log_systemstats_staleness(stale)

    def _log_systemstats_staleness(
        self, stale: Mapping[str, TrueNASError | None]
    ) -> None:
        """Warn once when a netdata graph starts failing (staying silent
        while it keeps failing), and log once when it recovers, so a stuck
        graph (stale field values every poll) is visible in the log instead
        of silently never refreshing.

        ``stale`` maps each stale graph to its error, or ``None`` when the
        graph answered without a usable reading.
        """
        stale_graphs = frozenset(stale)
        if newly_stale := stale_graphs - self._systemstats_stale_graphs_logged:
            _LOGGER.warning(
                "TrueNAS system stats graph(s) failed, values may be stale: %s",
                ", ".join(
                    f"{graph} ({_stale_graph_reason(stale[graph])})"
                    for graph in sorted(newly_stale)
                ),
            )
        if recovered := self._systemstats_stale_graphs_logged - stale_graphs:
            _LOGGER.info(
                "TrueNAS system stats graph(s) recovered: %s",
                ", ".join(sorted(recovered)),
            )
        self._systemstats_stale_graphs_logged = stale_graphs

    # ---------------------------
    #   get_service
    # ---------------------------
    # Verified against a live TrueNAS instance (2026-08-21): core.subscribe on
    # "service.query" is accepted and returns a real subscription id. Services
    # change rarely (start/stop of a handful of daemons), so -- like alerts --
    # any push message is treated as a pure "something changed, refetch now"
    # signal and re-runs the same full query _refresh_service already does
    # every poll tick.
    _SERVICE_EVENT = "service.query"

    async def get_service(self) -> None:
        """Refresh services, then ensure the push subscription is active."""
        await self._refresh_locked(self._service_push, self._refresh_service)
        await self._ensure_push_subscription(
            self._service_push,
            self._SERVICE_EVENT,
            self._on_service_push,
            label="service",
        )

    async def _on_service_push(self, _batch: list[Any]) -> None:
        """Immediately refresh service state on push notification."""
        await self._refresh_locked(self._service_push, self._refresh_service)
        self.async_set_updated_data(self.ds)

    async def stop_service_push(self) -> None:
        """Stop the service push subscription, e.g. on unload."""
        await self._stop_push_subscription(self._service_push)

    async def _refresh_service(self) -> None:
        """Query services via the aiotruenas domain layer."""
        self.ds["service"] = _as_str_keyed(await self.state.get_service())

    # ---------------------------
    #   get_pool
    # ---------------------------
    # Verified against a live TrueNAS instance (2026-08-22): core.subscribe on
    # "pool.query" is accepted and returns a real subscription id. Pool health
    # changes (degraded/faulted, capacity, scrub state, etc.) are infrequent,
    # so -- like service -- any push message is treated as a pure "something
    # changed, refetch now" signal and re-runs the same full query
    # _refresh_pool already does every poll tick.
    _POOL_EVENT = "pool.query"

    async def get_pool(self) -> None:
        """Refresh pools, then ensure the push subscription is active."""
        await self._refresh_locked(self._pool_push, self._refresh_pool)
        await self._ensure_push_subscription(
            self._pool_push,
            self._POOL_EVENT,
            self._on_pool_push,
            label="pool",
        )

    async def _on_pool_push(self, _batch: list[Any]) -> None:
        """Immediately refresh pool state on push notification."""
        await self.async_refresh_pools()

    async def async_refresh_pools(self) -> None:
        """Re-read pool state now and notify the entities.

        Also used by the scrub buttons (#204): they check the pool's current
        scrub state rather than the last poll's -- resume is START, so on a
        stale PAUSED it would begin a fresh scrub -- and show the result of
        their action without waiting for the next poll.
        """
        await self._refresh_locked(self._pool_push, self._refresh_pool)
        self.async_set_updated_data(self.ds)

    async def stop_pool_push(self) -> None:
        """Stop the pool push subscription, e.g. on unload."""
        await self._stop_push_subscription(self._pool_push)

    async def _refresh_pool(self) -> None:
        """Refresh pool state via the aiotruenas domain layer.

        ``TrueNASState.get_pool()`` refreshes and derives pool capacity from
        its own, internally-fetched dataset snapshot (see its docstring), so
        this no longer reads/writes ``self.ds["dataset"]`` -- that key
        remains exclusively owned by ``get_dataset()`` below, which is gated
        by the "datasets" monitored group independently of pool monitoring.
        """
        self.ds["pool"] = _as_str_keyed(await self.state.get_pool())

    # ---------------------------
    #   get_dataset
    # ---------------------------
    async def get_dataset(self) -> None:
        """Get datasets from TrueNAS."""
        if not self._is_group_monitored(MONITOR_GROUP_DATASETS):
            self.ds["dataset"] = {}
            return
        self.ds["dataset"] = _as_str_keyed(await self.state.get_dataset())

    # ---------------------------
    #   get_disk
    # ---------------------------
    async def get_disk(self) -> None:
        """Get disks (with netdata/API-fallback temperature enrichment) via
        the aiotruenas domain layer.
        """
        self.ds["disk"] = _as_str_keyed(await self.state.get_disk())

    # ---------------------------
    #   get_vm
    # ---------------------------
    # Verified against a live TrueNAS instance (2026-08-22): core.subscribe on
    # "vm.query" is accepted and returns a real subscription id. Like
    # service/alerts, any push message is treated as a pure "something
    # changed, refetch now" signal and re-runs the same full query
    # _refresh_vm already does every poll tick.
    _VM_EVENT = "vm.query"

    async def get_vm(self) -> None:
        """Refresh VMs, then ensure the push subscription is active."""
        if not self._is_group_monitored(MONITOR_GROUP_VMS):
            self.ds["vm"] = {}
            await self._stop_push_subscription(self._vm_push)
            return
        await self._refresh_locked(self._vm_push, self._refresh_vm)
        await self._ensure_push_subscription(
            self._vm_push,
            self._VM_EVENT,
            self._on_vm_push,
            label="vm",
        )

    async def _on_vm_push(self, _batch: list[Any]) -> None:
        """Immediately refresh VM state on push notification."""
        await self._refresh_locked(self._vm_push, self._refresh_vm)
        self.async_set_updated_data(self.ds)

    async def stop_vm_push(self) -> None:
        """Stop the VM push subscription, e.g. on unload."""
        await self._stop_push_subscription(self._vm_push)

    async def _refresh_vm(self) -> None:
        """Query VMs via the aiotruenas domain layer."""
        self.ds["vm"] = _as_str_keyed(await self.state.get_vm())

    # ---------------------------
    #   get_container
    # ---------------------------
    # Verified against a live TrueNAS instance (2026-08-22): core.subscribe on
    # both "container.query" and "virt.instance.query" is accepted and
    # returns a real subscription id. Like service/alerts, any push message
    # is treated as a pure "something changed, refetch now" signal and
    # re-runs the same full query _refresh_container already does every poll
    # tick. The topic is re-derived from supports_container_api() on every
    # call (not cached) so a mid-session TrueNAS upgrade is picked up.
    async def get_container(self) -> None:
        """Refresh containers, then ensure the push subscription is active."""
        if not self._is_group_monitored(MONITOR_GROUP_CONTAINERS):
            self.ds["container"] = {}
            await self._stop_push_subscription(self._container_push)
            return
        await self._refresh_locked(self._container_push, self._refresh_container)
        event = (
            "container.query"
            if self.supports_container_api()
            else "virt.instance.query"
        )
        await self._ensure_push_subscription(
            self._container_push,
            event,
            self._on_container_push,
            label="container",
        )

    async def _on_container_push(self, _batch: list[Any]) -> None:
        """Immediately refresh container state on push notification."""
        await self._refresh_locked(self._container_push, self._refresh_container)
        self.async_set_updated_data(self.ds)

    async def stop_container_push(self) -> None:
        """Stop the container push subscription, e.g. on unload."""
        await self._stop_push_subscription(self._container_push)

    async def _refresh_container(self) -> None:
        """Get container instances via the aiotruenas domain layer.

        ``TrueNASState.get_container()`` dispatches internally between
        ``container.query`` (TrueNAS 26.0+) and ``virt.instance.query``
        (legacy) based on its own version detection.
        """
        self.ds["container"] = _as_str_keyed(await self.state.get_container())

    # ---------------------------
    #   get_directoryservices
    # ---------------------------
    async def get_directoryservices(self) -> None:
        """Get Directory Services (AD/LDAP/IPA) status via the domain layer.

        Gating on whether the group is monitored stays here (an HA
        options-flow concern); ``TrueNASState.get_directoryservices()``
        always queries and normalizes, returning an empty map when no
        directory service is configured/enabled.
        """
        if not self._is_group_monitored(MONITOR_GROUP_DIRECTORY_SERVICES):
            self.ds["directoryservices"] = {}
            return
        self.ds["directoryservices"] = _as_str_keyed(
            await self.state.get_directoryservices()
        )

    # ---------------------------
    #   generic push-subscription helpers
    # ---------------------------
    # Shared by every push-subscribed source added after alerts (the pilot,
    # which keeps its own hand-rolled/tested implementation below rather than
    # being retrofitted onto this, to avoid touching already live-verified
    # code). New sources should follow the ``get_service``/``_refresh_service``
    # pattern near the end of this file: a ``_PushSourceState`` instance field,
    # an ``_EVENT`` constant, a thin ``get_<name>`` wrapper calling
    # ``_refresh_<name>`` + ``_ensure_push_subscription``, an
    # ``_on_<name>_push`` callback, and a ``stop_<name>_push`` for unload.
    async def _ensure_push_subscription(
        self,
        state: _PushSourceState,
        event: str,
        on_push: Callable[[list[Any]], Awaitable[None]],
        *,
        label: str,
    ) -> None:
        """(Re-)establish a push subscription for one source if not active."""
        if not self.api.connected():
            return

        if state.sub_id and not await self.api.is_subscribed(state.sub_id):
            await self._stop_push_subscription(state)

        if state.sub_id and state.event != event:
            _LOGGER.debug(
                "TrueNAS %s subscription topic changed (%s -> %s); resubscribing",
                label,
                state.event,
                event,
            )
            await self._stop_push_subscription(state)

        if state.sub_id:
            return

        if state.breaker.tripped:
            if not state.breaker.should_attempt_reset():
                return
            state.breaker.reset()

        try:
            sub_id, queue = await self.api.subscribe_events(event)
        except Exception as err:
            _LOGGER.exception(
                "Failed to establish %s subscription: %s", label, scrub_exception(err)
            )
            return

        if not sub_id or queue is None:
            _LOGGER.debug("%s subscription failed: no sub_id/queue returned", label)
            return

        async def _on_trip() -> None:
            _LOGGER.warning(
                "TrueNAS %s subscription falling back to polling after circuit "
                "breaker trip",
                label,
            )
            await self._stop_push_subscription(state)

        consumer = SubscriptionPushConsumer(
            queue, on_push, breaker=state.breaker, on_trip=_on_trip
        )
        consumer.start(task_factory=self.hass.async_create_background_task)
        state.sub_id = sub_id
        state.event = event
        state.consumer = consumer
        _LOGGER.debug("TrueNAS %s push subscription established: %s", label, sub_id)

    def _clear_push_subscription(self, state: _PushSourceState) -> None:
        """Clear local subscription state for one source."""
        state.sub_id = None
        state.event = None
        state.consumer = None

    async def _stop_push_subscription(self, state: _PushSourceState) -> None:
        """Stop one source's push subscription, e.g. on unload/breaker trip."""
        if state.consumer is not None:
            await state.consumer.stop()
        if state.sub_id and self.api.connected():
            try:
                await self.api.unsubscribe_events(state.sub_id)
            except Exception as exc:
                _LOGGER.debug(
                    "TrueNAS failed to unsubscribe %s (%s)", state.sub_id, exc
                )
        self._clear_push_subscription(state)

    async def _refresh_locked(
        self, state: _PushSourceState, refresh: Callable[[], Awaitable[None]]
    ) -> None:
        """Serialize one source's refresh calls.

        Without this, a push notification's immediate refresh can race the
        regular 60s poll's refresh of the same source; whichever finishes
        last wins, so a slower poll can silently overwrite fresher
        push-triggered state with stale data.
        """
        async with state.refresh_lock:
            await refresh()

    # ---------------------------
    #   get_alerts
    # ---------------------------
    async def get_alerts(self) -> None:
        """Refresh alerts, then ensure the push subscription is active.

        The full ``alert.list`` query below is cheap and stays unconditional
        on every poll tick, so it doubles as the safety net if the push
        subscription is inactive/tripped -- unlike ``app.stats``, alerts has
        no cost difference between "query everything" and "read the queue",
        so a failed subscription degrades straight back to today's plain
        polling instead of needing a separate fallback path.
        """
        await self._refresh_alerts()
        await self._ensure_alerts_subscription()

    async def _refresh_alerts(self) -> None:
        """Query and aggregate alerts via the aiotruenas domain layer."""
        self.ds["alerts"] = await self.state.get_alerts()

    # ---------------------------
    #   alerts push subscription helpers
    # ---------------------------
    # Subscription lifecycle:
    #   UNSUBSCRIBED: _alerts_sub_id is None.
    #   SUBSCRIBED:   _alerts_sub_id and _alerts_push_consumer are set together.
    #   stop_alerts clears both, unconditionally.
    # Verified against a live TrueNAS instance (2026-08-21): core.subscribe on
    # "alert.list" delivers a collection_update notification (msg: "removed")
    # on alert.dismiss. The push consumer below treats arrival of any message
    # as a pure "something changed, refetch now" signal and re-runs the same
    # full query _refresh_alerts already does every poll tick, rather than
    # trying to reconstruct the aggregated counts from partial CRUD payloads.
    _ALERTS_EVENT = "alert.list"

    async def _ensure_alerts_subscription(self) -> None:
        """(Re-)establish the alerts push subscription if not already active."""
        if not self.api.connected():
            return

        if self._alerts_sub_id and not await self.api.is_subscribed(
            self._alerts_sub_id
        ):
            await self.stop_alerts()

        if self._alerts_sub_id:
            return

        if self._alerts_breaker.tripped:
            if not self._alerts_breaker.should_attempt_reset():
                return
            self._alerts_breaker.reset()

        try:
            sub_id, queue = await self.api.subscribe_events(self._ALERTS_EVENT)
        except Exception as err:
            _LOGGER.exception(
                "Failed to establish alerts subscription: %s", scrub_exception(err)
            )
            return

        if not sub_id or queue is None:
            _LOGGER.debug("Alerts subscription failed: no sub_id/queue returned")
            return

        consumer = SubscriptionPushConsumer(
            queue,
            self._on_alerts_push,
            breaker=self._alerts_breaker,
            on_trip=self._on_alerts_breaker_trip,
        )
        consumer.start(task_factory=self.hass.async_create_background_task)
        self._alerts_sub_id = sub_id
        self._alerts_push_consumer = consumer
        _LOGGER.debug("TrueNAS alerts push subscription established: %s", sub_id)

    async def _on_alerts_push(self, _batch: list[Any]) -> None:
        """Immediately refresh alerts state on push notification (Sofort-Trigger)."""
        await self._refresh_alerts()
        self.async_set_updated_data(self.ds)

    async def _on_alerts_breaker_trip(self) -> None:
        """Unsubscribe and fall back to plain polling after the breaker trips."""
        _LOGGER.warning(
            "TrueNAS alerts subscription falling back to polling after circuit "
            "breaker trip"
        )
        await self.stop_alerts()

    def _clear_alerts_subscription(self) -> None:
        """Clear local alerts subscription state."""
        self._alerts_sub_id = None
        self._alerts_push_consumer = None

    async def stop_alerts(self) -> None:
        """Stop the alerts push subscription, e.g. on unload."""
        if self._alerts_push_consumer is not None:
            await self._alerts_push_consumer.stop()
        if self._alerts_sub_id and self.api.connected():
            try:
                await self.api.unsubscribe_events(self._alerts_sub_id)
            except Exception as exc:
                _LOGGER.debug(
                    "TrueNAS failed to unsubscribe alerts %s (%s)",
                    self._alerts_sub_id,
                    exc,
                )
        self._clear_alerts_subscription()

    # ---------------------------
    #   get_certificates
    # ---------------------------
    async def get_certificates(self) -> None:
        """Get TrueNAS certificates.

        Keyed by ``identity`` -- the certificate's subject common name
        (``common``), falling back to ``name`` when that is empty or shared
        by more than one certificate in this poll -- rather than ``name``
        itself. ``name`` is DB-unique in TrueNAS and stable across TrueNAS's
        own in-place scheduled auto-renewal (#61), but tools that rotate
        certificates via ``certificate.create`` (e.g. the deploy-freenas ACME
        helper) mint a fresh, timestamped ``name`` on every run, which still
        orphaned the sensor on every renewal (#113). The common name
        identifies the underlying domain and stays stable across such
        rotations -- unless it collides with another certificate's, in which
        case keying by it would silently drop one of them (each new entry
        overwriting the previous one under the same dict key), so those fall
        back to the always-unique ``name`` instead.
        """
        certificates = await self.api.query("certificate.query")
        if isinstance(certificates, list):
            _assign_certificate_identities(
                certificates, self._poisoned_certificate_commons
            )
        self.ds["certificate"] = parse_api(
            data={},
            source=certificates,
            key="_identity",
            vals=_CERTIFICATE_VALS,
        )
        now = dt_util.utcnow()
        for cert in self.ds["certificate"].values():
            if not isinstance(cert, dict):
                continue
            until = cert.get("until")
            cert["days_until_expiry"] = (
                max(0, (until - now).days) if isinstance(until, datetime) else None
            )

    # ---------------------------
    #   get_arc
    # ---------------------------
    async def get_arc(self) -> None:
        """Get ZFS ARC hit ratio via the aiotruenas domain layer."""
        self.ds["arc"] = await self.state.get_arc()

    # ---------------------------
    #   get_smb
    # ---------------------------
    async def get_smb(self) -> None:
        """Get active SMB connections via the aiotruenas domain layer.

        Own ``"smb"`` ds key (not merged into ``system_info``): ``get_smb()``
        never raises on a failed/malformed ``smb.status`` response, it logs
        once and returns the previous count instead -- keeping it separate
        lets ``is_data_path_failing("smb")`` (via ``TrueNASState.
        stale_endpoints``) mark just the smb_connections entity unavailable
        on a stuck fetch, rather than every system_info entity (hostname,
        version, uptime, ...).

        ``smb.status`` is a private, full-admin-only method on TrueNAS 25.10.
        aiotruenas (1.9.0+) enables private methods on the connection first,
        so TrueNAS no longer logs a "Private method ... called on a connection
        without private_methods enabled" warning per call; a read-only key's
        EACCES makes it stop querying until the next reload (the sensor then
        stays unavailable).

        Skipped while the SMB connections sensor is disabled: it is the only
        reader of ``ds["smb"]``, so the call would be wasted.
        """
        if self._smb_sensor_disabled():
            return
        self.ds["smb"] = await self.state.get_smb()

    def _smb_sensor_disabled(self) -> bool:
        """Return True when the SMB connections sensor is registered and disabled.

        Checked on every poll (a registry lookup), so re-enabling the sensor
        resumes polling without a reload. No registry entry yet (first setup)
        means poll, so the sensor is created with data.
        """
        config_entry = getattr(self, "config_entry", None)
        if config_entry is None:
            return False
        # Local import: entity.py imports this module.
        from .entity import format_unique_id, resolve_entry_identity

        ent_reg = er.async_get(self.hass)
        entity_id = ent_reg.async_get_entity_id(
            Platform.SENSOR,
            DOMAIN,
            format_unique_id(
                resolve_entry_identity(config_entry), "system_smb_connections"
            ),
        )
        entry = ent_reg.async_get(entity_id) if entity_id else None
        return entry is not None and entry.disabled_by is not None

    # ---------------------------
    #   get_ups
    # ---------------------------
    async def get_ups(self) -> None:
        """Get UPS readings via the aiotruenas domain layer, if a UPS is present."""
        if not self._is_group_monitored(MONITOR_GROUP_UPS):
            self.ds["ups"] = {}
            return
        self.ds["ups"] = await self.state.get_ups()

    # ---------------------------
    #   get_cloudsync
    # ---------------------------
    # Verified against a live TrueNAS instance (2026-08-22): core.subscribe on
    # "cloudsync.query" is accepted and returns a real subscription id. Like
    # service/alerts, any push message is treated as a pure "something
    # changed, refetch now" signal and re-runs the same full query
    # _refresh_cloudsync already does every poll tick.
    _CLOUDSYNC_EVENT = "cloudsync.query"

    async def get_cloudsync(self) -> None:
        """Refresh cloudsync tasks, then ensure the push subscription is active."""
        if not self._is_group_monitored(MONITOR_GROUP_CLOUDSYNC):
            self.ds["cloudsync"] = {}
            await self._stop_push_subscription(self._cloudsync_push)
            return
        await self._refresh_locked(self._cloudsync_push, self._refresh_cloudsync)
        await self._ensure_push_subscription(
            self._cloudsync_push,
            self._CLOUDSYNC_EVENT,
            self._on_cloudsync_push,
            label="cloudsync",
        )

    async def _on_cloudsync_push(self, _batch: list[Any]) -> None:
        """Immediately refresh cloudsync state on push notification."""
        await self._refresh_locked(self._cloudsync_push, self._refresh_cloudsync)
        self.async_set_updated_data(self.ds)

    async def stop_cloudsync_push(self) -> None:
        """Stop the cloudsync push subscription, e.g. on unload."""
        await self._stop_push_subscription(self._cloudsync_push)

    async def _refresh_cloudsync(self) -> None:
        """Query cloudsync tasks via the aiotruenas domain layer."""
        self.ds["cloudsync"] = _as_str_keyed(await self.state.get_cloudsync())

    # ---------------------------
    #   get_replication
    # ---------------------------
    # Verified against a live TrueNAS instance (2026-08-22): core.subscribe on
    # "replication.query" is accepted and returns a real subscription id. Like
    # service/alerts, any push message is treated as a pure "something
    # changed, refetch now" signal and re-runs the same full query
    # _refresh_replication already does every poll tick.
    _REPLICATION_EVENT = "replication.query"

    async def get_replication(self) -> None:
        """Refresh replication tasks, then ensure the push subscription is active."""
        if not self._is_group_monitored(MONITOR_GROUP_REPLICATION):
            self.ds["replication"] = {}
            await self._stop_push_subscription(self._replication_push)
            return
        await self._refresh_locked(self._replication_push, self._refresh_replication)
        await self._ensure_push_subscription(
            self._replication_push,
            self._REPLICATION_EVENT,
            self._on_replication_push,
            label="replication",
        )

    async def _on_replication_push(self, _batch: list[Any]) -> None:
        """Immediately refresh replication state on push notification."""
        await self._refresh_locked(self._replication_push, self._refresh_replication)
        self.async_set_updated_data(self.ds)

    async def stop_replication_push(self) -> None:
        """Stop the replication push subscription, e.g. on unload."""
        await self._stop_push_subscription(self._replication_push)

    async def _refresh_replication(self) -> None:
        """Query replication tasks via the aiotruenas domain layer."""
        self.ds["replication"] = _as_str_keyed(await self.state.get_replication())

    # ---------------------------
    #   get_rsync
    # ---------------------------
    # Verified against a live TrueNAS instance (2026-08-22): core.subscribe on
    # "rsynctask.query" is accepted and returns a real subscription id. Like
    # service/alerts, any push message is treated as a pure "something
    # changed, refetch now" signal and re-runs the same full query
    # _refresh_rsync already does every poll tick.
    _RSYNC_EVENT = "rsynctask.query"

    async def get_rsync(self) -> None:
        """Refresh rsync tasks, then ensure the push subscription is active."""
        if not self._is_group_monitored(MONITOR_GROUP_RSYNC):
            self.ds["rsynctask"] = {}
            await self._stop_push_subscription(self._rsync_push)
            return
        await self._refresh_locked(self._rsync_push, self._refresh_rsync)
        await self._ensure_push_subscription(
            self._rsync_push,
            self._RSYNC_EVENT,
            self._on_rsync_push,
            label="rsync",
        )

    async def _on_rsync_push(self, _batch: list[Any]) -> None:
        """Immediately refresh rsync task state on push notification."""
        await self._refresh_locked(self._rsync_push, self._refresh_rsync)
        self.async_set_updated_data(self.ds)

    async def stop_rsync_push(self) -> None:
        """Stop the rsync push subscription, e.g. on unload."""
        await self._stop_push_subscription(self._rsync_push)

    async def _refresh_rsync(self) -> None:
        """Query rsync tasks via the aiotruenas domain layer."""
        self.ds["rsynctask"] = _as_str_keyed(await self.state.get_rsync())

    # ---------------------------
    #   get_snapshottask
    # ---------------------------
    async def get_snapshottask(self) -> None:
        """Get snapshot tasks via the aiotruenas domain layer."""
        if not self._is_group_monitored(MONITOR_GROUP_SNAPSHOTS):
            self.ds["snapshottask"] = {}
            return
        self.ds["snapshottask"] = _as_str_keyed(await self.state.get_snapshottask())

    # ---------------------------
    #   get_scrub
    # ---------------------------
    async def get_scrub(self) -> None:
        """Get pool scrub tasks via the aiotruenas domain layer."""
        self.ds["scrub"] = _as_str_keyed(await self.state.get_scrub())

    # ---------------------------
    #   get_app
    # ---------------------------
    # Verified against a live TrueNAS instance (2026-08-22): core.subscribe on
    # "app.query" is accepted and returns a real subscription id. Like
    # service/alerts, any push message is treated as a pure "something
    # changed, refetch now" signal and re-runs the same full query
    # _refresh_app already does every poll tick. get_app has no monitor-group
    # gate today (unlike get_app_stats, which gates on MONITOR_GROUP_
    # CONTAINERS), so this wrapper stays ungated too.
    _APP_EVENT = "app.query"

    async def get_app(self) -> None:
        """Refresh apps, then ensure the push subscription is active."""
        await self._refresh_locked(self._app_push, self._refresh_app)
        await self._ensure_push_subscription(
            self._app_push,
            self._APP_EVENT,
            self._on_app_push,
            label="app",
        )

    async def _on_app_push(self, _batch: list[Any]) -> None:
        """Immediately refresh app state on push notification."""
        await self._refresh_locked(self._app_push, self._refresh_app)
        self.async_set_updated_data(self.ds)

    async def stop_app_push(self) -> None:
        """Stop the app push subscription, e.g. on unload."""
        await self._stop_push_subscription(self._app_push)

    _APP_UPDATE_JOB_FIELDS = (
        "update_jobid",
        "update_progress",
        "update_state",
        "update_description",
        "update_adopted_jobid",
        "update_ended_jobid",
    )
    _APP_UPDATE_JOB_DEFAULTS: dict[str, Any] = {
        "update_jobid": 0,
        "update_progress": 0,
        "update_state": "unknown",
        "update_description": "",
        # Set for a job adopted after setup until the update entity has
        # started watching it (see TrueNASAppUpdate._watch_adopted_upgrade).
        "update_adopted_jobid": 0,
        # The job whose final state ``update_state`` holds once tracking ended.
        "update_ended_jobid": 0,
    }

    async def _refresh_app(self) -> None:
        """Query apps via the aiotruenas domain layer, then track update jobs.

        Update-job tracking (``update_jobid``/``update_progress``/...) is not
        part of the domain layer's normalization -- it is tied to this
        integration's own HA update-entity polling. ``TrueNASState`` returns
        its own internally-cached dict on every call, which never carries
        these fields, so an in-progress job's tracking state is carried
        forward by hand from the previous ``self.ds["app"]`` snapshot instead
        of being lost (reset to "no job running") on every poll.
        """
        previous = self.ds["app"]
        self.ds["app"] = _as_str_keyed(await self.state.get_app())
        self._app_fresh = True
        for uid, vals in self.ds["app"].items():
            carried = previous.get(uid, {})
            for field in self._APP_UPDATE_JOB_FIELDS:
                vals[field] = carried.get(field, self._APP_UPDATE_JOB_DEFAULTS[field])
            vals["reported_state"] = vals.get("state")
            self._set_app_status(uid, vals)

        await self._refresh_app_update_jobs()

    def _set_app_status(self, uid: str, vals: dict[str, Any]) -> None:
        """Show a running transition, else what TrueNAS last reported."""
        state = self.app_transition(uid) or vals.get("reported_state")
        vals["state"] = state
        # Translation keys for attribute values have to be lowercase.
        vals["status"] = str(state or "unknown").lower()

    def _show_app_status(self, app_id: str) -> None:
        """Apply the transitions to one app and notify the entities."""
        if vals := self.ds["app"].get(app_id):
            vals.setdefault("reported_state", vals.get("state"))
            self._set_app_status(app_id, vals)
            self.async_update_listeners()

    def app_transition(self, app_id: str) -> str | None:
        """Return the state shown for an app while a job for it runs."""
        running = self._app_transitions.get(app_id)
        return running[-1] if running else None

    def begin_app_transition(self, app_id: str, state: str) -> None:
        """Show ``state`` for an app until its start or stop job has ended.

        A quick job can end before TrueNAS reports the transition at all.
        """
        self._app_transitions.setdefault(app_id, []).append(state)
        self._show_app_status(app_id)

    def end_app_transition(self, app_id: str, state: str) -> None:
        """Drop one job's transition; other jobs on the app keep theirs."""
        running = self._app_transitions.get(app_id, [])
        if state in running:
            running.remove(state)
        if not running:
            self._app_transitions.pop(app_id, None)
        self._show_app_status(app_id)

    # ---------------------------
    #   App watchdog
    # ---------------------------
    def begin_app_restart(self, app_id: str) -> None:
        """Hold an app while the restart after a failed update is pending."""
        self._app_restart_holds[app_id] = self._app_restart_holds.get(app_id, 0) + 1

    def end_app_restart(self, app_id: str) -> None:
        """Release one hold taken by ``begin_app_restart``."""
        remaining = self._app_restart_holds.get(app_id, 0) - 1
        if remaining > 0:
            self._app_restart_holds[app_id] = remaining
        else:
            self._app_restart_holds.pop(app_id, None)

    def _app_busy(self, app_id: str, vals: dict[str, Any]) -> bool:
        """Whether an update, a restart or a user's start/stop is still running."""
        return bool(
            vals.get("update_jobid")
            or app_id in self._app_restart_holds
            or self.app_transition(app_id)
        )

    async def _async_run_app_watchdog(self) -> None:
        """Judge the watched apps after a poll; a failure must not fail the poll."""
        try:
            await self._judge_watched_apps()
        except Exception:
            _LOGGER.exception("App watchdog failed on %s", self.host)

    async def _judge_watched_apps(self) -> None:
        """Ask the app watchdog what each watched app needs and carry it out."""
        if not self._app_fresh:
            # The app query failed this poll: the states are from an older poll.
            return
        self._warn_about_malformed_watchdog_options()
        in_grace = time.monotonic() - self._watchdog_started < WATCHDOG_BOOT_GRACE_SEC
        apps = self.ds.get("app", {})
        # An app that TrueNAS no longer reports (e.g. uninstalled) gets no repair.
        for gone in self.app_watchdog.known_apps() - set(apps):
            self.app_watchdog.forget(gone)
            self._clear_app_watchdog_issues(gone)
        for app_id, vals in apps.items():
            try:
                await self._judge_watched_app(app_id, vals, in_grace=in_grace)
            except Exception:
                # One app must not stop the others; the next poll may judge it again.
                self.app_watchdog.unreport(app_id)
                _LOGGER.exception(
                    "App watchdog failed for app %s on %s", app_id, self.host
                )

    async def _judge_watched_app(
        self, app_id: str, vals: dict[str, Any], *, in_grace: bool
    ) -> None:
        """Judge one app and carry out the watchdog's decision."""
        mode = watchdog_mode(self.config_entry.options, app_id)
        if mode is None:
            self.app_watchdog.forget(app_id)
            self._clear_app_watchdog_issues(app_id)
            return
        action = self.app_watchdog.evaluate(
            app_id,
            vals.get("reported_state"),
            mode=mode,
            busy=self._app_busy(app_id, vals),
            now=time.monotonic(),
            in_grace=in_grace,
        )
        if action is WatchAction.NONE and vals.get("reported_state") in APP_ON_STATES:
            # Repairs left by an earlier run (before a restart) end with the app.
            self._clear_app_watchdog_issues(app_id)
        if action is WatchAction.NONE:
            await self._retry_pending_pushes(app_id)
        await self._apply_app_watchdog_action(app_id, action)

    def _warn_about_malformed_watchdog_options(self) -> None:
        """Log once when a watchdog option has the wrong type; it is then ignored."""
        if self._watchdog_options_checked:
            return
        self._watchdog_options_checked = True
        options = self.config_entry.options
        for key in (
            CONF_WATCHDOG_MONITOR_APPS,
            CONF_WATCHDOG_AUTO_START_APPS,
            CONF_WATCHDOG_NOTIFY,
        ):
            value = options.get(key)
            if value is not None and not (
                isinstance(value, list) and all(isinstance(item, str) for item in value)
            ):
                _LOGGER.warning(
                    "App watchdog ignores %s: expected a list, got %r", key, value
                )

    async def _push_watchdog_repair(
        self,
        key: str,
        app_id: str,
        *,
        is_new: bool,
        title: str,
        message: str,
        urgent: bool,
    ) -> None:
        """Push a repair that was just raised, and again while its push failed."""
        token = self._app_watchdog_issue_id(key, app_id)
        pending = self._pending_watchdog_pushes.get(token)
        if pending is None and not is_new:
            return
        attempts, only = pending if pending is not None else (0, None)
        failed = await self._async_push_app_watchdog(
            app_id, title=title, message=message, urgent=urgent, only=only
        )
        if not failed:
            self._pending_watchdog_pushes.pop(token, None)
        elif attempts + 1 >= WATCHDOG_PUSH_MAX_ATTEMPTS:
            self._pending_watchdog_pushes.pop(token, None)
            _LOGGER.error(
                "App watchdog dropped the push for %s after %d attempts; "
                "failed targets: %s",
                token,
                attempts + 1,
                ", ".join(sorted(failed)),
            )
        else:
            self._pending_watchdog_pushes[token] = (attempts + 1, failed)

    def _is_new_watchdog_issue(self, key: str, app_id: str) -> bool:
        """Whether the repair is not open yet, so its push has not been sent."""
        issue = ir.async_get(self.hass).async_get_issue(
            DOMAIN, self._app_watchdog_issue_id(key, app_id)
        )
        return issue is None

    def _repair_text(self, key: str, app_id: str) -> dict[str, Any]:
        """Title, message and urgency of the push for one watchdog repair."""
        if key == ISSUE_APP_STOPPED:
            return {
                "title": "TrueNAS app stopped",
                "message": f"{app_id} on {self.host} is not running.",
                "urgent": False,
            }
        return {
            "title": "TrueNAS app could not be started",
            "message": (
                f"{app_id} on {self.host} did not stay running. "
                "The app watchdog gave up; check the app in TrueNAS."
            ),
            "urgent": True,
        }

    async def _retry_pending_pushes(self, app_id: str) -> None:
        """Send again the pushes of this app that did not get through yet."""
        for key in (ISSUE_APP_STOPPED, ISSUE_APP_START_FAILED):
            if (
                self._app_watchdog_issue_id(key, app_id)
                in self._pending_watchdog_pushes
            ):
                await self._push_watchdog_repair(
                    key, app_id, is_new=False, **self._repair_text(key, app_id)
                )

    async def _apply_app_watchdog_action(
        self, app_id: str, action: WatchAction
    ) -> None:
        """Carry out one decision of the app watchdog."""
        if action is WatchAction.START:
            await self._async_watchdog_start(app_id, refresh=False)
        elif action is WatchAction.REPORT:
            self._clear_app_watchdog_issues(app_id, keep=ISSUE_APP_STOPPED)
            is_new = self._is_new_watchdog_issue(ISSUE_APP_STOPPED, app_id)
            self._raise_app_watchdog_issue(ISSUE_APP_STOPPED, app_id, fixable=True)
            await self._push_watchdog_repair(
                ISSUE_APP_STOPPED,
                app_id,
                is_new=is_new,
                **self._repair_text(ISSUE_APP_STOPPED, app_id),
            )
        elif action is WatchAction.GIVE_UP:
            self._clear_app_watchdog_issues(app_id, keep=ISSUE_APP_START_FAILED)
            is_new = self._is_new_watchdog_issue(ISSUE_APP_START_FAILED, app_id)
            self._raise_app_watchdog_issue(
                ISSUE_APP_START_FAILED, app_id, fixable=False
            )
            await self._push_watchdog_repair(
                ISSUE_APP_START_FAILED,
                app_id,
                is_new=is_new,
                **self._repair_text(ISSUE_APP_START_FAILED, app_id),
            )
        elif action is WatchAction.CLEARED:
            self._clear_app_watchdog_issues(app_id)

    async def _async_watchdog_start(self, app_id: str, *, refresh: bool = True) -> bool:
        """Ask TrueNAS to start an app; the outcome is judged on a later poll.

        Returns whether TrueNAS accepted the start.
        """
        if not self.api.connected():
            # No answer from TrueNAS at all: not a refused start, so nothing is counted.
            _LOGGER.debug("App watchdog waits for the connection to %s", self.host)
            return False
        job_id = await self.api.query("app.start", [app_id])
        accepted = isinstance(job_id, int)
        self.app_watchdog.note_start(app_id, accepted=accepted, now=time.monotonic())
        if accepted:
            _LOGGER.info("App watchdog started app %s on %s", app_id, self.host)
        else:
            _LOGGER.warning(
                "App watchdog could not start app %s on %s: %s",
                app_id,
                self.host,
                self.api.error or "TrueNAS returned no job",
            )
        if refresh:
            await self.async_request_refresh()
        return accepted

    async def async_start_app_from_watchdog(self, app_id: str) -> bool:
        """Start an app on request of a repair; returns whether TrueNAS accepted it."""
        return await self._async_watchdog_start(app_id)

    async def async_handle_watchdog_notification(self, action: str) -> None:
        """Start the app whose "start" button on a watchdog push was tapped."""
        for app_id in self.ds.get("app", {}):
            if action == watchdog_start_action_id(self.config_entry.entry_id, app_id):
                await self._async_watchdog_start(app_id)
                return

    def _app_watchdog_issue_id(self, key: str, app_id: str) -> str:
        """Repairs id of one watchdog issue: ``<key>_<entry_id>_<app>``."""
        return f"{key}_{self.config_entry.entry_id}_{app_id}"

    def _raise_app_watchdog_issue(
        self, key: str, app_id: str, *, fixable: bool
    ) -> None:
        """Raise a watchdog repair for one app."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._app_watchdog_issue_id(key, app_id),
            is_fixable=fixable,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
            translation_placeholders={"app": app_id},
            **self._issue_entry_kwargs(),
        )

    def _clear_app_watchdog_issues(
        self, app_id: str, *, keep: str | None = None
    ) -> None:
        """Withdraw the watchdog repairs of one app, except ``keep``."""
        for key in (ISSUE_APP_STOPPED, ISSUE_APP_START_FAILED):
            if key != keep:
                token = self._app_watchdog_issue_id(key, app_id)
                ir.async_delete_issue(self.hass, DOMAIN, token)
                if self._pending_watchdog_pushes.pop(token, None) is not None:
                    _LOGGER.info(
                        "App watchdog dropped the pending push for %s: "
                        "the repair is gone",
                        token,
                    )

    async def _async_push_app_watchdog(
        self,
        app_id: str,
        *,
        title: str,
        message: str,
        urgent: bool,
        only: frozenset[str] | None = None,
    ) -> frozenset[str]:
        """Push a watchdog message to the configured notify services.

        ``only`` limits the push to the targets named in it (a retry). Returns the
        targets that failed, so only those are tried again later.
        """
        targets = self.config_entry.options.get(CONF_WATCHDOG_NOTIFY, [])
        if not isinstance(targets, list):
            return frozenset()
        failed: set[str] = set()
        payload = {
            "title": title,
            "message": message,
            "data": {
                "push": {
                    "interruption-level": "time-sensitive" if urgent else "active"
                },
                "actions": [
                    {
                        "action": watchdog_start_action_id(
                            self.config_entry.entry_id, app_id
                        ),
                        "title": "Start app",
                    }
                ],
            },
        }
        for target in targets:
            if only is not None and target not in only:
                continue
            domain, _, service = str(target).partition(".")
            if domain != "notify" or not service:
                _LOGGER.warning("App watchdog skips %s: not a notify service", target)
                continue
            try:
                await self.hass.services.async_call(
                    domain, service, payload, blocking=False
                )
            except Exception as err:  # one bad target must not stop the others
                failed.add(target)
                _LOGGER.warning("App watchdog push to %s failed: %s", target, err)
        return frozenset(failed)

    async def _refresh_app_update_jobs(self) -> None:
        """Mirror the state of every tracked app upgrade job into ``ds["app"]``.

        The update entity polls its own job at a much higher cadence while an
        install is running; this per-poll pass is the safety net that keeps the
        entity from staying "in progress" forever (e.g. after HA restarts mid
        upgrade or if the entity's tracking loop gave up).
        """
        if not self._app_upgrade_jobs_adopted:
            await self._adopt_running_app_upgrade_jobs()
        for uid, vals in self.ds["app"].items():
            if vals.get("update_jobid"):
                await self.async_refresh_app_update_job(uid)

    async def _adopt_running_app_upgrade_jobs(self) -> None:
        """Track app upgrade jobs that were already running before setup.

        ``update_jobid`` lives in memory only, so after an HA restart or entry
        reload a running upgrade would otherwise show as idle until it ends.
        A failed lookup is retried on the next poll, and so is a job whose app
        is not (yet) in the app data or that waits behind another tracked job
        of the same app; once such a job ends, it no longer shows up here and
        adoption completes.
        """
        jobs = await self.api.query(
            _CORE_GET_JOBS,
            params=[
                [
                    ["method", "=", "app.upgrade"],
                    ["state", "in", sorted(APP_UPDATE_JOB_ACTIVE_STATES)],
                ]
            ],
        )
        if not isinstance(jobs, list):
            return
        adopted_all = True
        for job in jobs:
            uid = _upgrade_job_app(job)
            if uid is None:
                continue
            vals = self.ds["app"].get(uid)
            if vals is None:
                _LOGGER.debug(
                    "Upgrade job %s for app %s on %s is running, but the app is "
                    "not known yet; retrying on the next poll",
                    job["id"],
                    uid,
                    self.host,
                )
                adopted_all = False
                continue
            tracked = vals.get("update_jobid")
            if tracked:
                # Another upgrade of this app is queued: adopt it once the
                # tracked one has ended.
                adopted_all = adopted_all and tracked == job["id"]
                continue
            vals["update_jobid"] = job["id"]
            vals["update_adopted_jobid"] = job["id"]
            vals["update_state"] = job["state"]
            _LOGGER.debug(
                "Tracking upgrade job %s for app %s on %s that was already running",
                job["id"],
                uid,
                self.host,
            )
        self._app_upgrade_jobs_adopted = adopted_all

    async def async_refresh_app_update_job(self, uid: str) -> dict[str, Any] | None:
        """Poll the upgrade job of app ``uid`` and store its progress.

        Writes ``update_state``, ``update_progress`` (percent) and
        ``update_description`` into the app's data. Once the job leaves an
        active state (or can no longer be found) ``update_jobid`` is reset so
        the app can be upgraded again.

        Returns the raw job dict, or ``None`` when there is nothing to track or
        the API call failed (in which case tracking state is left untouched).
        """
        vals = self.ds.get("app", {}).get(uid)
        if not vals:
            return None
        job_id = vals.get("update_jobid")
        if not job_id:
            return None

        jobs = await self.api.query(_CORE_GET_JOBS, params=[[["id", "=", job_id]]])
        if jobs is None:
            # Transient API error: keep tracking, retry on the next poll.
            return None
        job = jobs[0] if jobs and isinstance(jobs[0], dict) else None
        # The entity's install loop and the coordinator poll can query the
        # same job concurrently, and a poll may replace the app dict meanwhile:
        # only the pass that still finds the job tracked records its end, so
        # a failure is logged once.
        vals = self.ds.get("app", {}).get(uid)
        if not vals or vals.get("update_jobid") != job_id:
            return job
        if job is None:
            _LOGGER.warning(
                "Upgrade job %s for app %s no longer exists on %s; stopped tracking",
                job_id,
                uid,
                self.host,
            )
            self._reset_app_update_job(vals, state="unknown")
            return None

        self._record_app_update_job(uid, vals, job)
        return job

    def _record_app_update_job(
        self, uid: str, vals: dict[str, Any], job: dict[str, Any]
    ) -> None:
        """Store a polled upgrade job's progress; stop tracking once it ended."""
        state = str(job.get("state") or "unknown")
        progress = job.get("progress") or {}
        vals["update_state"] = state
        vals["update_progress"] = int(progress.get("percent") or 0)
        vals["update_description"] = str(progress.get("description") or "")

        if state in APP_UPDATE_JOB_ACTIVE_STATES:
            return
        if state != "SUCCESS":
            _LOGGER.error(
                "Upgrade job %s for app %s on %s finished with state %s: %s",
                vals["update_jobid"],
                uid,
                self.host,
                state,
                job.get("error") or "no error message",
            )
        self._reset_app_update_job(vals, state=state)

    @staticmethod
    def _reset_app_update_job(vals: dict[str, Any], *, state: str) -> None:
        """Stop tracking an app upgrade job.

        Only the job id is cleared; the final state, progress and description
        stay visible in the app data for troubleshooting until the next
        upgrade starts, and ``update_ended_jobid`` names the job they belong to.
        """
        vals["update_ended_jobid"] = vals["update_jobid"]
        vals["update_jobid"] = 0
        vals["update_state"] = state

    # ---------------------------
    #   app stats subscription helpers
    # ---------------------------
    # Subscription lifecycle:
    #   UNSUBSCRIBED: _app_stats_sub_id is None.
    #   SUBSCRIBED:   _app_stats_sub_id and _app_stats_event_name are set together.
    #   stop_app_stats clears both, unconditionally.
    #   get_app_stats re-enters start_app_stats when is_subscribed returns False.
    def _set_app_stats_subscription(
        self, sub_id: str | None, event_name: str | None
    ) -> None:
        """Atomically set the app.stats subscription metadata."""
        self._app_stats_sub_id = sub_id
        self._app_stats_event_name = event_name

    def _clear_app_stats_subscription(self) -> None:
        """Clear the app.stats subscription metadata."""
        self._app_stats_sub_id = None
        self._app_stats_event_name = None

    def _get_app_identifier(self, app: dict[str, Any]) -> str | None:
        """Return the canonical app identifier used for stats and group membership.

        Prefers ``name``, falls back to ``app_name`` for legacy payloads.
        """
        name = app.get("name")
        if isinstance(name, str) and name:
            return name
        app_name = app.get("app_name")
        return app_name if isinstance(app_name, str) and app_name else None

    # ---------------------------
    #   start_app_stats
    # ---------------------------
    async def start_app_stats(self) -> None:
        """Initialize the app.stats subscription."""
        if not self._is_group_monitored(MONITOR_GROUP_CONTAINERS):
            _LOGGER.debug("start_app_stats: containers group not monitored, skipping")
            await self._stop_app_stats_if_active()
            self.ds["app_stats"] = {}
            return

        if not self.api.connected():
            _LOGGER.debug("start_app_stats: API not connected, skipping")
            return

        event_name = self._resolve_app_stats_event_name()
        await self._maybe_teardown_changed_app_stats_subscription(event_name)
        await self._maybe_clear_inactive_app_stats_subscription()

        if not self._app_stats_sub_id:
            _LOGGER.debug(
                "start_app_stats: no active subscription, subscribing to %s",
                event_name,
            )
            await self._subscribe_to_app_stats(event_name)
        else:
            _LOGGER.debug(
                "start_app_stats: subscription already active (%s)",
                self._app_stats_sub_id,
            )

    async def _stop_app_stats_if_active(self) -> None:
        """Stop app.stats subscription only if one is currently active."""
        if self._app_stats_sub_id:
            await self.stop_app_stats(force=True)

    def _resolve_app_stats_event_name(self) -> str:
        """Compute the app.stats event name from the current poll interval."""
        try:
            poll = int(
                getattr(self.config_entry, "options", {}).get(
                    CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL
                )
            )
        except (ValueError, TypeError):
            poll = DEFAULT_POLL_INTERVAL
        interval = max(poll, 2)
        return f'app.stats:{{"interval": {interval}}}'

    async def _maybe_teardown_changed_app_stats_subscription(
        self, event_name: str
    ) -> None:
        """Tear down the existing subscription if the event definition changed."""
        if self._app_stats_event_name and self._app_stats_event_name != event_name:
            await self.stop_app_stats(force=True)

    async def _maybe_clear_inactive_app_stats_subscription(self) -> None:
        """Clear local subscription state if the existing sub is no longer active."""
        if self._app_stats_sub_id and not await self.api.is_subscribed(
            self._app_stats_sub_id
        ):
            self._clear_app_stats_subscription()

    async def _subscribe_to_app_stats(self, event_name: str) -> None:
        """Attempt to establish a new app.stats subscription."""
        try:
            sub_id, queue = await self.api.subscribe_events(event_name)
            if sub_id and queue is not None:
                self._set_app_stats_subscription(sub_id, event_name)
                self._app_stats_subscribe_error = None
                _LOGGER.debug("TrueNAS app.stats subscription established: %s", sub_id)
            else:
                self._app_stats_subscribe_error = "no sub_id/queue returned"
                _LOGGER.debug(
                    "TrueNAS app.stats subscription failed: no sub_id/queue returned"
                )
        except Exception as err:
            # get_app_stats() now raises UpdateFailed when self._app_stats_
            # sub_id is still unset after this returns, which _run_job logs
            # as one ERROR-with-traceback per failing transition (deduped).
            # Logging the underlying exception at ERROR here too, on every
            # single attempt (this method isn't itself routed through
            # _run_job), would double that traceback for one failure event
            # -- kept at DEBUG so a poll-by-poll trace is still available with
            # debug logging enabled. The actual root cause isn't lost though:
            # stashed here so get_app_stats() can fold it into the
            # UpdateFailed it raises (and chain it as the traceback's cause)
            # instead of that ERROR-level line reading as an unexplained
            # generic failure.
            self._app_stats_subscribe_error = err
            _LOGGER.debug(
                "Failed to establish app.stats subscription: %s", err, exc_info=err
            )

    # ---------------------------
    #   get_app_stats
    # ---------------------------
    async def get_app_stats(self) -> None:
        """Process buffered app.stats events and update state."""
        if not self._is_group_monitored(MONITOR_GROUP_CONTAINERS):
            _LOGGER.debug(
                "get_app_stats: containers group not monitored, clearing app_stats"
            )
            if self._app_stats_sub_id:
                await self.stop_app_stats(force=True)
            self.ds["app_stats"] = {}
            # Containers group unmonitored; tear down and clear state.
            return

        if not self.api.connected():
            # Cannot fetch events while disconnected; skip this poll cycle.
            return

        if not self.ds.get("app"):
            # No apps to collect stats for -- nothing a failed resubscribe
            # below could mark unavailable (app_stats entities are created
            # per app uid), so skip the subscription dance entirely and just
            # prune any leftover entries instead of raising over a
            # persistently-failing resubscribe attempt that has no
            # user-visible effect here. Accepted ambiguity: an empty
            # ds["app"] here means either "TrueNAS genuinely has zero apps"
            # or "get_app() itself hasn't succeeded yet" -- the latter is
            # already tracked separately via is_data_path_failing("app"),
            # and no app_stats entities exist in either case, so there is
            # nothing this method could additionally mark unavailable.
            self._prune_stale_app_stats(set())
            return

        sub_id = await self._ensure_app_stats_subscription()
        if sub_id is None:
            return

        messages = await self._read_app_stats_events(sub_id)
        if messages is None:
            return
        self._process_app_stats_messages(messages)

        current_app_names = self._collect_current_app_names()
        self._prune_stale_app_stats(current_app_names)

    async def _ensure_app_stats_subscription(self) -> str | None:
        """Ensure the app.stats subscription is active, resubscribing if needed.

        Returns the subscription id once it's confirmed active, or None if
        get_app_stats() should silently skip this poll cycle (the connection
        dropped during resubscribe -- already surfaced by the poll's other
        jobs via their own connected() guards, so raising here too would
        misattribute the actual root cause).

        Raises UpdateFailed on a genuine, non-connection resubscribe failure
        so is_data_path_failing("app_stats") can mark the app_stats entities
        unavailable instead of serving a frozen last-good snapshot forever.
        """
        if self._app_stats_sub_id and await self.api.is_subscribed(
            self._app_stats_sub_id
        ):
            return self._app_stats_sub_id

        _LOGGER.debug(
            "get_app_stats: no active subscription, re-entering start_app_stats"
        )
        # Existing sub missing or inactive; re-enters start_app_stats.
        await self.start_app_stats()
        if self._app_stats_sub_id:
            return self._app_stats_sub_id
        if not self.api.connected():
            return None
        # start_app_stats()/_subscribe_to_app_stats() only log internally and
        # never raise, so this is the one place a failed resubscribe attempt
        # becomes visible. Folds in the stashed root cause (an exception
        # object chains as the traceback's cause; a plain reason string,
        # e.g. "no sub_id/queue returned", is just appended) so the one
        # ERROR line _run_job logs for this isn't a generic, unexplained
        # failure.
        cause = self._app_stats_subscribe_error
        raise UpdateFailed(
            f"Could not establish the app.stats subscription with"
            f" TrueNAS ({self.host}): {cause}"
        ) from (cause if isinstance(cause, BaseException) else None)

    async def _read_app_stats_events(self, sub_id: str) -> list[dict[str, Any]] | None:
        """Read buffered app.stats events, or None on a connection-attributed failure.

        "Connection-attributed" covers both this call's own initial reconnect
        attempt failing and a connection exception/drop during the read
        itself.

        Raises UpdateFailed on a genuine read failure so
        is_data_path_failing("app_stats") can mark the app_stats entities
        unavailable instead of serving a frozen last-good snapshot forever.
        """
        messages, error, is_connection_error = await self.api.get_subscription_events(
            sub_id
        )
        if not error:
            return messages
        if is_connection_error:
            # Same "misattributed root cause" case as
            # _ensure_app_stats_subscription()'s resubscribe branch: a
            # connection drop during this call's own
            # connect attempt/read is already surfaced by the poll's other
            # jobs via their own connected() guards. is_connection_error is
            # call-local (decided by get_subscription_events() itself, not
            # re-derived here from self.api.connected() -- that shared state
            # can be flipped by another caller of this API instance (e.g. an
            # entity action) for reasons that
            # have nothing to do with THIS call's own error, which would
            # misclassify an unrelated application-level failure, e.g. a
            # permission error, as a connection issue and silently drop it).
            return None
        # get_subscription_events() returns [] on both "no new events" and
        # "the read itself failed"; its own returned error is what lets a
        # genuine failure surface here instead of being read as a routine
        # empty poll.
        raise UpdateFailed(
            f"Failed to read app.stats subscription events from TrueNAS"
            f" ({self.host}): {error}"
        )

    def _process_app_stats_messages(self, messages: list[dict[str, Any]]) -> None:
        """Append/update app_stats entries from buffered WebSocket messages."""
        _LOGGER.debug("Processing %d app.stats messages", len(messages))
        for msg in messages:
            params = _unwrap_app_stats_message(msg)
            if params is None:
                _LOGGER.debug(
                    "Skipping app.stats message with no unwrappable fields: %s",
                    _summarize_payload(msg),
                )
                continue
            fields_list = params.get("fields", [])
            if not isinstance(fields_list, list):
                _LOGGER.debug(
                    "Skipping app.stats message with non-list fields: %s",
                    _summarize_payload(msg),
                )
                continue
            for app in fields_list:
                self._upsert_app_stats_entry(app)

    @staticmethod
    def _coerce_float(value: Any) -> float | None:
        """Defensively coerce a value to float, returning None on invalid/missing."""
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _upsert_app_stats_entry(self, app: object) -> None:
        """Validate and store one app.stats entry."""
        if not isinstance(app, dict):
            _LOGGER.debug(
                "Skipping non-dict app.stats entry: %s", _summarize_payload(app)
            )
            return
        app_name = self._get_app_identifier(app)
        if not isinstance(app_name, str) or not app_name:
            _LOGGER.debug(
                "Skipping app.stats entry with missing/invalid app_name: %s",
                _summarize_payload(app),
            )
            return

        blkio_raw = app.get("blkio")
        if isinstance(blkio_raw, dict):
            blkio_read = self._coerce_float(blkio_raw.get("read"))
            blkio_write = self._coerce_float(blkio_raw.get("write"))
        else:
            blkio_read = blkio_write = None

        networks = self._filter_app_networks(app.get("networks", []))
        if not networks:
            networks = self._stale_app_networks(app_name)

        cpu_usage = self._coerce_float(app.get("cpu_usage"))
        memory = self._coerce_float(app.get("memory"))

        self.ds["app_stats"][app_name] = {
            "app_name": app_name,
            "cpu_usage": cpu_usage,
            "memory": memory,
            "blkio_read": blkio_read,
            "blkio_write": blkio_write,
            "networks": networks,
        }

    @staticmethod
    def _filter_app_networks(networks: Any) -> list[dict[str, Any]]:
        """Return only well-formed network entries (dicts with an interface_name)."""
        if not isinstance(networks, list):
            return []
        return [
            net
            for net in networks
            if isinstance(net, dict) and bool(net.get("interface_name"))
        ]

    def _stale_app_networks(self, app_name: str) -> list[dict[str, Any]]:
        """Return the app's last known interfaces as stale stubs.

        A stopped app reports no networks in ``app.stats``. Dropping the
        interfaces would make the orphan cleanup delete the per-interface
        sensors from the entity registry on every stop (and re-create them on
        start, losing history and customisations). Instead the interfaces are
        kept with ``None`` values and ``stale=True`` so the sensors survive and
        merely become unavailable until the app reports live traffic again.
        """
        previous = self._filter_app_networks(
            self.ds.get("app_stats", {}).get(app_name, {}).get("networks")
        )
        return [
            {
                "interface_name": net["interface_name"],
                "rx_bytes": None,
                "tx_bytes": None,
                "stale": True,
            }
            for net in previous
        ]

    def _collect_current_app_names(self) -> set[str]:
        """App names currently present in the app data."""
        current_app_names: set[str] = set()
        for vals in self.ds["app"].values():
            if isinstance(vals, dict):
                name = self._get_app_identifier(vals)
                if isinstance(name, str) and name:
                    current_app_names.add(name)
        return current_app_names

    def get_known_app_names(self) -> set[str]:
        """Return currently-known app names, or empty if containers aren't monitored.

        Sourced from ``ds["app"]`` (populated synchronously every poll via
        ``get_app()``) rather than ``ds["app_stats"]``, which needs TrueNAS's
        mandatory post-(re)subscribe warm-up wait before its first event (see
        ``start_app_stats``). Used by sensor.py's ``_discover_app_stats`` to
        create the standard (non-network) app_stats sensors immediately
        instead of waiting out that gap, so ``TrueNASAppStatsSensor``'s
        restore-on-restart fallback has an entity to attach to during it.
        Explicitly re-checks ``MONITOR_GROUP_CONTAINERS`` here rather than
        relying on ``ds["app_stats"]`` being empty for a disabled group --
        unlike ``ds["app_stats"]``, ``ds["app"]`` is never gated on that
        option (see ``get_app``), so skipping this check would leak app_stats
        sensors for a group the user explicitly disabled.
        """
        if not self._is_group_monitored(MONITOR_GROUP_CONTAINERS):
            return set()
        return self._collect_current_app_names()

    def _prune_stale_app_stats(self, current_app_names: set[str]) -> None:
        """Remove cached app_stats entries whose app no longer exists."""
        if stale := [
            name for name in self.ds["app_stats"] if name not in current_app_names
        ]:
            _LOGGER.debug("Pruning stale app_stats entries: %s", stale)
            for app_name in stale:
                del self.ds["app_stats"][app_name]

    # ---------------------------
    #   stop_app_stats
    # ---------------------------
    # force=True by default so local subscription metadata is always cleared
    # on unload, even when the API is disconnected.
    async def stop_app_stats(self, force: bool = True) -> None:
        """Stop the app.stats subscription on unload."""
        if self._app_stats_sub_id and self.api.connected():
            try:
                await self.api.unsubscribe_events(self._app_stats_sub_id)
            except Exception as exc:
                _LOGGER.debug(
                    "TrueNAS failed to unsubscribe app.stats %s (%s)",
                    self._app_stats_sub_id,
                    exc,
                )
            self._app_stats_sub_id = None
            self._app_stats_event_name = None
        elif force:
            # Metadata is cleared unconditionally so the coordinator does not
            # believe it is still subscribed after a disconnect/reconnect cycle.
            self._app_stats_sub_id = None
            self._app_stats_event_name = None

    # ---------------------------
    #   get_cronjob
    # ---------------------------
    async def get_cronjob(self) -> None:
        """Get cronjobs via the aiotruenas domain layer.

        ``TrueNASState.get_cronjob()`` already derives ``display_name``; the
        "skip disabled" filter stays here since it is an HA options-flow
        behavior, not TrueNAS normalization.
        """
        if not self._is_group_monitored(MONITOR_GROUP_CRONJOBS):
            self.ds["cronjob"] = {}
            return
        cronjobs = _as_str_keyed(await self.state.get_cronjob())

        behaviors = self.config_entry.options.get(CONF_BEHAVIORS)
        if behaviors is not None:
            skip_disabled = BEHAVIOR_SKIP_DISABLED_CRONJOBS in behaviors
        else:
            skip_disabled = self.config_entry.options.get(
                "cronjob_skip_disabled",
                self.config_entry.data.get("cronjob_skip_disabled", True),
            )

        self.ds["cronjob"] = {
            uid: vals
            for uid, vals in cronjobs.items()
            if not skip_disabled or vals.get("enabled", True)
        }
