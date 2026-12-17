"""Unit tests for __init__.py (setup/unload, entity cleanup, service handlers).

Follows the same bare-instance / heavy-mock style as test_coordinator.py and
test_migration.py: real ``homeassistant`` core types are importable without
``pytest-homeassistant-custom-component``, so hass/entity registries/config
entries are stood in with ``MagicMock``/``SimpleNamespace``.
"""

from __future__ import annotations

import asyncio
import functools
import importlib
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_NAME, UnitOfInformation
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import entity_registry as er

import custom_components.truenas_ce as init_module
import custom_components.truenas_ce.coordinator as coordinator_module
from custom_components.truenas_ce import (
    _build_disabled_data_paths,
    _collect_active_unique_ids,
    _description_references,
    _force_entity_unit,
    _handle_alert_dismiss,
    _handle_alert_list,
    _handle_alert_restore,
    _handle_keyless,
    _handle_passphrase_list,
    _handle_passphrase_remove,
    _migrate_data_size_units,
    _migrate_description,
    _process_dynamic_description,
    _process_static_description,
    _referenced_unique_ids,
    _require_config_entry,
    _reset_entity_unit,
    _reset_stale_forced_unit,
    _resolve_config_entry,
    async_remove_entry,
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.truenas_ce.const import (
    CONF_DATASET_PASSPHRASES,
    DOMAIN,
    MONITOR_GROUP_VMS,
    PLATFORMS,
    SERVICE_ALERT_PROPERTIES,
    SERVICE_ALERT_UUID,
    SERVICE_PASSPHRASE_DATASET_PATH,
)
from custom_components.truenas_ce.coordinator import TrueNASData
from custom_components.truenas_ce.entity import format_unique_id
from custom_components.truenas_ce.helper import GB_SCALED_UNITS
from custom_components.truenas_ce.sensor_types import (
    SENSOR_TYPES,
    TrueNASSensorEntityDescription,
)


def _desc(**kwargs: Any) -> TrueNASSensorEntityDescription:
    kwargs.setdefault("name", None)
    return TrueNASSensorEntityDescription(**kwargs)


def _config_entry(
    *,
    entry_id: str = "entry1",
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id=entry_id,
        data={CONF_NAME: "TrueNAS", **(data or {})},
        options=options or {},
        state=init_module.ConfigEntryState.LOADED,
    )


# ---------------------------
#   _migrate_data_size_units / _force_entity_unit
# ---------------------------
def test_force_entity_unit_writes_new_unit_option() -> None:
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_pool_usage"
    # Existing option ("MB") must differ from the newly-computed unit ("GB" for
    # 5e9 bytes decimal) so the update branch actually fires.
    existing_entry = SimpleNamespace(options={"sensor": {"unit_of_measurement": "MB"}})
    ent_reg.async_get.return_value = existing_entry
    description = _desc(key="pool_size", data_attribute="size")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5_000_000_000, False)

    # The sensor unit is written and the written unit is remembered.
    assert ent_reg.async_update_entity_options.call_args_list == [
        call("sensor.truenas_pool_usage", "sensor", {"unit_of_measurement": "GB"}),
        call("sensor.truenas_pool_usage", DOMAIN, {"auto_unit": "GB"}),
    ]


def _entry_with(
    sensor_unit: str | None, auto_unit: str | None
) -> tuple[MagicMock, TrueNASSensorEntityDescription]:
    """Registry mock holding one pool-size entity with the given unit options."""
    # ``spec`` makes a misspelled registry method fail instead of passing vacuously.
    ent_reg = MagicMock(spec=er.EntityRegistry)
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_pool_usage"
    options: dict[str, Any] = {}
    if sensor_unit is not None:
        options["sensor"] = {"unit_of_measurement": sensor_unit}
    if auto_unit is not None:
        options[DOMAIN] = {"auto_unit": auto_unit}
    ent_reg.async_get.return_value = SimpleNamespace(options=options)
    return ent_reg, _desc(key="pool_size", data_attribute="size")


def test_force_entity_unit_keeps_user_chosen_unit() -> None:
    """A unit that differs from the one the integration wrote is the user's; the
    ownership is pinned in the marker and the unit itself is not touched."""
    ent_reg, description = _entry_with(sensor_unit="GB", auto_unit="TB")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    ent_reg.async_update_entity_options.assert_called_once_with(
        "sensor.truenas_pool_usage", DOMAIN, {"auto_unit": ""}
    )


@pytest.mark.parametrize(
    ("auto_unit", "marker_rewritten"), [("TB", False), ("GB", True), ("", True)]
)
def test_force_entity_unit_readopts_auto_unit_after_user_clears_it(
    auto_unit: str, marker_rewritten: bool
) -> None:
    """Clearing the unit in the entity settings removes the user's override, so
    the automatic scaling takes over again (also from a pinned marker)."""
    ent_reg, description = _entry_with(sensor_unit=None, auto_unit=auto_unit)

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    expected = [
        call("sensor.truenas_pool_usage", "sensor", {"unit_of_measurement": "TB"})
    ]
    if marker_rewritten:
        expected.append(call("sensor.truenas_pool_usage", DOMAIN, {"auto_unit": "TB"}))
    assert ent_reg.async_update_entity_options.call_args_list == expected


def test_force_entity_unit_keeps_pinned_user_unit_even_if_it_matches_old_marker() -> (
    None
):
    """Once pinned, re-picking the unit the integration used to write does not
    hand the entity back to the automatic scaling."""
    ent_reg, description = _entry_with(sensor_unit="TB", auto_unit="")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e9, False)

    ent_reg.async_update_entity_options.assert_not_called()


def test_force_entity_unit_follows_magnitude_while_unit_is_integration_owned() -> None:
    """A unit still equal to the remembered one keeps tracking the value."""
    ent_reg, description = _entry_with(sensor_unit="GB", auto_unit="GB")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    assert ent_reg.async_update_entity_options.call_args_list == [
        call("sensor.truenas_pool_usage", "sensor", {"unit_of_measurement": "TB"}),
        call("sensor.truenas_pool_usage", DOMAIN, {"auto_unit": "TB"}),
    ]


def test_force_entity_unit_records_marker_for_existing_install() -> None:
    """After the update an entity without a marker gets one; a matching unit is
    not rewritten."""
    ent_reg, description = _entry_with(sensor_unit="TB", auto_unit=None)

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    ent_reg.async_update_entity_options.assert_called_once_with(
        "sensor.truenas_pool_usage", DOMAIN, {"auto_unit": "TB"}
    )


def test_force_entity_unit_writes_both_options_on_fresh_install() -> None:
    ent_reg, description = _entry_with(sensor_unit=None, auto_unit=None)

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    assert ent_reg.async_update_entity_options.call_args_list == [
        call("sensor.truenas_pool_usage", "sensor", {"unit_of_measurement": "TB"}),
        call("sensor.truenas_pool_usage", DOMAIN, {"auto_unit": "TB"}),
    ]


def test_force_entity_unit_does_not_adopt_user_unit_equal_to_computed() -> None:
    """A user unit that happens to equal the computed one is still the user's:
    the marker is pinned instead of adopted, or the next magnitude change would
    overwrite the choice."""
    ent_reg, description = _entry_with(sensor_unit="TB", auto_unit="GB")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    ent_reg.async_update_entity_options.assert_called_once_with(
        "sensor.truenas_pool_usage", DOMAIN, {"auto_unit": ""}
    )


def test_force_entity_unit_follows_base_change_to_binary() -> None:
    """Switching the data unit from GB to GiB moves an integration-owned unit."""
    ent_reg, description = _entry_with(sensor_unit="TB", auto_unit="TB")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, True)

    assert ent_reg.async_update_entity_options.call_args_list == [
        call("sensor.truenas_pool_usage", "sensor", {"unit_of_measurement": "TiB"}),
        call("sensor.truenas_pool_usage", DOMAIN, {"auto_unit": "TiB"}),
    ]


def test_force_entity_unit_keeps_user_unit_on_base_change_to_binary() -> None:
    """A unit the user pinned outranks the GB/GiB base option."""
    ent_reg, description = _entry_with(sensor_unit="GB", auto_unit="")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, True)

    ent_reg.async_update_entity_options.assert_not_called()


class _FakeEntityRegistry:
    """Registry stand-in with HA's per-domain replace semantics for options."""

    def __init__(self) -> None:
        self.options: dict[str, dict[str, Any]] = {}

    def async_get_entity_id(self, *_args: Any) -> str:
        return "sensor.truenas_pool_usage"

    def async_get(self, _entity_id: str) -> SimpleNamespace:
        return SimpleNamespace(options=MappingProxyType(dict(self.options)))

    def async_update_entity_options(
        self, _entity_id: str, domain: str, options: dict[str, Any]
    ) -> None:
        self.options[domain] = dict(options)


