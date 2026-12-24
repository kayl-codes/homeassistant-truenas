"""Unit tests for entity.py: module helpers and TrueNASEntity base behavior."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _fakes import make_config_entry, make_coordinator
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from custom_components.truenas_ce.binary_sensor_types import (
    DEVICE_ATTRIBUTES_POOL as BINARY_SENSOR_POOL_ATTRIBUTES,
)
from custom_components.truenas_ce.const import CONF_SYSTEM_ID, DOMAIN
from custom_components.truenas_ce.entity import (
    _SCRUB_ATTRIBUTES,
    TrueNASEntity,
    TrueNASEntityDescription,
    _append_if_new,
    _collect_new_entities,
    _composite_id_pairs,
    _extract_composite_ref,
    _find_entry_device,
    _get_composite_container,
    _is_shared_device,
    _is_uid_excluded,
    _legacy_format_unique_id,
    _lowercased_unique_id,
    _new_referenced_entities,
    _referenced_id_pairs,
    _skip_keyless_description,
    entry_accepts_entities,
    format_device_identifier,
    format_unique_id,
    register_system_device,
    remove_entities_added_during_unload,
    resolve_entry_identity,
    shorten_free_text_name,
)
from custom_components.truenas_ce.sensor_types import (
    DEVICE_ATTRIBUTES_POOL as SENSOR_POOL_ATTRIBUTES,
)
from custom_components.truenas_ce.sensor_types import TrueNASSensorEntityDescription

_STATIC_DESC = TrueNASEntityDescription(
    key="uptime", name="Uptime", data_path="system_info"
)
_REF_DESC = TrueNASSensorEntityDescription(
    key="disk_temp",
    name="Temperature",
    data_path="disk",
    data_reference="guid",
    func="TrueNASEntity",
)


# ---------------------------
#   format_unique_id / format_device_identifier
# ---------------------------
def test_format_unique_id_without_reference() -> None:
    assert format_unique_id("TrueNAS", "system_uptime") == "truenas-system_uptime"


def test_format_unique_id_preserves_reference_case() -> None:
    """Only ``identity`` is lowercased -- the reference keeps its own case."""
    result = format_unique_id("TrueNAS", "disk_temp", "Disk One!")
    assert result == "truenas-disk_temp-Disk One!"


def test_format_unique_id_distinguishes_slash_and_dash_variants() -> None:
    """Distinct dataset references must not collapse to the same unique id."""
    assert format_unique_id("TrueNAS", "dataset", "tank/a-b") != format_unique_id(
        "TrueNAS", "dataset", "tank/a_b"
    )


def test_format_unique_id_distinguishes_case_variants() -> None:
    """Case-sensitive dataset references must not collapse to the same unique id."""
    assert format_unique_id("TrueNAS", "dataset", "tank/Data") != format_unique_id(
        "TrueNAS", "dataset", "tank/data"
    )


def test_format_device_identifier() -> None:
    assert format_device_identifier("TrueNAS") == "TrueNAS"


# ---------------------------
#   _legacy_format_unique_id / _referenced_id_pairs / _composite_id_pairs
# ---------------------------
def test_legacy_format_unique_id_matches_pre_fix_slugify_behavior() -> None:
    assert (
        _legacy_format_unique_id("TrueNAS", "disk_temp", "Disk One!")
        == "truenas-disk_temp-disk_one"
    )


def test_lowercased_unique_id_matches_pre_case_fix_behavior() -> None:
    assert (
        _lowercased_unique_id("TrueNAS", "disk_temp", "Disk One!")
        == "truenas-disk_temp-disk one!"
    )


def test_referenced_id_pairs_only_flags_lossy_references() -> None:
    """Only references that actually differ under slugify vs. lower() need a rename."""
    data = {
        "a": {"guid": "tank/a-b"},
        "b": {"guid": "eth0"},
    }
    pairs = _referenced_id_pairs("TrueNAS", _REF_DESC, data)
    old_new = dict(pairs)
    assert old_new[_legacy_format_unique_id("TrueNAS", "disk_temp", "tank/a-b")] == (
        format_unique_id("TrueNAS", "disk_temp", "tank/a-b")
    )
    assert old_new[_legacy_format_unique_id("TrueNAS", "disk_temp", "eth0")] == (
        format_unique_id("TrueNAS", "disk_temp", "eth0")
    )
    # "eth0" is unaffected by the fix, so its old and new ids are identical.
    assert old_new[
        _legacy_format_unique_id("TrueNAS", "disk_temp", "eth0")
    ] == _legacy_format_unique_id("TrueNAS", "disk_temp", "eth0")


def test_referenced_id_pairs_accepts_alternate_legacy_formatter() -> None:
    """A different ``legacy_formatter`` (e.g. the lowercase-only era) is honored."""
    data = {"a": {"guid": "tank/Data"}}
    pairs = _referenced_id_pairs(
        "TrueNAS", _REF_DESC, data, legacy_formatter=_lowercased_unique_id
    )
    assert pairs == {
        (
            _lowercased_unique_id("TrueNAS", "disk_temp", "tank/Data"),
            format_unique_id("TrueNAS", "disk_temp", "tank/Data"),
        )
    }


def test_composite_id_pairs_covers_nested_network_references() -> None:
    desc = TrueNASSensorEntityDescription(
        key="net_rx",
        name="RX",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_composite_references=("networks", "interface_name"),
    )
    data = {"immich-server": {"networks": [{"interface_name": "eth0"}]}}
    pairs = _composite_id_pairs("TrueNAS", desc, data)
    assert pairs == {
        (
            _legacy_format_unique_id("TrueNAS", "net_rx", "immich-server::eth0"),
            format_unique_id("TrueNAS", "net_rx", "immich-server::eth0"),
        )
    }


# ---------------------------
#   _get_composite_container / _extract_composite_ref
# ---------------------------
def test_get_composite_container_non_dict_vals_returns_none() -> None:
    assert _get_composite_container("not-a-dict", "networks") is None


def test_extract_composite_ref_non_dict_item_returns_none() -> None:
    assert (
        _extract_composite_ref(
            "not-a-dict", _REF_DESC, honor_exclude=True, leaf_key="x"
        )
        is None
    )


def test_extract_composite_ref_excluded_item_returns_none() -> None:
    desc = TrueNASSensorEntityDescription(
        key="net_rx",
        name="RX",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_composite_references=("networks", "interface_name"),
        data_exclude=("link_state", "DOWN"),
    )
    item = {"interface_name": "eth0", "link_state": "DOWN"}
    ref = _extract_composite_ref(
        item, desc, honor_exclude=True, leaf_key="interface_name"
    )
    assert ref is None


def test_extract_composite_ref_honor_exclude_false_ignores_exclude() -> None:
    desc = TrueNASSensorEntityDescription(
        key="net_rx",
        name="RX",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_composite_references=("networks", "interface_name"),
        data_exclude=("link_state", "DOWN"),
    )
    item = {"interface_name": "eth0", "link_state": "DOWN"}
    ref = _extract_composite_ref(
        item, desc, honor_exclude=False, leaf_key="interface_name"
    )
    assert ref == "eth0"


# ---------------------------
#   _skip_keyless_description
# ---------------------------
_NO_SYSTEM_DATA = SimpleNamespace(system_data=None)


def test_skip_keyless_description_true_when_attribute_missing() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k", name="N", data_path="p", data_attribute="value"
    )
    assert _skip_keyless_description(_NO_SYSTEM_DATA, desc, {}) is True


def test_skip_keyless_description_false_when_attribute_present() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k", name="N", data_path="p", data_attribute="value"
    )
    assert _skip_keyless_description(_NO_SYSTEM_DATA, desc, {"value": 42}) is False


def test_skip_keyless_description_no_attribute_at_all() -> None:
    assert _skip_keyless_description(_NO_SYSTEM_DATA, _STATIC_DESC, {}) is False


@pytest.mark.parametrize(("value", "skipped"), [(None, True), (0, False)])
def test_skip_keyless_description_asks_value_fn_of_the_system_data(
    value: object, skipped: bool
) -> None:
    """A system sensor exists once its value_fn returns a value (0 counts),
    whatever ds holds."""
    system_data = object()
    calls: list[tuple[object, object]] = []

    def value_fn(data: object, uid: object) -> object:
        calls.append((data, uid))
        return value

    desc = TrueNASSensorEntityDescription(
        key="k", name="N", data_path="p", data_attribute="value", value_fn=value_fn
    )
    coordinator = SimpleNamespace(system_data=system_data)

    assert _skip_keyless_description(coordinator, desc, {"value": 42}) is skipped
    assert calls == [(system_data, None)]


# ---------------------------
#   _is_uid_excluded
# ---------------------------
def test_is_uid_excluded_no_data_exclude_configured() -> None:
    assert _is_uid_excluded(_REF_DESC, {"link_state": "DOWN"}) is False


def test_is_uid_excluded_matches() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k", name="N", data_path="p", data_exclude=("link_state", "DOWN")
    )
    assert _is_uid_excluded(desc, {"link_state": "DOWN"}) is True


def test_is_uid_excluded_non_dict_vals() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k", name="N", data_path="p", data_exclude=("link_state", "DOWN")
    )
    assert _is_uid_excluded(desc, "not-a-dict") is False


# ---------------------------
#   _new_referenced_entities / _collect_new_entities / _append_if_new
# ---------------------------
def _dispatcher() -> dict[str, type[TrueNASEntity]]:
    return {"TrueNASEntity": TrueNASEntity}


def test_new_referenced_entities_creates_one_per_uid() -> None:
    coordinator = make_coordinator(
        data={"disk": {"d1": {"guid": "g1"}, "d2": {"guid": "g2"}}}
    )
    entities = _new_referenced_entities(
        coordinator, _REF_DESC, coordinator.data["disk"], _dispatcher(), set()
    )
    assert {e._uid for e in entities} == {"d1", "d2"}


def test_new_referenced_entities_honors_exclude_behavior() -> None:
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        data_exclude=("down", True),
        func="TrueNASEntity",
    )
    coordinator = make_coordinator(
        data={
            "disk": {
                "d1": {"guid": "g1", "down": True},
                "d2": {"guid": "g2", "down": False},
            }
        }
    )
    coordinator.config_entry.options = {"behaviors": ["remove_inactive_nic"]}
    entities = _new_referenced_entities(
        coordinator, desc, coordinator.data["disk"], _dispatcher(), set()
    )
    assert {e._uid for e in entities} == {"d2"}


def test_collect_new_entities_skips_missing_data_path() -> None:
    desc = TrueNASSensorEntityDescription(key="k", name="N", data_path="nonexistent")
    coordinator = make_coordinator(data={})
    result = _collect_new_entities(coordinator, [desc], _dispatcher(), set())
    assert not result


def test_collect_new_entities_skips_non_dict_data_path_payload() -> None:
    desc = TrueNASSensorEntityDescription(
        key="uptime",
        name="Uptime",
        data_path="system_info",
        data_attribute="hostname",
        func="TrueNASEntity",
    )
    coordinator = make_coordinator(data={"system_info": "not-a-dict"})
    result = _collect_new_entities(coordinator, [desc], _dispatcher(), set())
    assert not result


def test_collect_new_entities_skips_app_stats_sensor_descriptions() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k", name="N", data_path="disk", func="TrueNASAppStatsSensor"
    )
    coordinator = make_coordinator(data={"disk": {"d1": {}}})
    result = _collect_new_entities(coordinator, [desc], _dispatcher(), set())
    assert not result


def test_collect_new_entities_keyless_description() -> None:
    desc = TrueNASSensorEntityDescription(
        key="uptime",
        name="Uptime",
        data_path="system_info",
        data_attribute="hostname",
        func="TrueNASEntity",
    )
    coordinator = make_coordinator()
    result = _collect_new_entities(coordinator, [desc], _dispatcher(), set())
    assert len(result) == 1
    assert result[0]._uid is None


def test_collect_new_entities_adds_value_fn_sensor_once_it_has_a_value() -> None:
    """A system sensor appears on the poll that brings its first value."""
    readings: list[float | None] = [None, 12.5]
    desc = TrueNASSensorEntityDescription(
        key="system_cpu_usage",
        name="CPU",
        data_path="system_info",
        func="TrueNASEntity",
        value_fn=lambda _data, _uid: readings[0],
    )
    coordinator = make_coordinator(data={"system_info": {"hostname": "nas1"}})

    assert not _collect_new_entities(coordinator, [desc], _dispatcher(), set())
    readings.pop(0)
    result = _collect_new_entities(coordinator, [desc], _dispatcher(), set())

    assert [entity._uid for entity in result] == [None]


def test_collect_new_entities_referenced_description() -> None:
    coordinator = make_coordinator(data={"disk": {"d1": {"guid": "g1"}}})
    result = _collect_new_entities(coordinator, [_REF_DESC], _dispatcher(), set())
    assert len(result) == 1
    assert result[0]._uid == "d1"


def test_append_if_new_skips_already_seen() -> None:
    coordinator = make_coordinator(data={"disk": {"d1": {"guid": "g1"}}})
    entity = _new_referenced_entities(
        coordinator, _REF_DESC, coordinator.data["disk"], _dispatcher(), set()
    )[0]

    new_entities: list[TrueNASEntity] = []
    seen = {entity.unique_id}
    _append_if_new(entity, seen, new_entities)
    assert not new_entities


def test_append_if_new_adds_unseen() -> None:
    coordinator = make_coordinator(data={"disk": {"d1": {"guid": "g1"}}})
    entity = _new_referenced_entities(
        coordinator, _REF_DESC, coordinator.data["disk"], _dispatcher(), set()
    )[0]

    new_entities: list[TrueNASEntity] = []
    seen: set[str] = set()
    _append_if_new(entity, seen, new_entities)
    assert new_entities == [entity]
    assert entity.unique_id in seen


# ---------------------------
#   TrueNASEntity
# ---------------------------
def _make_entity(
    *,
    uid: str | None = None,
    data: dict | None = None,
    description: TrueNASEntityDescription | None = None,
    coordinator=None,
) -> TrueNASEntity:
    desc = description or _STATIC_DESC
    coord = coordinator or make_coordinator(
        data={"disk": {uid: (data or {})}} if uid else (data or {})
    )
    return TrueNASEntity(coord, desc, uid)


def test_available_keyless_entity_empty_data_path_is_unavailable() -> None:
    """A keyless entity (no uid) whose whole data_path came back empty on a
    transient fetch failure must go unavailable too, not just a uid'd one --
    Sourcery-flagged gap: the old ``self._uid and not self._data`` check
    short-circuited to True (available) whenever ``self._uid`` was falsy.

    Uses "arc" rather than "system_info" as data_path: ``make_coordinator``
    always seeds ``ds["system_info"]`` with defaults, so it can never be
    genuinely empty here.
    """
    desc = TrueNASEntityDescription(key="arc_ratio", name="ARC Ratio", data_path="arc")
    entity = _make_entity(data={}, description=desc)
    assert entity.available is False


def test_available_keyless_entity_populated_data_path_is_available() -> None:
    desc = TrueNASEntityDescription(key="arc_ratio", name="ARC Ratio", data_path="arc")
    entity = _make_entity(data={"arc": {"hit_ratio": 0.9}}, description=desc)
    assert entity.available is True


def test_data_missing_is_available_hook_defaults_false() -> None:
    """The hook must default to False so ``bool(self._data)`` alone still
    governs every entity that doesn't override it -- e.g. a deleted disk/
    dataset/VM/pool/app stays unavailable immediately. Only
    TrueNASAppStatsSensor overrides this, for its restore-on-restart
    fallback (see tests/test_sensor.py)."""
    desc = TrueNASEntityDescription(key="arc_ratio", name="ARC Ratio", data_path="arc")
    entity = _make_entity(data={}, description=desc)
    assert entity._data_missing_is_available() is False
    assert entity.available is False


def test_data_missing_is_available_hook_override_reenables_availability() -> None:
    """A subclass opting into the hook stays available despite empty data --
    the mechanism TrueNASAppStatsSensor's restore fallback relies on."""
    desc = TrueNASEntityDescription(key="arc_ratio", name="ARC Ratio", data_path="arc")
    entity = _make_entity(data={}, description=desc)
    entity._data_missing_is_available = lambda: True
    assert entity.available is True


