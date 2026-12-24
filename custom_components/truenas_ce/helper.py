"""Helper functions."""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.const import UnitOfInformation
from homeassistant.exceptions import HomeAssistantError
from homeassistant.loader import IntegrationNotFound, async_get_integration
from yarl import URL

from .api import SECRET_SCRUB_FILTER
from .const import (
    DOMAIN,
    LEGACY_DOMAIN,
    SCAN_FUNCTION_RESILVER,
    SCAN_FUNCTION_SCRUB,
    SCRUB_STATE_CANCELED,
    SCRUB_STATE_FINISHED,
    SCRUB_STATE_PAUSED,
    SCRUB_STATE_SCANNING,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import TrueNASCoordinator

_LOGGER = logging.getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)

# Strip a leading URL scheme (e.g. "https://" or "http://") from the host.
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
# Everything from the first path/query/fragment delimiter is not part of host.
_HOST_TAIL_RE = re.compile(r"[/?#]")


# ---------------------------
#   async_legacy_code_installed
# ---------------------------
async def async_legacy_code_installed(hass: HomeAssistant) -> bool:
    """Whether the old ``truenas`` integration's files are still installed.

    Uninstalling it in HACS deletes only ``custom_components/truenas/``; the
    disabled legacy config entry stays behind, and Home Assistant then logs
    "Unable to get manifest for integration truenas" (#201). Without the files a
    rollback cannot work either: the re-enabled entry would never load.

    Lives here so both ``coordinator`` and ``migration`` can use it without an
    import cycle (``migration`` -> ``entity`` -> ``coordinator``).
    """
    try:
        integration = await async_get_integration(hass, LEGACY_DOMAIN)
    except IntegrationNotFound:
        _LOGGER.debug("The old '%s' integration is not installed", LEGACY_DOMAIN)
        return False
    # The loader caches what it resolved, so an uninstall in HACS still
    # resolves until the next restart: confirm the files are really there.
    manifest = integration.file_path / "manifest.json"
    if not await hass.async_add_executor_job(manifest.is_file):
        _LOGGER.debug(
            "The old '%s' integration was removed since startup", LEGACY_DOMAIN
        )
        return False
    return True


# ---------------------------
#   async_legacy_integration_resolvable
# ---------------------------
async def async_legacy_integration_resolvable(hass: HomeAssistant) -> bool:
    """Whether Home Assistant's loader still resolves the old integration.

    The loader caches custom integrations from startup, so one uninstalled in
    HACS since then still resolves until a restart. Removing its config entry
    before that fails inside Home Assistant: it imports the deleted module.
    """
    try:
        await async_get_integration(hass, LEGACY_DOMAIN)
    except IntegrationNotFound:
        return False
    return True


# ---------------------------
#   sanitize_host
# ---------------------------
def sanitize_host(host: str) -> str:
    """Normalize user input to the bare hostname/IP[:port] the API expects.

    Users frequently paste a full URL (for example
    ``https://nas.example.com/ui?tab=1``). The API layer requires a bare host,
    so strip any scheme as well as a trailing path, query or fragment here
    instead of erroring out, so the value just works. Hostnames (and DNS in
    general) are case-insensitive, so the result is also lowercased -- this
    keeps ``NAS.local`` and ``nas.local`` from being treated as two different
    hosts by the exact-string duplicate/rediscovery matching elsewhere.

    Lives here (rather than in ``config_flow``) so both ``config_flow`` and
    ``migration`` can depend on it without either importing the other.

    A bare IPv6 literal is bracketed (e.g. "::1" -> "[::1]") so it combines
    unambiguously with a scheme/port into a valid WebSocket URL.
    """
    host = host.strip()
    host = _SCHEME_RE.sub("", host)  # drop a leading scheme
    host = _HOST_TAIL_RE.split(host, maxsplit=1)[0]  # drop path/query/fragment
    host = host.strip().lower()
    return _bracket_ipv6(host)


# ---------------------------
#   configuration_url
# ---------------------------
def configuration_url(host: str, scheme: str) -> str | None:
    """Return the web interface URL for a stored host, or None if it has none.

    The device registry raises ``ValueError`` for a URL yarl cannot parse (a
    bare IPv6 address kept in an entry from before ``sanitize_host`` bracketed
    it, a port that is not a number) and for one without a host. It accepts an
    IPv6 zone ID (``https://[fe80::1%eth0]``), which no browser opens. In every
    such case no link is better than a failing device or a dead one; ``None``
    clears a URL stored earlier. URL userinfo (``user:pass@``, which
    ``sanitize_host`` keeps) is refused too, so a credential never lands in
    the registry.

    ``host`` goes through ``sanitize_host`` again (idempotent): an entry saved
    before it existed may still hold a scheme, a path, capitals or a bare IPv6
    address. A port in ``host`` is kept.
    """
    try:
        url = URL(f"{scheme}://{sanitize_host(host)}")
    except ValueError:
        _LOGGER.debug("The configured host has no web interface URL: not a valid URL")
        return None
    if not url.host or "%" in url.host or url.user is not None:
        # The reason only: the host may carry credentials.
        _LOGGER.debug(
            "The configured host has no web interface URL: no host, IPv6 zone ID"
            " or credentials in it"
        )
        return None
    return str(url)


def _bracket_ipv6(host: str) -> str:
    """Bracket ``host`` if it is a bare (unbracketed) IPv6 literal."""
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return host
    return f"[{host}]"