def test_force_entity_unit_survives_user_change_across_runs() -> None:
    """End to end over a registry with real replace semantics: the user's pick
    in the entity settings survives later runs, an untouched unit keeps
    tracking the value."""
    fake = _FakeEntityRegistry()
    description = _desc(key="pool_size", data_attribute="size")

    def run(value: float) -> None:
        _force_entity_unit(fake, "TrueNAS", description, "pool1", value, False)  # type: ignore[arg-type]

    run(5e12)
    assert fake.options == {
        "sensor": {"unit_of_measurement": "TB"},
        DOMAIN: {"auto_unit": "TB"},
    }

    run(5e9)  # untouched: follows the value
    assert fake.options["sensor"]["unit_of_measurement"] == "GB"
    assert fake.options[DOMAIN]["auto_unit"] == "GB"

    # The user picks MB in the entity settings (touches only the sensor domain).
    fake.options["sensor"] = {"unit_of_measurement": "MB"}
    run(5e12)
    run(5e9)

    assert fake.options["sensor"]["unit_of_measurement"] == "MB"
    assert fake.options[DOMAIN]["auto_unit"] == ""

    # Re-picking the unit the integration used to write stays the user's.
    fake.options["sensor"] = {"unit_of_measurement": "GB"}
    run(5e12)
    assert fake.options["sensor"]["unit_of_measurement"] == "GB"

    # Clearing the unit hands the entity back to the automatic scaling.
    fake.options["sensor"] = {}
    run(5e12)
    assert fake.options["sensor"]["unit_of_measurement"] == "TB"
    assert fake.options[DOMAIN]["auto_unit"] == "TB"


def test_force_entity_unit_overwrites_differing_unit_without_marker() -> None:
    """Documented one-off: without a marker the unit counts as integration-owned,
    so a unit chosen before the first marker write is overwritten once."""
    ent_reg, description = _entry_with(sensor_unit="GB", auto_unit=None)

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    assert ent_reg.async_update_entity_options.call_args_list == [
        call("sensor.truenas_pool_usage", "sensor", {"unit_of_measurement": "TB"}),
        call("sensor.truenas_pool_usage", DOMAIN, {"auto_unit": "TB"}),
    ]


def test_force_entity_unit_keeps_other_integration_markers() -> None:
    """Writing the unit marker must not drop the one-off reset marker."""
    ent_reg = MagicMock(spec=er.EntityRegistry)
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_pool_usage"
    ent_reg.async_get.return_value = SimpleNamespace(
        options={
            "sensor": {"unit_of_measurement": "GB"},
            DOMAIN: {"auto_unit": "TB", "unit_reset_done": True},
        }
    )
    description = _desc(key="pool_size", data_attribute="size")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    ent_reg.async_update_entity_options.assert_called_once_with(
        "sensor.truenas_pool_usage",
        DOMAIN,
        {"auto_unit": "", "unit_reset_done": True},
    )


def test_force_entity_unit_noop_when_entry_missing() -> None:
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_pool_usage"
    ent_reg.async_get.return_value = None
    description = _desc(key="pool_size", data_attribute="size")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 5e12, False)

    ent_reg.async_update_entity_options.assert_not_called()


def test_force_entity_unit_noop_when_entity_missing() -> None:
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = None
    description = _desc(key="pool_size", data_attribute="size")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 100, False)

    ent_reg.async_update_entity_options.assert_not_called()


def test_force_entity_unit_noop_when_unit_unchanged() -> None:
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_pool_usage"
    # Pre-set the option to whatever scaled_data_unit will compute for value=0.
    from custom_components.truenas_ce.helper import scaled_data_unit

    unit, _ = scaled_data_unit(0, False)
    existing_entry = SimpleNamespace(
        options={
            "sensor": {"unit_of_measurement": unit},
            DOMAIN: {"auto_unit": unit},
        }
    )
    ent_reg.async_get.return_value = existing_entry
    description = _desc(key="pool_size", data_attribute="size")

    _force_entity_unit(ent_reg, "TrueNAS", description, "pool1", 0, False)

    ent_reg.async_update_entity_options.assert_not_called()


def test_migrate_data_size_units_processes_data_size_descriptions() -> None:
    coordinator = MagicMock()
    coordinator.ds = {"pool": {"pool1": {"size": 5_000_000_000}}}
    entry = _config_entry(options={"data_unit": "GiB"})

    with (
        patch.object(init_module.er, "async_get", return_value=MagicMock()),
        patch.object(init_module, "_migrate_description") as migrate_mock,
    ):
        _migrate_data_size_units(MagicMock(), entry, coordinator)

    # Called at least once for a DATA_SIZE sensor description (pool available/usage).
    assert migrate_mock.called


def test_migrate_data_size_units_skips_fixed_mib_descriptions() -> None:
    """DATA_SIZE sensors with a fixed MiB suggestion (app memory/block I/O) must
    not be forced onto the GB/GiB scale -- only GB_SCALED_UNITS-suggested ones
    opt in.
    """
    coordinator = MagicMock()
    coordinator.ds = {}
    entry = _config_entry(options={"data_unit": "GiB"})

    with (
        patch.object(init_module.er, "async_get", return_value=MagicMock()),
        patch.object(init_module, "_migrate_description") as migrate_mock,
    ):
        _migrate_data_size_units(MagicMock(), entry, coordinator)

    processed = [call.args[3] for call in migrate_mock.call_args_list]
    assert processed
    assert all(
        description.suggested_unit_of_measurement in GB_SCALED_UNITS
        for description in processed
    )
    processed_keys = {description.key for description in processed}
    assert "app_stats_memory" not in processed_keys


def test_migrate_data_size_units_resets_fixed_mib_descriptions() -> None:
    """Descriptions excluded from the migration loop must instead be routed to
    the stale-unit reset path, not silently skipped altogether.
    """
    coordinator = MagicMock()
    coordinator.ds = {}
    entry = _config_entry(options={"data_unit": "GiB"})

    with (
        patch.object(init_module.er, "async_get", return_value=MagicMock()),
        patch.object(init_module, "_migrate_description"),
        patch.object(init_module, "_reset_stale_forced_unit") as reset_mock,
    ):
        _migrate_data_size_units(MagicMock(), entry, coordinator)

    reset_keys = {call.args[3].key for call in reset_mock.call_args_list}
    assert "app_stats_memory" in reset_keys


def test_migrate_description_noop_when_data_not_dict() -> None:
    coordinator = MagicMock()
    coordinator.ds = {}
    description = _desc(key="pool_size", data_path="pool", data_attribute="size")

    with patch.object(init_module, "_force_entity_unit") as force_mock:
        _migrate_description(MagicMock(), coordinator, "TrueNAS", description, False)

    force_mock.assert_not_called()


def test_migrate_description_without_reference_calls_once() -> None:
    coordinator = MagicMock()
    coordinator.ds = {"system_info": {"uptime_seconds": 12345}}
    description = _desc(
        key="uptime", data_path="system_info", data_attribute="uptime_seconds"
    )
    ent_reg = MagicMock()

    with patch.object(init_module, "_force_entity_unit") as force_mock:
        _migrate_description(ent_reg, coordinator, "TrueNAS", description, False)

    force_mock.assert_called_once_with(
        ent_reg, "TrueNAS", description, None, 12345, False
    )


def test_migrate_description_with_reference_skips_non_dict_vals() -> None:
    coordinator = MagicMock()
    coordinator.ds = {
        "pool": {
            "pool1": {"name": "tank", "size": 100},
            "pool2": "not-a-dict",
            "pool3": {"size": 200},
        }
    }
    description = _desc(
        key="pool_size",
        data_path="pool",
        data_reference="name",
        data_attribute="size",
    )
    ent_reg = MagicMock()

    with patch.object(init_module, "_force_entity_unit") as force_mock:
        _migrate_description(ent_reg, coordinator, "TrueNAS", description, True)

    assert force_mock.call_count == 2
    force_mock.assert_any_call(ent_reg, "TrueNAS", description, "tank", 100, True)
    force_mock.assert_any_call(ent_reg, "TrueNAS", description, "pool3", 200, True)


# ---------------------------
#   _description_references / _reset_stale_forced_unit / _reset_entity_unit
# ---------------------------
def test_description_references_noop_when_data_not_dict() -> None:
    coordinator = MagicMock()
    coordinator.ds = {}
    description = _desc(key="pool_size", data_path="pool", data_attribute="size")

    assert _description_references(coordinator, description) == []


def test_description_references_without_reference_returns_single_pair() -> None:
    coordinator = MagicMock()
    coordinator.ds = {"system_info": {"uptime_seconds": 12345}}
    description = _desc(
        key="uptime", data_path="system_info", data_attribute="uptime_seconds"
    )

    assert _description_references(coordinator, description) == [(None, 12345)]


def test_description_references_without_reference_uses_value_fn() -> None:
    """A system sensor's unit migration reads its value from system_data."""
    coordinator = MagicMock()
    coordinator.ds = {"system_info": {"hostname": "nas1"}}
    calls: list[tuple[object, object]] = []

    def value_fn(data: object, uid: object) -> int:
        calls.append((data, uid))
        return 2048

    description = _desc(
        key="system_memory_total", data_path="system_info", value_fn=value_fn
    )

    assert _description_references(coordinator, description) == [(None, 2048)]
    assert calls == [(coordinator.system_data, None)]


@pytest.mark.parametrize(
    ("system_data", "unit"),
    [
        (
            TrueNASData(info=SimpleNamespace(physical_memory=2 * 1024**4)),  # type: ignore[arg-type]
            UnitOfInformation.TEBIBYTES,
        ),
        (TrueNASData(), UnitOfInformation.GIBIBYTES),
    ],
)
def test_migrate_description_sets_system_sensor_unit_from_system_data(
    system_data: TrueNASData, unit: UnitOfInformation
) -> None:
    """The memory-total sensor's unit follows system_data; before the first
    reading it falls back to the base unit instead of failing."""
    description = next(d for d in SENSOR_TYPES if d.key == "system_memory_total")
    coordinator = MagicMock(ds={"system_info": {"hostname": "nas1"}})
    coordinator.system_data = system_data
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = "sensor.nas1_memory_total"
    ent_reg.async_get.return_value = SimpleNamespace(options={})

    _migrate_description(ent_reg, coordinator, "TrueNAS", description, True)

    assert ent_reg.async_update_entity_options.call_args_list == [
        call("sensor.nas1_memory_total", "sensor", {"unit_of_measurement": unit}),
        call("sensor.nas1_memory_total", DOMAIN, {"auto_unit": unit}),
    ]