def test_available_is_false_while_backing_job_is_failing() -> None:
    """An entity goes unavailable once its data_path is reported failing by
    the coordinator (job-raised or aiotruenas stale_endpoints), even though
    ``_data`` itself is still populated with the last-good snapshot."""
    coordinator = make_coordinator(data={"disk": {"d1": {"guid": "g1"}}})
    coordinator.is_data_path_failing = lambda data_path: data_path == "disk"
    entity = _make_entity(
        uid="d1", data={"guid": "g1"}, description=_REF_DESC, coordinator=coordinator
    )
    assert entity.available is False


def test_available_ignores_failing_flag_of_unrelated_data_path() -> None:
    """A failing flag on a different data_path must not affect this entity."""
    coordinator = make_coordinator(data={"disk": {"d1": {"guid": "g1"}}})
    coordinator.is_data_path_failing = lambda data_path: data_path == "pool"
    entity = _make_entity(
        uid="d1", data={"guid": "g1"}, description=_REF_DESC, coordinator=coordinator
    )
    assert entity.available is True


def test_available_keyless_entity_unavailable_while_data_path_failing() -> None:
    """A keyless entity on a failing data_path goes unavailable even though
    the still-populated last-good snapshot alone would report available."""
    coordinator = make_coordinator()
    coordinator.is_data_path_failing = lambda data_path: data_path == "system_info"
    entity = _make_entity(coordinator=coordinator)
    assert entity.available is False