# Data-size display tiers as (threshold_in_bytes, unit, precision). The first
# tier whose threshold the value reaches is used; a precision of ``None`` keeps
# the entity description's own precision. Index _BASE_TIER_INDEX (GiB/GB) is the
# base tier used for zero/unknown values. Binary tiers scale by 1024, decimal
# tiers by 1000.
_BINARY_TIERS = (
    (1024**5, UnitOfInformation.PEBIBYTES, 2),
    (1024**4, UnitOfInformation.TEBIBYTES, 2),
    (1024**3, UnitOfInformation.GIBIBYTES, None),
    (0, UnitOfInformation.MEBIBYTES, None),
)
_DECIMAL_TIERS = (
    (1000**5, UnitOfInformation.PETABYTES, 2),
    (1000**4, UnitOfInformation.TERABYTES, 2),
    (1000**3, UnitOfInformation.GIGABYTES, None),
    (0, UnitOfInformation.MEGABYTES, None),
)
_BASE_TIER_INDEX = 2  # GiB / GB

# Suggested units that opt a DATA_SIZE description into the GB/GiB scaling
# behavior of scaled_data_unit(), shared by sensor.py (runtime entity setup)
# and __init__.py (entity-registry unit migration) so both stay in sync.
GB_SCALED_UNITS = (UnitOfInformation.GIGABYTES, UnitOfInformation.GIBIBYTES)


# ---------------------------
#   scaled_data_unit
# ---------------------------
def scaled_data_unit(value: object, binary: bool) -> tuple[str, int | None]:
    """Pick a data-size display unit (and precision) by magnitude and base.

    Scales the displayed unit to the value relative to the configured base
    (binary GiB or decimal GB): >= 1 TiB/TB -> TiB/TB, >= 1 PiB/PB -> PiB/PB,
    and < 1 GiB/GB -> MiB/MB. A precision of ``None`` keeps the description's
    own precision.
    """
    tiers = _BINARY_TIERS if binary else _DECIMAL_TIERS
    if not isinstance(value, (int, float)) or value <= 0:
        return tiers[_BASE_TIER_INDEX][1], None

    for threshold, unit, precision in tiers:
        if value >= threshold:
            return unit, precision

    return tiers[_BASE_TIER_INDEX][1], None


# ---------------------------
#   pool_scrub_state
# ---------------------------
def pool_scrub_state(pool: Mapping[str, Any]) -> str | None:
    """Return a pool's scrub state, reporting a paused scrub as PAUSED.

    TrueNAS keeps ``scan.state`` at SCANNING while a scrub is paused and only
    sets ``scan.pause`` (aiotruenas: ``scrub_pause``), so running and paused
    are told apart here.
    """
    state = pool.get("scrub_state")
    if not isinstance(state, str):
        return None
    if state == SCRUB_STATE_SCANNING and pool.get("scrub_pause"):
        return SCRUB_STATE_PAUSED
    return state


# Scan states whose scan.percentage is meaningful as shown.
_SCAN_PROGRESS_STATES = (
    SCRUB_STATE_SCANNING,
    SCRUB_STATE_PAUSED,
    SCRUB_STATE_CANCELED,
)


# ---------------------------
#   pool_scrub_progress
# ---------------------------
def pool_scrub_progress(pool: Mapping[str, Any]) -> float | None:
    """Return a pool's scrub progress in percent, rounded to one decimal."""
    return _pool_scan_progress(pool, SCAN_FUNCTION_SCRUB)


def pool_resilver_progress(pool: Mapping[str, Any]) -> float | None:
    """Return a pool's resilver progress in percent, rounded to one decimal."""
    return _pool_scan_progress(pool, SCAN_FUNCTION_RESILVER)


def pool_scan_remaining_time(pool: Mapping[str, Any], scan_function: str) -> int | None:
    """Return the estimated remaining seconds for the requested active scan."""
    if pool.get("scan_function") != scan_function:
        return None
    if pool_scrub_state(pool) != SCRUB_STATE_SCANNING:
        return None
    seconds = pool.get("scrub_secs_left")
    # aiotruenas defaults a missing scan.total_secs_left to zero.
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
        return None
    return seconds


def _pool_scan_progress(pool: Mapping[str, Any], scan_function: str) -> float | None:
    """Read progress for the requested scan type from the shared scan fields."""
    if pool.get("scan_function") != scan_function:
        return None
    # aiotruenas uses scrub_* for scan fields regardless of scan.function.
    state = pool_scrub_state(pool)
    if state == SCRUB_STATE_FINISHED:
        # TrueNAS can leave scan.percentage just below 100 after completion.
        return 100.0
    if state not in _SCAN_PROGRESS_STATES:
        return None
    percentage = pool.get("scrub_percentage")
    if isinstance(percentage, bool) or not isinstance(percentage, (int, float)):
        return None
    return round(float(percentage), 1)


# ---------------------------
#   alert_action
# ---------------------------
async def alert_action(coordinator: TrueNASCoordinator, uuid: str, action: str) -> None:
    """Execute alert dismiss/restore action (shared helper)."""
    await coordinator.api.query(f"alert.{action}", [uuid])
    if coordinator.api.error:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="alert_action_failed",
            translation_placeholders={
                "action": action,
                "uuid": uuid,
                "host": coordinator.host,
                "error": str(coordinator.api.error),
            },
        )
    await coordinator.async_refresh()