def test_description_references_with_reference_skips_non_dict_vals() -> None:
    coordinator = MagicMock()
    coordinator.ds = {
        "pool": {
            "pool1": {"name": "tank", "size": 100},
            "pool2": "not-a-dict",
            "pool3": {"size": 200},
        }
    }
    description = _desc(
        key="pool_size",
        data_path="pool",
        data_reference="name",
        data_attribute="size",
    )

    pairs = _description_references(coordinator, description)

    assert pairs == [("tank", 100), ("pool3", 200)]


def test_reset_entity_unit_clears_mismatched_option() -> None:
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_app_stats_memory"
    existing_entry = SimpleNamespace(options={"sensor": {"unit_of_measurement": "GiB"}})
    ent_reg.async_get.return_value = existing_entry
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )

    _reset_entity_unit(ent_reg, "TrueNAS", description, "myapp")

    # The marker comes last: a failed clean-up is retried on the next setup.
    assert ent_reg.async_update_entity_options.call_args_list == [
        call("sensor.truenas_app_stats_memory", "sensor", {}),
        call("sensor.truenas_app_stats_memory", DOMAIN, {"unit_reset_done": True}),
    ]


def test_reset_entity_unit_retries_when_the_cleanup_fails() -> None:
    """No done marker is written if clearing the stale unit raised."""
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_app_stats_memory"
    ent_reg.async_get.return_value = SimpleNamespace(
        options={"sensor": {"unit_of_measurement": "GiB"}}
    )
    ent_reg.async_update_entity_options.side_effect = RuntimeError("registry")
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )

    with pytest.raises(RuntimeError):
        _reset_entity_unit(ent_reg, "TrueNAS", description, "myapp")

    ent_reg.async_update_entity_options.assert_called_once_with(
        "sensor.truenas_app_stats_memory", "sensor", {}
    )


def test_reset_entity_unit_runs_only_once_per_entity() -> None:
    """A unit the user picks after the one-off reset must survive restarts."""
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_app_stats_memory"
    ent_reg.async_get.return_value = SimpleNamespace(
        options={
            "sensor": {"unit_of_measurement": "GiB"},
            DOMAIN: {"unit_reset_done": True},
        }
    )
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )

    _reset_entity_unit(ent_reg, "TrueNAS", description, "myapp")

    ent_reg.async_update_entity_options.assert_not_called()


def test_reset_entity_unit_noop_when_unit_already_matches() -> None:
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_app_stats_memory"
    existing_entry = SimpleNamespace(
        options={"sensor": {"unit_of_measurement": UnitOfInformation.MEBIBYTES}}
    )
    ent_reg.async_get.return_value = existing_entry
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )

    _reset_entity_unit(ent_reg, "TrueNAS", description, "myapp")

    # Nothing to undo; only the one-off marker is recorded.
    ent_reg.async_update_entity_options.assert_called_once_with(
        "sensor.truenas_app_stats_memory", DOMAIN, {"unit_reset_done": True}
    )


def test_reset_entity_unit_keeps_other_integration_markers() -> None:
    """The one-off marker must not drop the unit marker of the same domain."""
    ent_reg = MagicMock(spec=er.EntityRegistry)
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_app_stats_memory"
    ent_reg.async_get.return_value = SimpleNamespace(
        options={
            "sensor": {"unit_of_measurement": "GiB"},
            DOMAIN: {"auto_unit": ""},
        }
    )
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )

    _reset_entity_unit(ent_reg, "TrueNAS", description, "myapp")

    assert ent_reg.async_update_entity_options.call_args_list[-1] == call(
        "sensor.truenas_app_stats_memory",
        DOMAIN,
        {"auto_unit": "", "unit_reset_done": True},
    )


def test_reset_entity_unit_only_records_marker_when_no_unit_is_set() -> None:
    ent_reg = MagicMock(spec=er.EntityRegistry)
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_app_stats_memory"
    ent_reg.async_get.return_value = SimpleNamespace(options={})
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )

    _reset_entity_unit(ent_reg, "TrueNAS", description, "myapp")

    ent_reg.async_update_entity_options.assert_called_once_with(
        "sensor.truenas_app_stats_memory", DOMAIN, {"unit_reset_done": True}
    )


def test_reset_entity_unit_noop_when_entry_missing() -> None:
    ent_reg = MagicMock(spec=er.EntityRegistry)
    ent_reg.async_get_entity_id.return_value = "sensor.truenas_app_stats_memory"
    ent_reg.async_get.return_value = None
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )

    _reset_entity_unit(ent_reg, "TrueNAS", description, "myapp")

    ent_reg.async_update_entity_options.assert_not_called()


def test_reset_entity_unit_noop_when_entity_missing() -> None:
    ent_reg = MagicMock()
    ent_reg.async_get_entity_id.return_value = None
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )

    _reset_entity_unit(ent_reg, "TrueNAS", description, "myapp")

    ent_reg.async_update_entity_options.assert_not_called()


def _registry_entry(unique_id: str, *, platform: str = DOMAIN, domain: str = "sensor"):
    return SimpleNamespace(unique_id=unique_id, platform=platform, domain=domain)


def test_reset_stale_forced_unit_resets_every_registered_entity() -> None:
    """The entities come from the registry, so the reset also reaches app-stat
    sensors whose coordinator data is still empty when the setup runs.
    """
    description = _desc(
        key="app_stats_memory",
        data_path="app_stats",
        data_reference="app_name",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )
    entry = _config_entry()
    ent_reg = MagicMock()
    entries = [
        _registry_entry("truenas-app_stats_memory-my-app"),
        _registry_entry("truenas-app_stats_memory-other"),
        # Not this description, another platform/domain, or a longer key.
        _registry_entry("truenas-app_stats_blkio_read-my-app"),
        _registry_entry("truenas-app_stats_memory-x", platform="other"),
        _registry_entry("truenas-app_stats_memory-y", domain="switch"),
        _registry_entry("truenas-app_stats_memory_extra-z"),
    ]

    with (
        patch.object(
            init_module.er, "async_entries_for_config_entry", return_value=entries
        ) as entries_mock,
        patch.object(init_module, "_reset_entity_unit") as reset_mock,
    ):
        _reset_stale_forced_unit(ent_reg, entry, "TrueNAS", description)

    entries_mock.assert_called_once_with(ent_reg, entry.entry_id)
    assert reset_mock.call_args_list == [
        call(ent_reg, "TrueNAS", description, "my-app"),
        call(ent_reg, "TrueNAS", description, "other"),
    ]