def test_name_static_description_no_uid() -> None:
    entity = _make_entity()
    assert entity.name == "Uptime"


def test_name_static_description_no_name() -> None:
    desc = TrueNASEntityDescription(key="uptime", name=None, data_path="system_info")
    entity = _make_entity(description=desc)
    assert entity.name is None


def test_name_referenced_entity_uses_data_name() -> None:
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        data_name="devname",
    )
    entity = _make_entity(
        uid="d1", data={"devname": "sda", "guid": "g1"}, description=desc
    )
    assert entity.name == "sda Temperature"


def test_name_referenced_entity_falls_back_to_uid() -> None:
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        data_name="devname",
    )
    entity = _make_entity(uid="d1", data={"guid": "g1"}, description=desc)
    assert entity.name == "d1 Temperature"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Nightly backup", "Nightly backup"),
        ("  Nightly backup  \nWhy: the long explanation", "Nightly backup"),
        ("\n\n  Summary after blank lines\nrest", "Summary after blank lines"),
        ("x" * 60, "x" * 60),
        ("", ""),
        ("  \n  ", ""),
    ],
)
def test_shorten_free_text_name_keeps_first_line(value: str, expected: str) -> None:
    assert shorten_free_text_name(value) == expected


def test_shorten_free_text_name_caps_long_line_with_ellipsis() -> None:
    value = (
        "Re-apply the claude egress firewall chain (idempotent), needed because "
        "docker flushes DOCKER-USER on every restart"
    )
    result = shorten_free_text_name(value)
    assert len(result) <= 60
    assert result.endswith("…")
    assert result == value[:59].rstrip() + "…"


def _free_text_desc(free_text: bool) -> TrueNASSensorEntityDescription:
    return TrueNASSensorEntityDescription(
        key="cronjob_switch",
        name="Enabled",
        data_path="disk",  # _make_entity seeds data under "disk"
        data_reference="id",
        data_name="display_name",
        data_name_free_text=free_text,
    )


def test_name_free_text_data_name_is_shortened() -> None:
    long_description = "Refresh certs\n" + "Long explanation. " * 20
    entity = _make_entity(
        uid="1",
        data={"id": 1, "display_name": long_description},
        description=_free_text_desc(True),
    )
    assert entity.name == "Refresh certs Enabled"


def test_name_free_text_blank_description_falls_back_to_uid() -> None:
    entity = _make_entity(
        uid="1",
        data={"id": 1, "display_name": "  \n "},
        description=_free_text_desc(True),
    )
    assert entity.name == "1 Enabled"


def test_name_non_free_text_data_name_is_untouched() -> None:
    """Only flagged descriptions are shortened (e.g. long dataset paths stay)."""
    value = "tank/" + "nested/" * 12 + "dataset"
    entity = _make_entity(
        uid="1",
        data={"id": 1, "display_name": value},
        description=_free_text_desc(False),
    )
    assert entity.name == f"{value} Enabled"


def test_cronjob_and_cloudsync_descriptions_are_flagged_free_text() -> None:
    """Every description naming entities from a user description opts in."""
    from custom_components.truenas_ce import button_types, sensor_types, switch_types

    flagged = {
        desc.key
        for module in (button_types, sensor_types, switch_types)
        for desc in module.SENSOR_TYPES
        if desc.data_name_free_text
    }
    assert flagged == {
        "cloudsync",
        "cloudsync_run",
        "cloudsync_switch",
        "cronjob_run",
        "cronjob_switch",
    }


def test_name_free_text_does_not_change_unique_id() -> None:
    """The unique_id stays keyed on the reference, so registry entries survive."""
    short = _make_entity(
        uid="1", data={"id": 1, "display_name": "a"}, description=_free_text_desc(True)
    )
    long = _make_entity(
        uid="1",
        data={"id": 1, "display_name": "a" * 300},
        description=_free_text_desc(True),
    )
    assert short.unique_id == long.unique_id


def test_name_referenced_entity_no_desc_name() -> None:
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name=None,
        data_path="disk",
        data_reference="guid",
        data_name="devname",
    )
    entity = _make_entity(
        uid="d1", data={"devname": "sda", "guid": "g1"}, description=desc
    )
    assert entity.name == "sda"


@pytest.mark.parametrize(
    ("platform_translations", "expected_name"),
    [
        pytest.param(
            {"component.truenas_ce.entity.sensor.uptime.name": "Laufzeit"},
            "Laufzeit",
            id="translation_hit",
        ),
        pytest.param({}, "Uptime", id="translation_missing"),
        pytest.param(None, "Uptime", id="no_platform_data"),
    ],
)
def test_name_translation_lookup(
    platform_translations: dict[str, str] | None, expected_name: str
) -> None:
    desc = TrueNASEntityDescription(
        key="uptime", name="Uptime", translation_key="uptime", data_path="system_info"
    )
    entity = _make_entity(description=desc)
    if platform_translations is not None:
        entity.platform_data = SimpleNamespace(
            platform_name="truenas_ce",
            domain="sensor",
            platform_translations=platform_translations,
        )
    else:
        entity.platform_data = None
    assert entity.name == expected_name