def test_reset_stale_forced_unit_handles_a_keyless_entity() -> None:
    description = _desc(
        key="app_stats_memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )
    ent_reg = MagicMock()

    with (
        patch.object(
            init_module.er,
            "async_entries_for_config_entry",
            return_value=[_registry_entry("truenas-app_stats_memory")],
        ),
        patch.object(init_module, "_reset_entity_unit") as reset_mock,
    ):
        _reset_stale_forced_unit(ent_reg, _config_entry(), "TrueNAS", description)

    reset_mock.assert_called_once_with(ent_reg, "TrueNAS", description, None)


class _UniqueIdRegistry:
    """Registry stand-in holding several sensor entities, looked up by unique_id."""

    def __init__(self, unique_ids: list[str], sensor_unit: str | None) -> None:
        self.options: dict[str, dict[str, dict[str, Any]]] = {
            uid: {"sensor": {"unit_of_measurement": sensor_unit}} if sensor_unit else {}
            for uid in unique_ids
        }
        self.queried: list[str] = []
        self.failing_sensor_writes = 0

    def entries(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(unique_id=uid, platform=DOMAIN, domain="sensor")
            for uid in self.options
        ]

    def async_get_entity_id(self, _domain: str, _platform: str, unique_id: str):
        self.queried.append(unique_id)
        return f"sensor.{unique_id}" if unique_id in self.options else None

    def async_get(self, entity_id: str) -> SimpleNamespace:
        stored = self.options[entity_id.removeprefix("sensor.")]
        return SimpleNamespace(
            options=MappingProxyType({k: dict(v) for k, v in stored.items()})
        )

    def async_update_entity_options(
        self, entity_id: str, domain: str, options: dict[str, Any]
    ) -> None:
        if domain == "sensor" and self.failing_sensor_writes:
            self.failing_sensor_writes -= 1
            raise RuntimeError("registry write failed")
        self.options[entity_id.removeprefix("sensor.")][domain] = dict(options)


def test_migration_resets_app_sensors_while_coordinator_data_is_empty() -> None:
    """End to end through the real migration: the app.stats data is still empty
    when the setup runs, yet a stale unit on an existing app sensor is cleared.
    """
    entry = _config_entry(options={"data_unit": "GiB"})
    identity = init_module.resolve_entry_identity(entry)
    # References with '-', '/' and mixed case must round-trip unchanged.
    unique_ids = [
        init_module.format_unique_id(identity, "app_stats_memory", "My-App/x"),
        init_module.format_unique_id(identity, "app_stats_blkio_read", "plain"),
    ]
    fake = _UniqueIdRegistry(unique_ids, "GiB")
    coordinator = MagicMock()
    coordinator.ds = {}

    with (
        patch.object(init_module.er, "async_get", return_value=fake),
        patch.object(
            init_module.er,
            "async_entries_for_config_entry",
            return_value=fake.entries(),
        ),
    ):
        _migrate_data_size_units(MagicMock(), entry, coordinator)

    assert set(fake.queried) >= set(unique_ids)
    for uid in unique_ids:
        assert fake.options[uid] == {DOMAIN: {"unit_reset_done": True}, "sensor": {}}


def test_reset_entity_unit_is_retried_after_a_failed_cleanup() -> None:
    """A failing clean-up leaves no done marker, so the next setup retries it."""
    description = _desc(
        key="app_stats_memory",
        data_attribute="memory",
        suggested_unit_of_measurement=UnitOfInformation.MEBIBYTES,
    )
    uid = init_module.format_unique_id("TrueNAS", description.key, "myapp")
    fake = _UniqueIdRegistry([uid], "GiB")
    fake.failing_sensor_writes = 1

    with pytest.raises(RuntimeError):
        _reset_entity_unit(fake, "TrueNAS", description, "myapp")  # type: ignore[arg-type]
    assert DOMAIN not in fake.options[uid]

    _reset_entity_unit(fake, "TrueNAS", description, "myapp")  # type: ignore[arg-type]

    assert fake.options[uid] == {DOMAIN: {"unit_reset_done": True}, "sensor": {}}


def test_fixed_unit_description_keys_are_no_prefix_of_another_key() -> None:
    """``_reset_stale_forced_unit`` matches unique_ids by ``<key>-`` prefix, which
    is only safe while no other key starts with ``<fixed key>-``."""
    fixed_keys = {
        d.key
        for d in SENSOR_TYPES
        if getattr(d, "device_class", None) == SensorDeviceClass.DATA_SIZE
        and d.suggested_unit_of_measurement not in GB_SCALED_UNITS
    }
    all_keys = {d.key for d in SENSOR_TYPES}

    assert fixed_keys
    assert not [
        key for key in all_keys for fixed in fixed_keys if key.startswith(f"{fixed}-")
    ]


# ---------------------------
#   _handle_keyless / _referenced_unique_ids
# ---------------------------
def test_handle_keyless_routes_to_live_bases_when_disabled() -> None:
    active: set[str] = set()
    live_bases: set[str] = set()
    _handle_keyless("truenas-uptime", True, active, live_bases)
    assert live_bases == {"truenas-uptime"}
    assert active == set()


def test_handle_keyless_routes_to_active_when_enabled() -> None:
    active: set[str] = set()
    live_bases: set[str] = set()
    _handle_keyless("truenas-uptime", False, active, live_bases)
    assert active == {"truenas-uptime"}
    assert live_bases == set()


def test_referenced_unique_ids_builds_ids_for_each_object() -> None:
    description = _desc(key="vm_status", data_reference="name", data_attribute="status")
    data = {
        "1": {"name": "vm1", "status": "RUNNING"},
        "2": {"name": "vm2", "status": "STOPPED"},
    }
    ids = _referenced_unique_ids("TrueNAS", description, data)
    assert ids == {
        init_module.format_unique_id("TrueNAS", "vm_status", "vm1"),
        init_module.format_unique_id("TrueNAS", "vm_status", "vm2"),
    }


def test_referenced_unique_ids_honors_exclude_when_requested() -> None:
    description = _desc(
        key="if_rx",
        data_reference="name",
        data_attribute="rx",
        data_exclude=("link_up", False),
    )
    data = {
        "eth0": {"name": "eth0", "rx": 1, "link_up": True},
        "eth1": {"name": "eth1", "rx": 2, "link_up": False},
    }
    ids = _referenced_unique_ids("TrueNAS", description, data, honor_exclude=True)
    assert ids == {init_module.format_unique_id("TrueNAS", "if_rx", "eth0")}


def test_referenced_unique_ids_ignores_exclude_when_not_honored() -> None:
    description = _desc(
        key="if_rx",
        data_reference="name",
        data_attribute="rx",
        data_exclude=("link_up", False),
    )
    data = {"eth1": {"name": "eth1", "rx": 2, "link_up": False}}
    ids = _referenced_unique_ids("TrueNAS", description, data, honor_exclude=False)
    assert ids == {init_module.format_unique_id("TrueNAS", "if_rx", "eth1")}


def test_referenced_unique_ids_falls_back_to_uid_when_reference_missing() -> None:
    description = _desc(key="vm_status", data_reference="name", data_attribute="status")
    data = {"1": {"status": "RUNNING"}}
    ids = _referenced_unique_ids("TrueNAS", description, data)
    assert ids == {init_module.format_unique_id("TrueNAS", "vm_status", "1")}


# ---------------------------
#   _build_disabled_data_paths
# ---------------------------
def test_build_disabled_data_paths_returns_paths_of_unmonitored_groups() -> None:
    monitored = [
        g for g in init_module.DEFAULT_MONITORED_GROUPS if g != MONITOR_GROUP_VMS
    ]
    disabled = _build_disabled_data_paths(monitored)
    assert "vm" in disabled
    assert "container" not in disabled


def test_build_disabled_data_paths_empty_when_all_monitored() -> None:
    disabled = _build_disabled_data_paths(init_module.DEFAULT_MONITORED_GROUPS)
    assert disabled == set()


# ---------------------------
#   _process_static_description
# ---------------------------
def test_process_static_description_keyless_enabled() -> None:
    description = _desc(
        key="uptime", data_path="system_info", data_attribute="uptime_seconds"
    )
    active: set[str] = set()
    live_bases: set[str] = set()
    _process_static_description(
        "TrueNAS", description, set(), False, active, live_bases, {"system_info": {}}
    )
    assert active == {init_module.format_unique_id("TrueNAS", "uptime")}


def test_process_static_description_keyless_disabled_group() -> None:
    description = _desc(key="vm_count", data_path="vm", data_attribute="count")
    active: set[str] = set()
    live_bases: set[str] = set()
    _process_static_description(
        "TrueNAS", description, {"vm"}, False, active, live_bases, {}
    )
    assert live_bases == {init_module.format_unique_id("TrueNAS", "vm_count")}
    assert active == set()


def test_process_static_description_referenced_no_data_and_enabled_returns_early() -> (
    None
):
    description = _desc(key="vm_status", data_path="vm", data_reference="name")
    active: set[str] = set()
    live_bases: set[str] = set()
    _process_static_description(
        "TrueNAS", description, set(), False, active, live_bases, {"vm": {}}
    )
    assert active == set()
    assert live_bases == set()


def test_process_static_description_referenced_with_data() -> None:
    description = _desc(key="vm_status", data_path="vm", data_reference="name")
    active: set[str] = set()
    live_bases: set[str] = set()
    data = {"vm": {"1": {"name": "vm1"}}}
    _process_static_description(
        "TrueNAS", description, set(), False, active, live_bases, data
    )
    assert active == {init_module.format_unique_id("TrueNAS", "vm_status", "vm1")}
    assert live_bases == {init_module.format_unique_id("TrueNAS", "vm_status")}


def test_process_static_description_referenced_disabled_group_keeps_live_base() -> None:
    description = _desc(key="vm_status", data_path="vm", data_reference="name")
    active: set[str] = set()
    live_bases: set[str] = set()
    data = {"vm": {"1": {"name": "vm1"}}}
    _process_static_description(
        "TrueNAS", description, {"vm"}, False, active, live_bases, data
    )
    assert active == set()
    assert live_bases == {init_module.format_unique_id("TrueNAS", "vm_status")}


# ---------------------------
#   _process_dynamic_description
# ---------------------------
def test_process_dynamic_description_ignores_static_description() -> None:
    description = _desc(key="uptime", data_path="system_info")
    active, live_bases = _process_dynamic_description(
        "TrueNAS", description, {}, False, set()
    )
    assert active == set()
    assert live_bases == set()


def test_process_dynamic_description_disabled_group_returns_live_base_only() -> None:
    description = _desc(
        key="app_stats",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
    )
    active, live_bases = _process_dynamic_description(
        "TrueNAS",
        description,
        {"app_stats": {"a": {"app_name": "a"}}},
        False,
        {"app_stats"},
    )
    assert active == set()
    assert live_bases == {init_module.format_unique_id("TrueNAS", "app_stats")}


def test_process_dynamic_description_no_reference_or_composite() -> None:
    description = _desc(key="app_stats", data_path="app_stats", data_dynamic_keys=True)
    active, live_bases = _process_dynamic_description(
        "TrueNAS", description, {"app_stats": {"a": {}}}, False, set()
    )
    assert active == set()
    assert live_bases == {init_module.format_unique_id("TrueNAS", "app_stats")}


def test_process_dynamic_description_with_reference() -> None:
    description = _desc(
        key="app_stats",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
    )
    data = {"app_stats": {"a": {"app_name": "myapp"}}}
    active, live_bases = _process_dynamic_description(
        "TrueNAS", description, data, False, set()
    )
    assert active == {init_module.format_unique_id("TrueNAS", "app_stats", "myapp")}


def test_process_dynamic_description_with_composite_references() -> None:
    description = _desc(
        key="app_net",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="interface_name",
        data_composite_references=("networks", "interface_name"),
    )
    data = {"app_stats": {"a": {"networks": [{"interface_name": "eth0"}]}}}
    active, live_bases = _process_dynamic_description(
        "TrueNAS", description, data, False, set()
    )
    assert active == {init_module.format_unique_id("TrueNAS", "app_net", "a::eth0")}


def test_process_dynamic_description_empty_sub_data_reports_no_live_base() -> None:
    """A momentarily empty domain must not be reported as live.

    "Live base with nothing active" means "every entity below it is an orphan",
    so returning the base here deleted all app_stats entities from the registry
    on every restart -- app.stats is simply not populated yet on the first poll.
    """
    description = _desc(
        key="app_stats",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
    )
    active, live_bases = _process_dynamic_description(
        "TrueNAS", description, {"app_stats": {}}, False, set()
    )
    assert active == set()
    assert live_bases == set()


def test_process_dynamic_description_missing_data_path_reports_no_live_base() -> None:
    """Same rule when the domain key is absent altogether, not just empty."""
    description = _desc(
        key="app_stats",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
    )
    active, live_bases = _process_dynamic_description(
        "TrueNAS", description, {}, False, set()
    )
    assert active == set()
    assert live_bases == set()


def test_process_dynamic_description_app_stats_standard_uses_known_app_names() -> None:
    """Standard (non-network) app_stats sensors are now eagerly created from
    get_known_app_names() -- see sensor.py's _discover_app_stats -- rather
    than from app_stats data, so cleanup must judge them the same way, even
    while app_stats itself is still empty (the restart warm-up gap). Without
    this, every eagerly created sensor without its own app_stats entry yet
    would be treated as an orphan and deleted+recreated on every poll.
    """
    description = _desc(
        key="app_stats_cpu",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
        func="TrueNASAppStatsSensor",
    )
    active, live_bases = _process_dynamic_description(
        "TrueNAS",
        description,
        {"app_stats": {}},
        False,
        set(),
        {"plex"},
    )
    assert active == {init_module.format_unique_id("TrueNAS", "app_stats_cpu", "plex")}
    assert live_bases == {init_module.format_unique_id("TrueNAS", "app_stats_cpu")}


def test_process_dynamic_description_app_stats_standard_no_known_names() -> None:
    """Mirrors the empty-sub_data rule: no known apps yet must not wipe the
    registry (e.g. ds["app"] not populated yet, or genuinely zero apps)."""
    description = _desc(
        key="app_stats_cpu",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
        func="TrueNASAppStatsSensor",
    )
    active, live_bases = _process_dynamic_description(
        "TrueNAS", description, {"app_stats": {}}, False, set(), set()
    )
    assert active == set()
    assert live_bases == set()


def test_process_dynamic_description_app_stats_network_still_uses_app_stats_data() -> (
    None
):
    """Network app_stats sensors (data_composite_references set) are
    explicitly out of scope for the eager-creation fix and must keep using
    app_stats data, not known_app_names, even though they also carry
    func="TrueNASAppStatsSensor"."""
    description = _desc(
        key="app_stats_network_rx",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="interface_name",
        data_composite_references=("networks", "interface_name"),
        func="TrueNASAppStatsSensor",
    )
    data = {"app_stats": {"plex": {"networks": [{"interface_name": "eth0"}]}}}
    active, live_bases = _process_dynamic_description(
        "TrueNAS", description, data, False, set(), {"plex", "other"}
    )
    assert active == {
        init_module.format_unique_id("TrueNAS", "app_stats_network_rx", "plex::eth0")
    }
    assert live_bases == {
        init_module.format_unique_id("TrueNAS", "app_stats_network_rx")
    }


# ---------------------------
#   _collect_active_unique_ids (integration of the helpers above)
# ---------------------------
def test_collect_active_unique_ids_combines_static_and_dynamic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    static_desc = _desc(
        key="uptime", data_path="system_info", data_attribute="uptime_seconds"
    )
    dynamic_desc = _desc(
        key="app_stats",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
    )
    monkeypatch.setattr(init_module, "_ALL_DESCRIPTIONS", (static_desc, dynamic_desc))

    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    coordinator.data = {
        "system_info": {},
        "app_stats": {"a": {"app_name": "myapp"}},
    }

    active, live_bases = _collect_active_unique_ids("TrueNAS", coordinator)

    assert init_module.format_unique_id("TrueNAS", "uptime") in active
    assert init_module.format_unique_id("TrueNAS", "app_stats", "myapp") in active
    assert init_module.format_unique_id("TrueNAS", "app_stats") in live_bases


def test_collect_active_unique_ids_app_stats_standard_survives_partial_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard for the eager-discovery/cleanup desync: once ANY app
    has a real app_stats entry, the domain's live_base becomes non-empty, so
    every unique_id under it not in ``active`` is deleted as an orphan. Before
    known_app_names was wired in here, a standard app_stats sensor eagerly
    created (per sensor.py's _discover_app_stats) for an app that doesn't
    have its own app_stats entry yet would be judged solely against
    app_stats data -- not present -- and be deleted, then recreated by
    discovery on the very next poll, forever oscillating.
    """
    dynamic_desc = _desc(
        key="app_stats_cpu",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
        func="TrueNASAppStatsSensor",
    )
    monkeypatch.setattr(init_module, "_ALL_DESCRIPTIONS", (dynamic_desc,))

    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    # "plex" already has a real app_stats entry; "idle_app" is installed
    # (known via ds["app"]/get_known_app_names()) but hasn't sent its first
    # app.stats event yet -- exactly the eagerly-created-but-dataless case.
    coordinator.data = {"app_stats": {"plex": {"app_name": "plex"}}}
    coordinator.get_known_app_names.return_value = {"plex", "idle_app"}

    active, live_bases = _collect_active_unique_ids("TrueNAS", coordinator)

    assert active == {
        init_module.format_unique_id("TrueNAS", "app_stats_cpu", "plex"),
        init_module.format_unique_id("TrueNAS", "app_stats_cpu", "idle_app"),
    }
    assert init_module.format_unique_id("TrueNAS", "app_stats_cpu") in live_bases


def test_collect_active_unique_ids_empty_dynamic_domain_yields_no_live_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty dynamic domain leaves cleanup nothing to match against.

    Regression guard for the restart wipe: with an empty ``app_stats`` payload
    the collected result must contain neither active ids nor a live base, so
    ``_cleanup_orphaned_entities`` keeps the existing registry entries.
    """
    dynamic_desc = _desc(
        key="app_stats",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_reference="app_name",
    )
    monkeypatch.setattr(init_module, "_ALL_DESCRIPTIONS", (dynamic_desc,))

    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    coordinator.data = {"app_stats": {}}

    active, live_bases = _collect_active_unique_ids("TrueNAS", coordinator)

    assert active == set()
    assert live_bases == set()


def test_collect_active_unique_ids_honors_behavior_toggle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    description = _desc(
        key="if_rx",
        data_path="interface",
        data_reference="name",
        data_attribute="rx",
        data_exclude=("link_up", False),
    )
    monkeypatch.setattr(init_module, "_ALL_DESCRIPTIONS", (description,))

    coordinator = MagicMock()
    coordinator.config_entry.options = {
        init_module.CONF_BEHAVIORS: [init_module.BEHAVIOR_REMOVE_INACTIVE_NIC]
    }
    coordinator.data = {
        "interface": {"eth1": {"name": "eth1", "rx": 1, "link_up": False}}
    }

    active, _ = _collect_active_unique_ids("TrueNAS", coordinator)
    assert active == set()


# ---------------------------
#   _resolve_config_entry / _require_config_entry
# ---------------------------
def test_resolve_config_entry_by_explicit_id() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="entry1")
    hass.config_entries.async_entries.return_value = [entry]

    resolved, error = _resolve_config_entry(hass, "entry1")
    assert resolved is entry
    assert error == {}


def test_resolve_config_entry_by_explicit_id_skips_non_matching_entries() -> None:
    hass = MagicMock()
    entry1 = _config_entry(entry_id="e1")
    entry2 = _config_entry(entry_id="e2")
    hass.config_entries.async_entries.return_value = [entry1, entry2]

    resolved, error = _resolve_config_entry(hass, "e2")
    assert resolved is entry2
    assert error == {}


def test_resolve_config_entry_explicit_id_not_loaded() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="entry1")
    entry.state = init_module.ConfigEntryState.NOT_LOADED
    hass.config_entries.async_entries.return_value = [entry]

    resolved, error = _resolve_config_entry(hass, "entry1")
    assert resolved is None
    assert "not loaded" in error["error"]