def test_name_translation_lookup_without_literal_name() -> None:
    """Descriptions that only set translation_key (no literal `name`) must
    still resolve via platform_translations -- `name` defaults to
    EntityDescription's UNDEFINED sentinel, not a str or None.
    """
    desc = TrueNASEntityDescription(
        key="uptime", translation_key="uptime", data_path="system_info"
    )
    entity = _make_entity(description=desc)
    entity.platform_data = SimpleNamespace(
        platform_name="truenas_ce",
        domain="sensor",
        platform_translations={
            "component.truenas_ce.entity.sensor.uptime.name": "Laufzeit"
        },
    )
    assert entity.name == "Laufzeit"


def test_unique_id_static_description() -> None:
    entity = _make_entity()
    assert entity.unique_id == "truenas-uptime"


def test_unique_id_referenced_uses_data_reference_value() -> None:
    entity = _make_entity(uid="d1", data={"guid": "g1"}, description=_REF_DESC)
    assert entity.unique_id == "truenas-disk_temp-g1"


def test_unique_id_referenced_falls_back_to_uid_when_reference_missing() -> None:
    entity = _make_entity(uid="d1", data={}, description=_REF_DESC)
    assert entity.unique_id == "truenas-disk_temp-d1"


def test_device_info_system_group() -> None:
    desc = TrueNASEntityDescription(
        key="uptime", name="Uptime", data_path="system_info", ha_group="System"
    )
    entity = _make_entity(description=desc)
    info = entity.device_info
    assert info["name"] == "TrueNAS"
    assert info["model"] == "TrueNAS Mini"
    assert info["configuration_url"] == "http://truenas.local"


def test_device_info_system_group_https_when_wss() -> None:
    desc = TrueNASEntityDescription(
        key="uptime", name="Uptime", data_path="system_info", ha_group="System"
    )
    coordinator = make_coordinator(api_scheme="wss")
    entity = TrueNASEntity(coordinator, desc)
    assert entity.device_info["configuration_url"] == "https://truenas.local"


_CONFIGURATION_URL_CASES = [
    ("wss", "truenas.local", "https://truenas.local"),
    ("ws", "truenas.local", "http://truenas.local"),
    ("wss", "nas.local:8443", "https://nas.local:8443"),
    ("ws", "[fd00::1]", "http://[fd00::1]"),
    ("wss", "[fd00::1]:8443", "https://[fd00::1]:8443"),
    ("wss", "[fe80::1%eth0]", None),
    ("wss", "nas.local:abc", None),
    ("wss", "", None),
]


@pytest.mark.parametrize(("scheme", "host", "expected"), _CONFIGURATION_URL_CASES)
def test_device_info_system_group_configuration_url(
    scheme: str, host: str, expected: str | None
) -> None:
    """None clears a stored link instead of making the registry raise."""
    desc = TrueNASEntityDescription(
        key="uptime", name="Uptime", data_path="system_info", ha_group="System"
    )
    entity = TrueNASEntity(make_coordinator(api_scheme=scheme, host=host), desc)
    assert entity.device_info["configuration_url"] == expected


@pytest.mark.parametrize(("scheme", "host", "expected"), _CONFIGURATION_URL_CASES)
def test_register_system_device_configuration_url(
    scheme: str, host: str, expected: str | None
) -> None:
    """The "System" device registers with the same URL its device_info reports."""
    coordinator = make_coordinator(api_scheme=scheme, host=host)
    dev_reg = MagicMock()
    dev_reg.async_get_or_create.return_value = SimpleNamespace(id="device-id")
    with patch(
        "custom_components.truenas_ce.entity.dr.async_get", return_value=dev_reg
    ):
        device_id = register_system_device(
            MagicMock(), coordinator.config_entry, coordinator
        )
    assert device_id == "device-id"
    kwargs = dev_reg.async_get_or_create.call_args.kwargs
    assert kwargs["configuration_url"] == expected


def test_device_info_non_system_group_uses_via_device_id_when_supported() -> None:
    desc = TrueNASEntityDescription(
        key="disk_temp", name="Temperature", data_path="disk", ha_group="Disks"
    )
    entity = _make_entity(description=desc)
    with patch(
        "custom_components.truenas_ce.entity._supports_via_device_id",
        return_value=True,
    ):
        info = entity.device_info
    assert info["name"] == "TrueNAS Disks"
    assert info["via_device_id"] == "test-system-device-id"
    assert "via_device" not in info


def test_device_info_non_system_group_falls_back_to_via_device() -> None:
    """Older HA Core (pre-2026.8) doesn't accept via_device_id -- see
    _supports_via_device_id(); these installs must keep getting the older
    identifiers-tuple form so device linkage isn't silently lost."""
    desc = TrueNASEntityDescription(
        key="disk_temp", name="Temperature", data_path="disk", ha_group="Disks"
    )
    entity = _make_entity(description=desc)
    with patch(
        "custom_components.truenas_ce.entity._supports_via_device_id",
        return_value=False,
    ):
        info = entity.device_info
    assert info["name"] == "TrueNAS Disks"
    assert info["via_device"] == ("truenas_ce", "TrueNAS")
    assert "via_device_id" not in info


def test_device_info_data_group_resolves_group_from_data() -> None:
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        ha_group="data__pool",
    )
    entity = _make_entity(
        uid="d1", data={"guid": "g1", "pool": "tank"}, description=desc
    )
    info = entity.device_info
    assert info["name"] == "TrueNAS tank"
    assert info["identifiers"] == {("truenas_ce", "TrueNAS_tank")}