def test_resolve_config_entry_explicit_id_not_found() -> None:
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = []
    resolved, error = _resolve_config_entry(hass, "missing")
    assert resolved is None
    assert "not found" in error["error"]


def test_resolve_config_entry_no_entries_loaded() -> None:
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = []
    resolved, error = _resolve_config_entry(hass, None)
    assert resolved is None
    assert "No TrueNAS instances" in error["error"]


def test_resolve_config_entry_multiple_loaded_without_id() -> None:
    hass = MagicMock()
    entry1 = _config_entry(entry_id="e1")
    entry2 = _config_entry(entry_id="e2")
    hass.config_entries.async_entries.return_value = [entry1, entry2]
    resolved, error = _resolve_config_entry(hass, None)
    assert resolved is None
    assert "Multiple TrueNAS instances" in error["error"]


def test_resolve_config_entry_single_loaded_without_id() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    hass.config_entries.async_entries.return_value = [entry]
    resolved, error = _resolve_config_entry(hass, None)
    assert resolved is entry
    assert error == {}


def test_require_config_entry_raises_on_error() -> None:
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = []
    with pytest.raises(ServiceValidationError):
        _require_config_entry(hass, None)


def test_require_config_entry_returns_entry_on_success() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    hass.config_entries.async_entries.return_value = [entry]
    assert _require_config_entry(hass, "e1") is entry


# ---------------------------
#   Alert / passphrase service handlers
# ---------------------------
async def test_handle_alert_list_returns_all_when_error() -> None:
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = []
    call = SimpleNamespace(data={})
    result = await _handle_alert_list(hass, call)
    assert result["alerts"] == []
    assert "error" in result


async def test_handle_alert_list_filters_default_properties() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = SimpleNamespace(
        api=SimpleNamespace(
            query=AsyncMock(
                return_value=[
                    {"uuid": "u1", "level": "WARNING", "formatted": "msg", "extra": "x"}
                ]
            )
        )
    )
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={})

    result = await _handle_alert_list(hass, call)

    # DEFAULT_ALERT_PROPERTIES is "uuid,formatted" -- level/extra are dropped.
    assert result["alerts"] == [{"uuid": "u1", "formatted": "msg"}]


async def test_handle_alert_list_returns_raw_with_wildcard() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    raw_alerts = [{"uuid": "u1", "level": "WARNING"}]
    entry.runtime_data = SimpleNamespace(
        api=SimpleNamespace(query=AsyncMock(return_value=raw_alerts))
    )
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={SERVICE_ALERT_PROPERTIES: "*"})

    result = await _handle_alert_list(hass, call)
    assert result == {"alerts": raw_alerts}


async def test_handle_alert_list_malformed_response() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = SimpleNamespace(
        api=SimpleNamespace(query=AsyncMock(return_value=None))
    )
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={})

    result = await _handle_alert_list(hass, call)
    assert result["alerts"] == []
    assert "error" in result


async def test_handle_alert_dismiss_requires_uuid() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = MagicMock()
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={})

    with pytest.raises(ServiceValidationError) as exc_info:
        await _handle_alert_dismiss(hass, call)
    assert exc_info.value.translation_key == "missing_alert_uuid"
    assert exc_info.value.translation_placeholders == {"action": "dismiss"}


async def test_handle_alert_dismiss_calls_alert_action() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = MagicMock()
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={SERVICE_ALERT_UUID: "u1"})

    with patch.object(init_module, "alert_action", new=AsyncMock()) as action_mock:
        await _handle_alert_dismiss(hass, call)

    action_mock.assert_awaited_once_with(entry.runtime_data, "u1", "dismiss")


async def test_handle_alert_restore_calls_alert_action() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = MagicMock()
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={SERVICE_ALERT_UUID: "u1"})

    with patch.object(init_module, "alert_action", new=AsyncMock()) as action_mock:
        await _handle_alert_restore(hass, call)

    action_mock.assert_awaited_once_with(entry.runtime_data, "u1", "restore")


async def test_handle_alert_restore_requires_uuid() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = MagicMock()
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={})

    with pytest.raises(ServiceValidationError) as exc_info:
        await _handle_alert_restore(hass, call)
    assert exc_info.value.translation_key == "missing_alert_uuid"
    assert exc_info.value.translation_placeholders == {"action": "restore"}


async def test_handle_passphrase_remove_requires_path() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={SERVICE_PASSPHRASE_DATASET_PATH: "  "})

    with pytest.raises(ServiceValidationError) as exc_info:
        await _handle_passphrase_remove(hass, call)
    assert exc_info.value.translation_key == "missing_dataset_path"


async def test_handle_passphrase_remove_requires_existing_entry() -> None:
    hass = MagicMock()
    entry = _config_entry(entry_id="e1", data={CONF_DATASET_PASSPHRASES: {}})
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={SERVICE_PASSPHRASE_DATASET_PATH: "tank/data"})

    with pytest.raises(ServiceValidationError) as exc_info:
        await _handle_passphrase_remove(hass, call)
    assert exc_info.value.translation_key == "passphrase_not_found"
    assert exc_info.value.translation_placeholders == {"dataset": "tank/data"}


async def test_handle_passphrase_remove_deletes_entry() -> None:
    hass = MagicMock()
    entry = _config_entry(
        entry_id="e1",
        data={CONF_DATASET_PASSPHRASES: {"tank/data": "secret", "tank/other": "x"}},
    )
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={SERVICE_PASSPHRASE_DATASET_PATH: "tank/data"})

    await _handle_passphrase_remove(hass, call)

    _, kwargs = hass.config_entries.async_update_entry.call_args
    assert "tank/data" not in kwargs["data"][CONF_DATASET_PASSPHRASES]
    assert "tank/other" in kwargs["data"][CONF_DATASET_PASSPHRASES]


async def test_handle_passphrase_list_returns_sorted_dataset_names() -> None:
    hass = MagicMock()
    entry = _config_entry(
        entry_id="e1", data={CONF_DATASET_PASSPHRASES: {"tank/b": "x", "tank/a": "y"}}
    )
    hass.config_entries.async_entries.return_value = [entry]
    call = SimpleNamespace(data={})

    result = await _handle_passphrase_list(hass, call)
    assert result == {"datasets": ["tank/a", "tank/b"]}


async def test_handle_passphrase_list_error_when_no_entry() -> None:
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = []
    call = SimpleNamespace(data={})

    result = await _handle_passphrase_list(hass, call)
    assert result["datasets"] == []
    assert "error" in result


# ---------------------------
#   async_setup
# ---------------------------
async def test_async_setup_registers_all_services() -> None:
    hass = MagicMock()
    result = await async_setup(hass, {})
    assert result is True
    assert hass.services.async_register.call_count == 5


# ---------------------------
#   async_setup_entry / async_unload_entry
# ---------------------------
async def test_async_setup_entry_wires_coordinator_and_platforms() -> None:
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry = _config_entry(entry_id="e1")
    entry.async_on_unload = MagicMock()

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    coordinator.async_add_listener = MagicMock(return_value=MagicMock())

    with (
        patch.object(init_module, "TrueNASCoordinator", return_value=coordinator),
        patch.object(
            init_module, "async_adopt_legacy_entities", new=AsyncMock(return_value=[])
        ),
        patch.object(init_module, "_migrate_data_size_units") as migrate_mock,
        patch.object(init_module, "_cleanup_orphaned_entities") as cleanup_mock,
        patch.object(init_module, "finalize_legacy_adoption") as finalize_mock,
        patch.object(init_module, "async_notify_migration_result") as notify_mock,
        patch.object(init_module, "register_system_device") as register_device_mock,
    ):
        result = await async_setup_entry(hass, entry)

    assert result is True
    assert entry.runtime_data is coordinator
    coordinator.async_config_entry_first_refresh.assert_awaited_once()
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()
    migrate_mock.assert_called_once()
    cleanup_mock.assert_called_once()
    finalize_mock.assert_called_once()
    notify_mock.assert_called_once()
    register_device_mock.assert_called_once_with(hass, entry, coordinator)
    assert coordinator.system_device_id is register_device_mock.return_value


async def test_async_setup_entry_registers_system_device_before_cleanup() -> None:
    """Cleanup must already know the System device id (#196).

    ``_cleanup_orphaned_entities`` exempts ``coordinator.system_device_id``
    from empty-device removal. On a fresh install the System device has no
    entities yet, so if cleanup ran before registration (or saw a stale id)
    it would delete the device and break every via_device_id link to it.
    """
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry = _config_entry(entry_id="e1")
    entry.async_on_unload = MagicMock()

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    coordinator.async_add_listener = MagicMock(return_value=MagicMock())
    coordinator.system_device_id = None
    seen_by_cleanup: list[Any] = []

    with (
        patch.object(init_module, "TrueNASCoordinator", return_value=coordinator),
        patch.object(
            init_module, "async_adopt_legacy_entities", new=AsyncMock(return_value=[])
        ),
        patch.object(init_module, "_migrate_data_size_units"),
        patch.object(
            init_module,
            "_cleanup_orphaned_entities",
            side_effect=lambda _h, _e, coord: seen_by_cleanup.append(
                coord.system_device_id
            ),
        ),
        patch.object(init_module, "finalize_legacy_adoption"),
        patch.object(init_module, "async_notify_migration_result"),
        patch.object(
            init_module, "register_system_device", return_value="system-device-id"
        ),
    ):
        await async_setup_entry(hass, entry)

    assert seen_by_cleanup == ["system-device-id"]


async def test_async_setup_entry_closes_api_on_first_refresh_failure() -> None:
    """A failed first refresh must close the websocket, not leak it.

    ``runtime_data`` is only set after first refresh succeeds, so
    ``async_unload_entry`` can't find the coordinator to close it on retry --
    the setup path itself must close the connection it opened.
    """
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock(
        side_effect=ConfigEntryNotReady("unreachable")
    )
    order: list[str] = []
    coordinator.stop_snapshot_cleanup = AsyncMock(
        side_effect=lambda: order.append("stop_cleanup")
    )
    coordinator.api = SimpleNamespace(
        close=AsyncMock(side_effect=lambda: order.append("close"))
    )

    with (
        patch.object(init_module, "TrueNASCoordinator", return_value=coordinator),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)

    coordinator.api.close.assert_awaited_once()
    # The clean-up task must be gone before the connection it uses is closed.
    assert order == ["stop_cleanup", "close"]
    assert not hasattr(entry, "runtime_data")


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ConfigEntryAuthFailed("bad key"), id="rejected-key"),
        pytest.param(asyncio.CancelledError(), id="cancelled-setup"),
    ],
)
async def test_async_setup_entry_tears_down_on_any_first_refresh_exit(
    error: BaseException,
) -> None:
    """Not only ConfigEntryNotReady: a rejected key or a cancelled setup also
    ends the first refresh, and must stop the clean-up and close the API.
    """
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock(side_effect=error)
    order: list[str] = []
    coordinator.stop_snapshot_cleanup = AsyncMock(
        side_effect=lambda: order.append("stop_cleanup")
    )
    coordinator.api = SimpleNamespace(
        close=AsyncMock(side_effect=lambda: order.append("close"))
    )

    with (
        patch.object(init_module, "TrueNASCoordinator", return_value=coordinator),
        pytest.raises(type(error)),
    ):
        await async_setup_entry(hass, entry)

    assert order == ["stop_cleanup", "close"]
    assert not hasattr(entry, "runtime_data")