def test_device_info_data_group_instance_prefix_prevents_collision() -> None:
    """Two instances resolving the same group must not share a device identifier."""
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        ha_group="data__pool",
    )
    data = {"disk": {"d1": {"guid": "g1", "pool": "tank"}}}
    entity_a = TrueNASEntity(
        make_coordinator(
            data=data,
            config_entry=make_config_entry(name="TrueNAS-A", entry_id="entry-a"),
        ),
        desc,
        "d1",
    )
    entity_b = TrueNASEntity(
        make_coordinator(
            data=data,
            config_entry=make_config_entry(name="TrueNAS-B", entry_id="entry-b"),
        ),
        desc,
        "d1",
    )
    assert entity_a.device_info["identifiers"] == {("truenas_ce", "entry-a_tank")}
    assert entity_b.device_info["identifiers"] == {("truenas_ce", "entry-b_tank")}


def test_device_info_same_name_different_system_id_prevents_collision() -> None:
    """Two config entries sharing CONF_NAME must still get distinct devices.

    Regression test for the Copilot-review finding (mirrored back from
    home-assistant/core PR #179103): entities/devices used to be namespaced
    by the user-editable display name (CONF_NAME), so two TrueNAS servers
    with the same name (e.g. both left on the "TrueNAS" fallback) would
    collide. They must now be namespaced by the stable per-entry identity
    (CONF_SYSTEM_ID, falling back to entry_id).
    """
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        ha_group="data__pool",
    )
    data = {"disk": {"d1": {"guid": "g1", "pool": "tank"}}}
    entity_a = TrueNASEntity(
        make_coordinator(
            data=data,
            config_entry=make_config_entry(
                name="TrueNAS",
                entry_id="entry-a",
                data={CONF_SYSTEM_ID: "system-aaa"},
            ),
        ),
        desc,
        "d1",
    )
    entity_b = TrueNASEntity(
        make_coordinator(
            data=data,
            config_entry=make_config_entry(
                name="TrueNAS",
                entry_id="entry-b",
                data={CONF_SYSTEM_ID: "system-bbb"},
            ),
        ),
        desc,
        "d1",
    )
    assert entity_a.device_info["identifiers"] == {("truenas_ce", "system-aaa_tank")}
    assert entity_b.device_info["identifiers"] == {("truenas_ce", "system-bbb_tank")}
    assert entity_a.unique_id != entity_b.unique_id
    # Display name still collides -- that's cosmetic only, not an identity bug.
    assert (
        entity_a.device_info["name"] == entity_b.device_info["name"] == "TrueNAS tank"
    )


def test_device_info_same_name_missing_system_id_falls_back_to_entry_id() -> None:
    """Two entries sharing CONF_NAME with no CONF_SYSTEM_ID still get distinct devices.

    CONF_SYSTEM_ID is only populated when the system.global.id lookup
    succeeded during setup, so both entries falling back to entry_id must
    still avoid a collision.
    """
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        ha_group="data__pool",
    )
    data = {"disk": {"d1": {"guid": "g1", "pool": "tank"}}}
    entity_a = TrueNASEntity(
        make_coordinator(
            data=data,
            config_entry=make_config_entry(name="TrueNAS", entry_id="entry-a"),
        ),
        desc,
        "d1",
    )
    entity_b = TrueNASEntity(
        make_coordinator(
            data=data,
            config_entry=make_config_entry(name="TrueNAS", entry_id="entry-b"),
        ),
        desc,
        "d1",
    )
    assert entity_a.device_info["identifiers"] == {("truenas_ce", "entry-a_tank")}
    assert entity_b.device_info["identifiers"] == {("truenas_ce", "entry-b_tank")}
    assert entity_a.unique_id != entity_b.unique_id


def test_unique_id_same_name_different_system_id_prevents_collision() -> None:
    """Entity unique_ids must be namespaced by identity, not the display name."""
    desc = TrueNASSensorEntityDescription(
        key="disk_temp", name="Temperature", data_path="disk", data_reference="guid"
    )
    entity_a = TrueNASEntity(
        make_coordinator(
            data={"disk": {"d1": {"guid": "g1"}}},
            config_entry=make_config_entry(
                name="TrueNAS", data={CONF_SYSTEM_ID: "system-aaa"}
            ),
        ),
        desc,
        "d1",
    )
    entity_b = TrueNASEntity(
        make_coordinator(
            data={"disk": {"d1": {"guid": "g1"}}},
            config_entry=make_config_entry(
                name="TrueNAS", data={CONF_SYSTEM_ID: "system-bbb"}
            ),
        ),
        desc,
        "d1",
    )
    assert entity_a.unique_id == "system-aaa-disk_temp-g1"
    assert entity_b.unique_id == "system-bbb-disk_temp-g1"


def test_resolve_entry_identity_prefers_system_id() -> None:
    """resolve_entry_identity uses CONF_SYSTEM_ID when present."""
    entry = make_config_entry(
        entry_id="entry-1", data={CONF_SYSTEM_ID: "system-guid-123"}
    )
    assert resolve_entry_identity(entry) == "system-guid-123"


def test_resolve_entry_identity_falls_back_to_entry_id_when_missing() -> None:
    """resolve_entry_identity falls back to entry_id when system_id is absent."""
    entry = make_config_entry(entry_id="entry-1")
    assert resolve_entry_identity(entry) == "entry-1"


def test_resolve_entry_identity_falls_back_to_entry_id_when_blank() -> None:
    """resolve_entry_identity falls back to entry_id when system_id is empty."""
    entry = make_config_entry(entry_id="entry-1", data={CONF_SYSTEM_ID: ""})
    assert resolve_entry_identity(entry) == "entry-1"