async def test_async_setup_entry_closes_api_even_if_stopping_cleanup_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing clean-up stop must neither skip close() nor mask the retry.

    The failure is logged as a stop error, not as a close error.
    """
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock(
        side_effect=ConfigEntryNotReady("unreachable")
    )
    coordinator.stop_snapshot_cleanup = AsyncMock(side_effect=RuntimeError("boom"))
    coordinator.api = SimpleNamespace(close=AsyncMock())

    with (
        patch.object(init_module, "TrueNASCoordinator", return_value=coordinator),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)

    coordinator.api.close.assert_awaited_once()
    assert "Error stopping the snapshot clean-up" in caplog.text
    assert "Error closing TrueNAS connection" not in caplog.text
    assert not hasattr(entry, "runtime_data")


async def test_async_setup_entry_cancelled_stop_is_not_replaced_by_close_error() -> (
    None
):
    """A cancellation while stopping the clean-up still closes the API.

    Even when close() then raises, the CancelledError must reach Home Assistant
    instead of being swallowed into a ConfigEntryNotReady retry.
    """
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock(
        side_effect=ConfigEntryNotReady("unreachable")
    )
    coordinator.stop_snapshot_cleanup = AsyncMock(side_effect=asyncio.CancelledError)
    coordinator.api = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("x")))

    with (
        patch.object(init_module, "TrueNASCoordinator", return_value=coordinator),
        pytest.raises(asyncio.CancelledError),
    ):
        await async_setup_entry(hass, entry)

    coordinator.api.close.assert_awaited_once()
    assert not hasattr(entry, "runtime_data")


async def test_async_setup_entry_first_refresh_failure_survives_close_error() -> None:
    """A close() failure during cleanup must not mask ConfigEntryNotReady.

    Swallowing the original exception in favor of whatever close() raises
    would turn a retryable failure into a hard setup error.
    """
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock(
        side_effect=ConfigEntryNotReady("unreachable")
    )
    coordinator.stop_snapshot_cleanup = AsyncMock()
    coordinator.api = SimpleNamespace(
        close=AsyncMock(side_effect=RuntimeError("teardown boom"))
    )

    with (
        patch.object(init_module, "TrueNASCoordinator", return_value=coordinator),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)

    coordinator.api.close.assert_awaited_once()
    assert not hasattr(entry, "runtime_data")


async def test_async_setup_entry_unusable_host_error_passes_through() -> None:
    """The coordinator's ConfigEntryError for a rejected host reaches Home Assistant.

    The coordinator is built before the first-refresh ``try``, so no connection
    exists to close; the error must neither be swallowed nor turned into a
    retryable ConfigEntryNotReady, and no ``runtime_data`` may be set.
    """
    hass = MagicMock()
    entry = _config_entry(entry_id="e1")
    error = ConfigEntryError(translation_domain="truenas_ce", translation_key="x")

    with (
        patch.object(init_module, "TrueNASCoordinator", side_effect=error),
        pytest.raises(ConfigEntryError) as excinfo,
    ):
        await async_setup_entry(hass, entry)

    assert excinfo.value is error
    assert not hasattr(entry, "runtime_data")


async def test_async_setup_entry_refresh_listener_dispatches_update_signal() -> None:
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry = _config_entry(entry_id="e1")
    entry.async_on_unload = MagicMock()

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    coordinator.async_add_listener = MagicMock(return_value=MagicMock())

    with (
        patch.object(init_module, "TrueNASCoordinator", return_value=coordinator),
        patch.object(
            init_module, "async_adopt_legacy_entities", new=AsyncMock(return_value=[])
        ),
        patch.object(init_module, "_migrate_data_size_units"),
        patch.object(init_module, "_cleanup_orphaned_entities"),
        patch.object(init_module, "finalize_legacy_adoption"),
        patch.object(init_module, "async_notify_migration_result"),
        patch.object(init_module, "register_system_device"),
        patch.object(init_module, "async_dispatcher_send") as dispatch_mock,
    ):
        await async_setup_entry(hass, entry)
        refresh_callback = coordinator.async_add_listener.call_args.args[0]
        refresh_callback()

    dispatch_mock.assert_called_once_with(
        hass, init_module.SIGNAL_UPDATE_SENSORS, coordinator
    )


async def test_async_remove_entry_withdraws_the_entry_issues() -> None:
    """Home Assistant before 2026.11 would keep the issues of a removed entry."""
    hass = MagicMock()

    with patch.object(init_module.ir, "async_delete_issue") as delete_mock:
        await async_remove_entry(hass, _config_entry(entry_id="e1"))

    # The legacy_entry_orphaned issue is deliberately absent: it outlives the entry.
    assert delete_mock.call_count == 3
    delete_mock.assert_has_calls(
        [
            call(hass, DOMAIN, "username_unknown_e1"),
            call(hass, DOMAIN, "statistics_orphaned_e1"),
            call(hass, DOMAIN, "migration_rollback_available_e1"),
        ],
        any_order=True,
    )


async def test_async_unload_entry_stops_coordinator_on_success() -> None:
    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = _config_entry(entry_id="e1")

    calls: list[str] = []
    coordinator = SimpleNamespace(
        withdraw_statistics_issue_if_spook=MagicMock(),
        stop_snapshot_cleanup=AsyncMock(side_effect=lambda: calls.append("cleanup")),
        stop_app_stats=AsyncMock(),
        stop_alerts=AsyncMock(),
        stop_service_push=AsyncMock(),
        stop_pool_push=AsyncMock(),
        stop_cloudsync_push=AsyncMock(),
        stop_replication_push=AsyncMock(),
        stop_rsync_push=AsyncMock(),
        stop_vm_push=AsyncMock(),
        stop_container_push=AsyncMock(),
        stop_app_push=AsyncMock(),
        api=SimpleNamespace(close=AsyncMock(side_effect=lambda: calls.append("close"))),
    )
    entry.runtime_data = coordinator

    with patch.object(init_module, "get_truenas_coordinator", return_value=coordinator):
        result = await async_unload_entry(hass, entry)

    assert result is True
    assert calls == ["cleanup", "close"]  # no deletion on a closing connection
    coordinator.stop_app_stats.assert_awaited_once()
    coordinator.stop_alerts.assert_awaited_once()
    coordinator.stop_service_push.assert_awaited_once()
    coordinator.stop_pool_push.assert_awaited_once()
    coordinator.stop_cloudsync_push.assert_awaited_once()
    coordinator.stop_replication_push.assert_awaited_once()
    coordinator.stop_rsync_push.assert_awaited_once()
    coordinator.stop_vm_push.assert_awaited_once()
    coordinator.stop_container_push.assert_awaited_once()
    coordinator.stop_app_push.assert_awaited_once()
    coordinator.api.close.assert_awaited_once()
    assert not hasattr(entry, "runtime_data")


_UNLOAD_STOPS = (
    "stop_snapshot_cleanup",
    "stop_app_stats",
    "stop_alerts",
    "stop_service_push",
    "stop_pool_push",
    "stop_cloudsync_push",
    "stop_replication_push",
    "stop_rsync_push",
    "stop_vm_push",
    "stop_container_push",
    "stop_app_push",
)


def _stoppable_coordinator(**failing: Any) -> SimpleNamespace:
    """A coordinator whose stops and ``api.close`` are mocks (``failing``: effects)."""
    coordinator = SimpleNamespace(
        api=SimpleNamespace(close=AsyncMock(side_effect=failing.pop("close", None))),
        withdraw_statistics_issue_if_spook=MagicMock(),
    )
    for name in _UNLOAD_STOPS:
        stop = AsyncMock(side_effect=failing.pop(name, None))
        stop.__name__ = name  # bound methods have one; the log line names the step
        setattr(coordinator, name, stop)
    return coordinator


async def test_async_unload_entry_calls_statistics_issue_withdrawal() -> None:
    coordinator = _stoppable_coordinator()
    await _unload_with(coordinator)
    coordinator.withdraw_statistics_issue_if_spook.assert_called_once()


async def test_async_unload_entry_survives_a_failing_withdrawal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing withdrawal is logged, not raised, and skips no cleanup step."""
    coordinator = _stoppable_coordinator()
    coordinator.withdraw_statistics_issue_if_spook.side_effect = RuntimeError("ir")
    assert await _unload_with(coordinator) is True
    _assert_every_unload_step_ran(coordinator)
    coordinator.withdraw_statistics_issue_if_spook.assert_called_once()
    assert "Could not withdraw the statistics repair for entry e1" in caplog.text


async def test_async_unload_entry_withdraws_statistics_issue_when_cancelled() -> None:
    """A cancelled stop still withdraws the issue, and the cancellation propagates."""
    coordinator = _stoppable_coordinator(stop_alerts=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await _unload_with(coordinator)
    coordinator.withdraw_statistics_issue_if_spook.assert_called_once()


async def test_async_unload_entry_keeps_cancellation_when_withdrawal_fails() -> None:
    coordinator = _stoppable_coordinator(stop_alerts=asyncio.CancelledError)
    coordinator.withdraw_statistics_issue_if_spook.side_effect = RuntimeError("ir")
    with pytest.raises(asyncio.CancelledError):
        await _unload_with(coordinator)
    _assert_every_unload_step_ran(coordinator)
    coordinator.withdraw_statistics_issue_if_spook.assert_called_once()


async def _unload_with(coordinator: SimpleNamespace) -> bool:
    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = coordinator
    with patch.object(init_module, "get_truenas_coordinator", return_value=coordinator):
        return await async_unload_entry(hass, entry)


def _assert_every_unload_step_ran(coordinator: SimpleNamespace) -> None:
    for name in _UNLOAD_STOPS:
        getattr(coordinator, name).assert_awaited_once()
    coordinator.api.close.assert_awaited_once()


async def test_async_unload_entry_stops_in_order_and_closes_last() -> None:
    """The close comes last: unsubscribes still go out over a live connection."""
    calls: list[str] = []
    coordinator = _stoppable_coordinator()
    for name in _UNLOAD_STOPS:
        getattr(coordinator, name).side_effect = functools.partial(calls.append, name)
    coordinator.api.close.side_effect = functools.partial(calls.append, "close")

    assert await _unload_with(coordinator) is True

    assert calls == [*_UNLOAD_STOPS, "close"]


@pytest.mark.parametrize("step", [*_UNLOAD_STOPS, "close"])
async def test_async_unload_entry_finishes_the_teardown_when_cancelled(
    step: str,
) -> None:
    """A cancel at any step must not skip the other stops or the close."""
    coordinator = _stoppable_coordinator(**{step: asyncio.CancelledError})

    with pytest.raises(asyncio.CancelledError):
        await _unload_with(coordinator)

    _assert_every_unload_step_ran(coordinator)


async def test_async_unload_entry_finishes_the_teardown_after_a_failing_stop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator = _stoppable_coordinator(stop_alerts=RuntimeError("boom"))

    assert await _unload_with(coordinator) is True

    _assert_every_unload_step_ran(coordinator)
    assert "stop_alerts" in caplog.text


async def test_async_unload_entry_logs_a_failing_close_and_cancel_still_wins(
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator = _stoppable_coordinator(
        stop_snapshot_cleanup=asyncio.CancelledError, close=OSError("gone")
    )

    # The close error must not replace the cancellation.
    with pytest.raises(asyncio.CancelledError):
        await _unload_with(coordinator)

    _assert_every_unload_step_ran(coordinator)
    assert "gone" in caplog.text


async def test_async_unload_entry_drops_the_entry_state_when_cancelled() -> None:
    """After a cancelled teardown runtime_data and the marker are dropped too."""
    coordinator = _stoppable_coordinator(stop_snapshot_cleanup=asyncio.CancelledError)
    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = coordinator

    with (
        patch.object(init_module, "get_truenas_coordinator", return_value=coordinator),
        patch.object(init_module, "clear_persisted_connection_failing") as clear,
        pytest.raises(asyncio.CancelledError),
    ):
        await async_unload_entry(hass, entry)

    assert not hasattr(entry, "runtime_data")
    clear.assert_called_once_with(hass, "e1")


async def test_async_unload_entry_clears_persisted_connection_failing() -> None:
    """Unloading a LOADED entry frees its persisted _connection_failing marker.

    This is the best-effort hygiene path only: it covers reload/removal of an
    entry that is actually LOADED. It is NOT what prevents a stale marker
    from surviving a reconfigure of an entry stuck in SETUP_RETRY -- Home
    Assistant's ConfigEntry.async_unload skips async_unload_entry entirely in
    that state, so that case is instead handled by the fingerprint check in
    coordinator._seed_connection_failing. See
    coordinator.clear_persisted_connection_failing's docstring.
    """
    marker_key = coordinator_module._DATA_CONNECTION_FAILING
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_unload_platforms=AsyncMock(return_value=True)
        ),
        data={
            DOMAIN: {
                marker_key: {
                    "e1": ("fingerprint-e1", "ERR_LOST_QUERY"),
                    "other-entry": ("fp-2", "ERR_LOST_LOGIN"),
                }
            }
        },
    )
    entry = _config_entry(entry_id="e1")

    with patch.object(init_module, "get_truenas_coordinator", return_value=None):
        result = await async_unload_entry(hass, entry)

    assert result is True
    assert hass.data[DOMAIN][marker_key] == {"other-entry": ("fp-2", "ERR_LOST_LOGIN")}


async def test_async_unload_entry_noop_when_platform_unload_fails() -> None:
    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=False)
    entry = _config_entry(entry_id="e1")
    entry.runtime_data = MagicMock()
    coordinator = _stoppable_coordinator()

    with patch.object(init_module, "get_truenas_coordinator", return_value=coordinator):
        result = await async_unload_entry(hass, entry)

    assert result is False
    assert hasattr(entry, "runtime_data")
    coordinator.withdraw_statistics_issue_if_spook.assert_not_called()


async def test_async_unload_entry_handles_missing_coordinator() -> None:
    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = _config_entry(entry_id="e1")

    with patch.object(init_module, "get_truenas_coordinator", return_value=None):
        result = await async_unload_entry(hass, entry)

    assert result is True


# ---------------------------
#   Button orphan cleanup (#252)
# ---------------------------
_SCRUB_KEYS = ("scrub_run", "scrub_pause", "scrub_resume", "scrub_stop")


def _mock_coordinator(data: dict[str, Any]) -> MagicMock:
    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    coordinator.data = data
    coordinator.get_known_app_names.return_value = set()
    return coordinator


def _orphan_ids(
    registered: set[str], active: set[str], live_bases: set[str]
) -> set[str]:
    """Mirror the removal rule of ``_cleanup_orphaned_entities``."""
    return {
        uid
        for uid in registered
        if uid not in active
        and any(uid == base or uid.startswith(f"{base}-") for base in live_bases)
    }


def test_all_descriptions_cover_every_platform_module() -> None:
    """Every platform's SENSOR_TYPES takes part in the orphan cleanup (#252).

    The modules come from ``PLATFORMS``, so a platform added later is covered
    without touching this test.
    """
    for platform in PLATFORMS:
        module = importlib.import_module(
            f"custom_components.truenas_ce.{platform.value}_types"
        )
        missing = [
            desc.key
            for desc in module.SENSOR_TYPES
            if desc not in init_module._ALL_DESCRIPTIONS
        ]
        assert not missing, f"{module.__name__} not in _ALL_DESCRIPTIONS: {missing}"


def test_reimported_pool_scrub_buttons_are_orphans_of_the_old_task() -> None:
    """A pool re-import brings a new scrub task id; the old task's buttons go (#252)."""
    old_ids = {
        format_unique_id("TrueNAS", key, task_id)
        for key in _SCRUB_KEYS
        for task_id in ("4", "7")
    }
    new_ids = {format_unique_id("TrueNAS", key, "9") for key in _SCRUB_KEYS}
    # Task 3 belongs to the pool that stays; task 9 is the re-imported pool.
    other_ids = {format_unique_id("TrueNAS", key, "3") for key in _SCRUB_KEYS}
    coordinator = _mock_coordinator(
        {
            "scrub": {
                "3": {"id": 3, "pool_name": "tank"},
                "9": {"id": 9, "pool_name": "backup"},
            }
        }
    )

    active, live_bases = _collect_active_unique_ids("TrueNAS", coordinator)

    assert new_ids | other_ids <= active
    assert not old_ids & active
    registered = old_ids | new_ids | other_ids
    assert _orphan_ids(registered, active, live_bases) == old_ids


def test_exported_pool_buttons_are_orphans_while_another_task_remains() -> None:
    """Export removes the task; its buttons must be reported as orphans (#252)."""
    exported = {format_unique_id("TrueNAS", key, "9") for key in _SCRUB_KEYS}
    kept = {format_unique_id("TrueNAS", key, "3") for key in _SCRUB_KEYS}
    coordinator = _mock_coordinator({"scrub": {"3": {"id": 3, "pool_name": "tank"}}})

    active, live_bases = _collect_active_unique_ids("TrueNAS", coordinator)

    assert _orphan_ids(exported | kept, active, live_bases) == exported


def test_empty_scrub_domain_keeps_buttons_until_next_task_appears() -> None:
    """No scrub task at all is treated like an empty fetch: nothing is removed.

    The leftovers disappear with the next poll that holds a scrub task, i.e. at
    the latest when the pool is imported again (#252).
    """
    stale = {format_unique_id("TrueNAS", key, "4") for key in _SCRUB_KEYS}
    empty = _mock_coordinator({"scrub": {}})
    active, live_bases = _collect_active_unique_ids("TrueNAS", empty)
    assert _orphan_ids(stale, active, live_bases) == set()

    reimported = _mock_coordinator({"scrub": {"9": {"id": 9, "pool_name": "backup"}}})
    active, live_bases = _collect_active_unique_ids("TrueNAS", reimported)
    assert _orphan_ids(stale, active, live_bases) == stale


def test_diagnostic_buttons_are_never_orphans() -> None:
    """The directly added buttons are not descriptions and must survive cleanup."""
    direct = {
        format_unique_id("TrueNAS", key)
        for key in ("statistics_cleanup", "system_refresh", "migration_rollback")
    }
    coordinator = _mock_coordinator({"scrub": {"3": {"id": 3, "pool_name": "tank"}}})

    active, live_bases = _collect_active_unique_ids("TrueNAS", coordinator)

    assert _orphan_ids(direct, active, live_bases) == set()