def test_device_info_explicit_connection_and_value() -> None:
    desc = TrueNASEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        ha_group="Disks",
        ha_connection="custom_domain",
        ha_connection_value="fixed-value",
    )
    entity = _make_entity(description=desc)
    info = entity.device_info
    assert info["identifiers"] == {("custom_domain", "fixed-value")}


def test_device_info_connection_value_from_data() -> None:
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        ha_group="Disks",
        ha_connection_value="data__pool",
    )
    entity = _make_entity(
        uid="d1", data={"guid": "g1", "pool": "tank"}, description=desc
    )
    info = entity.device_info
    assert info["identifiers"] == {("truenas_ce", "TrueNAS_tank")}


def test_extra_state_attributes_includes_attribution_and_listed_fields() -> None:
    desc = TrueNASSensorEntityDescription(
        key="disk_temp",
        name="Temperature",
        data_path="disk",
        data_reference="guid",
        data_attributes_list=("model",),
    )
    entity = _make_entity(
        uid="d1", data={"guid": "g1", "model": "WD Red"}, description=desc
    )
    attrs = entity.extra_state_attributes
    assert attrs["model"] == "WD Red"
    assert "attribution" in attrs


@pytest.mark.parametrize(
    ("function", "shown"),
    [("SCRUB", True), ("RESILVER", False), ("unknown", False), (None, False)],
)
def test_extra_state_attributes_scrub_fields_only_for_a_scrub(
    function: str | None, shown: bool
) -> None:
    """A pool has one scan record; a resilver's values are not scrub attributes."""
    scrub_fields = ("scrub_state", "scrub_start", "scrub_end", "scrub_secs_left")
    desc = TrueNASSensorEntityDescription(
        key="pool_status",
        name="Status",
        data_path="disk",  # the _make_entity helper seeds this path
        data_reference="guid",
        data_attributes_list=("path", *scrub_fields),
    )
    data = {
        "guid": "g1",
        "path": "/mnt/tank",
        "scan_function": function,
    } | dict.fromkeys(scrub_fields, "x")
    attrs = _make_entity(uid="p1", data=data, description=desc).extra_state_attributes
    assert attrs["path"] == "/mnt/tank"
    assert all((field in attrs) is shown for field in scrub_fields)


@pytest.mark.parametrize(
    "attributes", [SENSOR_POOL_ATTRIBUTES, BINARY_SENSOR_POOL_ATTRIBUTES]
)
def test_every_scrub_pool_attribute_is_filtered(attributes: tuple[str, ...]) -> None:
    """A new ``scrub_*`` pool attribute must be added to the scan-record filter."""
    listed = {name for name in attributes if name.startswith("scrub_")}
    assert listed == _SCRUB_ATTRIBUTES


def test_raise_unsupported_raises_service_validation_error() -> None:
    entity = _make_entity()
    with pytest.raises(ServiceValidationError) as exc_info:
        entity._raise_unsupported("start")
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "unsupported_action"
    assert exc_info.value.translation_placeholders == {
        "action": "start",
        "entity_id": entity.entity_id,
    }


def test_raise_if_api_error_no_error_is_noop() -> None:
    entity = _make_entity()
    entity._raise_if_api_error("start")


def test_raise_if_api_error_raises_when_error_set() -> None:
    coordinator = make_coordinator(api_error="boom")
    entity = _make_entity(coordinator=coordinator)
    with pytest.raises(HomeAssistantError) as exc_info:
        entity._raise_if_api_error("start")
    assert exc_info.value.translation_key == "action_failed"
    assert exc_info.value.translation_placeholders == {
        "action": "start",
        "host": coordinator.host,
        "error": "boom",
    }


@pytest.mark.parametrize(
    "method_name",
    ["start", "stop", "restart", "reload", "snapshot", "refresh"],
)
async def test_default_action_stubs_raise_unsupported(method_name: str) -> None:
    entity = _make_entity()
    method = getattr(entity, method_name)
    with pytest.raises(ServiceValidationError):
        await method()


async def test_default_unlock_stub_raises_unsupported() -> None:
    entity = _make_entity()
    with pytest.raises(ServiceValidationError):
        await entity.unlock()


async def test_default_lock_stub_raises_unsupported() -> None:
    entity = _make_entity()
    with pytest.raises(ServiceValidationError):
        await entity.lock()


async def test_default_passphrase_set_stub_raises_unsupported() -> None:
    entity = _make_entity()
    with pytest.raises(ServiceValidationError):
        await entity.passphrase_set("secret")


def test_handle_coordinator_update_refreshes_data_and_calls_super() -> None:
    coordinator = make_coordinator(data={"disk": {"d1": {"guid": "g1"}}})
    entity = TrueNASEntity(coordinator, _REF_DESC, "d1")
    coordinator.data["disk"]["d1"]["guid"] = "g2"

    with patch.object(CoordinatorEntity, "_handle_coordinator_update") as super_update:
        entity._handle_coordinator_update()

    assert entity._data == {"guid": "g2"}
    super_update.assert_called_once()


# ---------------------------
#   _find_entry_device (#140)
# ---------------------------
_IDS = {(DOMAIN, "system-guid-123")}


def test_find_entry_device_uses_entry_scoped_api_when_available() -> None:
    device = SimpleNamespace(id="dev1", config_entries={"entry1"})
    dev_reg = MagicMock(spec=["async_get_devices", "async_get_device"])
    dev_reg.async_get_devices.return_value = [device]

    assert _find_entry_device(dev_reg, _IDS, "entry1") is device
    dev_reg.async_get_devices.assert_called_once_with(
        identifiers=_IDS, config_entry_id="entry1"
    )
    dev_reg.async_get_device.assert_not_called()


def test_find_entry_device_returns_none_when_entry_scoped_api_finds_nothing() -> None:
    dev_reg = MagicMock(spec=["async_get_devices", "async_get_device"])
    dev_reg.async_get_devices.return_value = []

    assert _find_entry_device(dev_reg, _IDS, "entry1") is None
    dev_reg.async_get_device.assert_not_called()


@pytest.mark.parametrize(
    "found",
    [
        SimpleNamespace(id="dev1", config_entries={"entry1"}),
        # Another entry's device still counts: identifiers are globally unique
        # before 2026.8, so async_update_device would raise on this collision.
        SimpleNamespace(id="dev2", config_entries={"entry2"}),
        None,
    ],
)
def test_find_entry_device_falls_back_on_pre_2026_8_registry(
    found: SimpleNamespace | None,
) -> None:
    """HA < 2026.8 has no ``async_get_devices``: fall back to the global,
    unfiltered ``async_get_device`` lookup (pre-#140 behaviour)."""
    dev_reg = MagicMock(spec=["async_get_device"])
    dev_reg.async_get_device.return_value = found

    assert _find_entry_device(dev_reg, _IDS, "entry1") is found
    dev_reg.async_get_device.assert_called_once_with(identifiers=_IDS)


# ---------------------------
#   _is_shared_device
# ---------------------------
def test_is_shared_device_never_shared_on_single_entry_registry() -> None:
    """HA >= 2026.8: a device has one ``config_entry_id``, so it cannot be
    shared -- and the deprecated ``config_entries`` must not be read."""
    device = MagicMock(spec=["config_entry_id"])
    device.config_entry_id = "entry1"

    assert _is_shared_device(device) is False


@pytest.mark.parametrize(
    ("config_entries", "expected"),
    [({"entry1"}, False), ({"entry1", "entry2"}, True)],
)
def test_is_shared_device_falls_back_on_pre_2026_8_registry(
    config_entries: set[str], expected: bool
) -> None:
    """HA < 2026.8 has no ``config_entry_id``: count ``config_entries``."""
    device = SimpleNamespace(id="dev1", config_entries=config_entries)

    assert _is_shared_device(device) is expected


@pytest.mark.parametrize(
    ("state", "same_coordinator", "removed"),
    [
        (ConfigEntryState.LOADED, True, False),
        (ConfigEntryState.SETUP_IN_PROGRESS, True, False),
        (ConfigEntryState.UNLOAD_IN_PROGRESS, True, True),
        (ConfigEntryState.NOT_LOADED, True, True),
        # The unload finished and the next setup stored a new coordinator.
        (ConfigEntryState.SETUP_IN_PROGRESS, False, True),
        (ConfigEntryState.LOADED, False, True),
    ],
)
async def test_remove_entities_added_during_unload(
    state: ConfigEntryState, same_coordinator: bool, removed: bool
) -> None:
    """A batch that finished adding after the unload began is removed again (#212).

    The platform reset has already run by then, so these entities would stay
    behind bound to the old coordinator; an entity whose add was aborted has no
    ``hass`` and must not be touched.
    """
    added = SimpleNamespace(hass=object(), async_remove=AsyncMock())
    aborted = SimpleNamespace(hass=None, async_remove=AsyncMock())
    coordinator = object()
    entry = SimpleNamespace(
        state=state, runtime_data=coordinator if same_coordinator else object()
    )

    await remove_entities_added_during_unload(entry, coordinator, [added, aborted])

    assert added.async_remove.await_count == int(removed)
    aborted.async_remove.assert_not_awaited()


async def test_remove_entities_added_during_unload_continues_after_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One failing removal is logged and does not leave the rest behind (#212)."""
    failing = SimpleNamespace(
        hass=object(),
        entity_id="sensor.failing",
        async_remove=AsyncMock(side_effect=RuntimeError("boom")),
    )
    remaining = SimpleNamespace(
        hass=object(), entity_id="sensor.remaining", async_remove=AsyncMock()
    )
    coordinator = object()
    entry = SimpleNamespace(
        state=ConfigEntryState.UNLOAD_IN_PROGRESS, runtime_data=coordinator
    )

    await remove_entities_added_during_unload(entry, coordinator, [failing, remaining])

    remaining.async_remove.assert_awaited_once()
    (record,) = [r for r in caplog.records if r.exc_info]
    assert record.levelno == logging.ERROR
    assert record.getMessage() == (
        "Error removing TrueNAS entity sensor.failing added during unload"
    )


@pytest.mark.parametrize(
    ("state", "same_coordinator", "accepted", "reason"),
    [
        (ConfigEntryState.LOADED, True, True, None),
        (ConfigEntryState.UNLOAD_IN_PROGRESS, True, False, "unload_in_progress"),
        (ConfigEntryState.LOADED, False, False, "replaced"),
    ],
)
def test_entry_accepts_entities(
    caplog: pytest.LogCaptureFixture,
    state: ConfigEntryState,
    same_coordinator: bool,
    accepted: bool,
    reason: str | None,
) -> None:
    """Entities are refused once the entry unloads or moved on to a new coordinator."""
    coordinator = object()
    entry = SimpleNamespace(
        title="TrueNAS",
        state=state,
        runtime_data=coordinator if same_coordinator else object(),
    )

    with caplog.at_level(logging.DEBUG, logger="custom_components.truenas_ce"):
        assert entry_accepts_entities(entry, coordinator) is accepted

    refusals = [r.getMessage() for r in caplog.records if "Not adding" in r.message]
    if reason is None:
        assert not refusals
    else:
        (message,) = refusals
        assert reason in message.lower()
