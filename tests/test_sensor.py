"""Unit tests for sensor.py."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _fakes import make_config_entry, make_coordinator
from aiotruenas import InterfaceTraffic, SystemInfo, SystemStats
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfDataRate,
    UnitOfInformation,
    UnitOfTime,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.truenas_ce import sensor as sensor_mod
from custom_components.truenas_ce.const import CONF_DATA_UNIT
from custom_components.truenas_ce.coordinator import TrueNASData
from custom_components.truenas_ce.sensor import (
    TrueNASAlertSensor,
    TrueNASAppStatsSensor,
    TrueNASCertExpirySensor,
    TrueNASCloudsyncSensor,
    TrueNASDatasetSensor,
    TrueNASDiskSensor,
    TrueNASPoolResilverDetailsSensor,
    TrueNASPoolResilverProgressSensor,
    TrueNASPoolResilverRemainingTimeSensor,
    TrueNASPoolScrubDetailsSensor,
    TrueNASPoolScrubProgressSensor,
    TrueNASPoolScrubRemainingTimeSensor,
    TrueNASPoolScrubStateSensor,
    TrueNASReplicationSensor,
    TrueNASRsyncSensor,
    TrueNASSensor,
    TrueNASSnapshotTaskSensor,
    TrueNASUptimeSensor,
    _compose_app_network_uid,
    _discover_app_stats,
    _discover_network_sensors,
    _discover_standard_sensor,
    _maybe_discover_app_stats_sensor,
    _parse_app_network_uid,
    _resolve_app_network_data,
)
from custom_components.truenas_ce.sensor_types import (
    SENSOR_TYPES,
    TrueNASSensorEntityDescription,
)

_PLAIN_DESC = TrueNASSensorEntityDescription(
    key="k", name="N", data_path="disk", data_attribute="value"
)


def _make_sensor(
    cls,
    data: dict,
    path: str = "disk",
    desc: TrueNASSensorEntityDescription | None = None,
):
    description = desc or TrueNASSensorEntityDescription(
        key="k", name="N", data_path=path, data_attribute="value"
    )
    coordinator = make_coordinator(data={path: {"o1": data}})
    return cls(coordinator, description, "o1")


# ---------------------------
#   _parse_app_network_uid / _compose_app_network_uid / _resolve_app_network_data
# ---------------------------
def test_compose_and_parse_roundtrip() -> None:
    uid = _compose_app_network_uid("plex", "eth0")
    assert uid == "plex::eth0"
    assert _parse_app_network_uid(uid) == ("plex", "eth0")


@pytest.mark.parametrize("uid", ["no-separator", "::eth0", "plex::", "::"])
def test_parse_app_network_uid_malformed_returns_none_none(uid: str) -> None:
    assert _parse_app_network_uid(uid) == (None, None)


def test_resolve_app_network_data_malformed_uid_returns_none() -> None:
    assert _resolve_app_network_data("bad-uid", {}) is None


def test_resolve_app_network_data_unknown_base_returns_none() -> None:
    assert _resolve_app_network_data("plex::eth0", {}) is None


def test_resolve_app_network_data_non_dict_app_stats_returns_none() -> None:
    assert _resolve_app_network_data("plex::eth0", "not-a-dict") is None


def test_resolve_app_network_data_networks_not_list_returns_none() -> None:
    app_stats = {"plex": {"networks": "not-a-list"}}
    assert _resolve_app_network_data("plex::eth0", app_stats) is None


def test_resolve_app_network_data_base_entry_not_dict_returns_none() -> None:
    app_stats = {"plex": "not-a-dict"}
    assert _resolve_app_network_data("plex::eth0", app_stats) is None


def test_resolve_app_network_data_no_matching_interface_returns_none() -> None:
    app_stats = {"plex": {"networks": [{"interface_name": "eth1"}]}}
    assert _resolve_app_network_data("plex::eth0", app_stats) is None


def test_resolve_app_network_data_returns_merged_payload() -> None:
    app_stats = {
        "plex": {"app_name": "plex", "networks": [{"interface_name": "eth0", "rx": 5}]}
    }
    result = _resolve_app_network_data("plex::eth0", app_stats)
    assert result == {
        "app_name": "plex",
        "networks": app_stats["plex"]["networks"],
        "interface_name": "eth0",
        "rx": 5,
    }


# ---------------------------
#   _discover_network_sensors / _discover_standard_sensor /
#   _maybe_discover_app_stats_sensor
# ---------------------------
def _net_desc(key: str = "app_stats_network_rx") -> TrueNASSensorEntityDescription:
    return TrueNASSensorEntityDescription(key=key, name="RX", data_path="app_stats")


def test_discover_network_sensors_ignores_non_list_networks() -> None:
    entities: list = []
    _discover_network_sensors(
        _net_desc(), "plex", {"networks": "bad"}, "inst", set(), entities, MagicMock()
    )
    assert not entities


def test_discover_network_sensors_ignores_non_dict_and_missing_name() -> None:
    entities: list = []
    app_data = {"networks": ["not-a-dict", {}, {"interface_name": ""}]}
    _discover_network_sensors(
        _net_desc(), "plex", app_data, "inst", set(), entities, MagicMock()
    )
    assert not entities


def test_discover_network_sensors_creates_entity_and_skips_loaded() -> None:
    entities: list = []
    app_data = {"networks": [{"interface_name": "eth0"}]}
    coord = make_coordinator()
    loaded: set[str] = set()
    _discover_network_sensors(
        _net_desc(), "plex", app_data, "TrueNAS", loaded, entities, coord
    )
    assert len(entities) == 1

    entities2: list = []
    _discover_network_sensors(
        _net_desc(), "plex", app_data, "TrueNAS", loaded, entities2, coord
    )
    assert not entities2


def test_discover_standard_sensor_creates_and_skips_loaded() -> None:
    desc = TrueNASSensorEntityDescription(
        key="app_stats_cpu", name="CPU", data_path="app_stats"
    )
    entities: list = []
    coord = make_coordinator()
    loaded: set[str] = set()
    _discover_standard_sensor(desc, "plex", "TrueNAS", loaded, entities, coord)
    assert len(entities) == 1

    entities2: list = []
    _discover_standard_sensor(desc, "plex", "TrueNAS", loaded, entities2, coord)
    assert not entities2


def test_maybe_discover_app_stats_sensor_skips_empty_app_data() -> None:
    entities: list = []
    _maybe_discover_app_stats_sensor(
        _net_desc(), "plex", {}, "inst", set(), entities, MagicMock()
    )
    assert not entities


def test_maybe_discover_app_stats_sensor_routes_network_key() -> None:
    entities: list = []
    coord = make_coordinator()
    app_data = {"networks": [{"interface_name": "eth0"}]}
    _maybe_discover_app_stats_sensor(
        _net_desc(), "plex", app_data, "inst", set(), entities, coord
    )
    assert len(entities) == 1
    assert entities[0]._uid == "plex::eth0"


def test_maybe_discover_app_stats_sensor_routes_standard_key() -> None:
    desc = TrueNASSensorEntityDescription(
        key="app_stats_cpu", name="CPU", data_path="app_stats"
    )
    entities: list = []
    coord = make_coordinator()
    _maybe_discover_app_stats_sensor(
        desc, "plex", {"cpu": 1}, "inst", set(), entities, coord
    )
    assert len(entities) == 1
    assert entities[0]._uid == "plex"


def test_discover_app_stats_adds_new_entities_via_callback() -> None:
    coord = make_coordinator(
        data={"app": {"plex": {"name": "plex"}}, "app_stats": {"plex": {"cpu": 1}}}
    )
    platform = SimpleNamespace(entities={})
    add_entities = MagicMock()
    with patch.object(
        sensor_mod,
        "_app_stats_descriptions",
        return_value=[
            TrueNASSensorEntityDescription(
                key="app_stats_cpu", name="CPU", data_path="app_stats"
            )
        ],
    ):
        _discover_app_stats(platform, coord, add_entities)
    add_entities.assert_called_once()
    assert len(add_entities.call_args.args[0]) == 1


def test_discover_app_stats_no_entities_skips_callback() -> None:
    coord = make_coordinator(data={"app_stats": {}})
    platform = SimpleNamespace(entities={})
    add_entities = MagicMock()
    _discover_app_stats(platform, coord, add_entities)
    add_entities.assert_not_called()


def test_discover_app_stats_eagerly_creates_standard_sensors_before_first_event() -> (
    None
):
    """The 4 standard (non-network) app_stats sensors must exist immediately
    from ``ds["app"]``/``get_known_app_names()`` even while ``app_stats`` is
    still empty (the restart warm-up gap) -- otherwise
    ``TrueNASAppStatsSensor``'s restore-on-restart fallback has no entity to
    attach to. Network sensors stay purely data-driven and must NOT be
    eagerly created here, since interface names aren't known yet.
    """
    coord = make_coordinator(data={"app": {"plex": {"name": "plex"}}, "app_stats": {}})
    platform = SimpleNamespace(entities={})
    add_entities = MagicMock()
    _discover_app_stats(platform, coord, add_entities)
    add_entities.assert_called_once()
    created = add_entities.call_args.args[0]
    assert len(created) == 4
    assert all(entity._uid == "plex" for entity in created)
    assert all(entity._data == {} for entity in created)
    keys = {entity.entity_description.key for entity in created}
    assert keys == {
        "app_stats_cpu",
        "app_stats_memory",
        "app_stats_blkio_read",
        "app_stats_blkio_write",
    }


# ---------------------------
#   TrueNASSensor
# ---------------------------
def test_native_value_returns_data_attribute() -> None:
    sensor = _make_sensor(TrueNASSensor, {"value": 42})
    assert sensor.native_value == 42


def test_pool_usage_sensor_reports_usage_percentage() -> None:
    desc = next(d for d in SENSOR_TYPES if d.key == "pool_usage")
    sensor = _make_sensor(
        TrueNASSensor,
        {"guid": "g1", "name": "tank", "usage": 37, "available": 63, "total": 100},
        path="pool",
        desc=desc,
    )
    assert desc.func == "TrueNASSensor"
    assert desc.data_reference == "guid"
    assert sensor.native_value == 37
    assert sensor.native_unit_of_measurement == PERCENTAGE
    assert sensor.state_class == SensorStateClass.MEASUREMENT


def test_native_unit_of_measurement_plain() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k",
        name="N",
        data_path="disk",
        data_attribute="value",
        native_unit_of_measurement="MB",
    )
    sensor = _make_sensor(TrueNASSensor, {"value": 1}, desc=desc)
    assert sensor.native_unit_of_measurement == "MB"


def test_native_unit_of_measurement_none_when_not_configured() -> None:
    sensor = _make_sensor(TrueNASSensor, {"value": 1})
    assert sensor.native_unit_of_measurement is None


def test_native_unit_of_measurement_data_prefixed_present() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k",
        name="N",
        data_path="disk",
        data_attribute="value",
        native_unit_of_measurement="data__uom",
    )
    sensor = _make_sensor(TrueNASSensor, {"value": 1, "uom": "GB"}, desc=desc)
    assert sensor.native_unit_of_measurement == "GB"


def test_native_unit_of_measurement_data_prefixed_missing_falls_back() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k",
        name="N",
        data_path="disk",
        data_attribute="value",
        native_unit_of_measurement="data__uom",
    )
    sensor = _make_sensor(TrueNASSensor, {"value": 1}, desc=desc)
    assert sensor.native_unit_of_measurement == "data__uom"


def test_init_scales_gib_suggested_unit_from_options() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k",
        name="N",
        data_path="disk",
        data_attribute="value",
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
    )
    entry = make_config_entry(options={CONF_DATA_UNIT: "GiB"})
    coordinator = make_coordinator(
        data={"disk": {"o1": {"value": 5 * 1024**3}}}, config_entry=entry
    )
    sensor = TrueNASSensor(coordinator, desc, "o1")
    assert sensor._attr_suggested_unit_of_measurement == UnitOfInformation.GIBIBYTES


def test_init_scales_gb_suggested_unit_from_entry_data_fallback() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k",
        name="N",
        data_path="disk",
        data_attribute="value",
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
    )
    entry = make_config_entry(data={CONF_DATA_UNIT: "GB"})
    coordinator = make_coordinator(
        data={"disk": {"o1": {"value": 5 * 1000**3}}}, config_entry=entry
    )
    sensor = TrueNASSensor(coordinator, desc, "o1")
    assert sensor._attr_suggested_unit_of_measurement == UnitOfInformation.GIGABYTES


def test_init_does_not_scale_non_gb_suggested_unit() -> None:
    desc = TrueNASSensorEntityDescription(
        key="k",
        name="N",
        data_path="disk",
        data_attribute="value",
        suggested_unit_of_measurement="MB/s",
    )
    sensor = _make_sensor(TrueNASSensor, {"value": 1}, desc=desc)
    assert sensor._attr_suggested_unit_of_measurement == "MB/s"


# ---------------------------
#   TrueNASCertExpirySensor
# ---------------------------
def test_cert_expiry_none_when_missing() -> None:
    sensor = _make_sensor(TrueNASCertExpirySensor, {})
    assert sensor.native_value is None


def test_cert_expiry_days_when_under_a_year() -> None:
    sensor = _make_sensor(TrueNASCertExpirySensor, {"value": 100})
    assert sensor.native_value == 100
    assert sensor.native_unit_of_measurement.value == "d"


def test_cert_expiry_years_when_over_a_year() -> None:
    sensor = _make_sensor(TrueNASCertExpirySensor, {"value": 730})
    assert sensor.native_value == 2.0
    assert sensor.native_unit_of_measurement.value == "y"


# ---------------------------
#   TrueNASPoolScrubStateSensor / TrueNASPoolScrubProgressSensor (#204)
# ---------------------------
def test_pool_scrub_sensor_descriptions_use_their_classes() -> None:
    """Without its own class a scrub sensor would show TrueNAS's raw value."""
    descriptions = {d.key: d for d in SENSOR_TYPES}
    assert descriptions["pool_scrub_state"].func == "TrueNASPoolScrubStateSensor"
    progress = descriptions["pool_scrub_progress"]
    assert progress.func == "TrueNASPoolScrubProgressSensor"
    assert progress.data_path == "pool"


def test_aiotruenas_provides_the_pool_scrub_keys() -> None:
    """The scrub buttons and sensors read these pool keys from aiotruenas >= 1.7.0.

    A rename there would otherwise leave every scrub state check failing and
    the progress sensor empty, with all hand-built test data still passing.
    """
    from aiotruenas.domain._specs import _POOL_VALS

    keys = {spec["name"] for spec in _POOL_VALS}
    assert {"scan_function", "scrub_state", "scrub_pause", "scrub_percentage"} <= keys


def test_pool_scrub_state_sensor_reports_paused() -> None:
    sensor = _make_sensor(
        TrueNASPoolScrubStateSensor,
        {
            "scan_function": "SCRUB",
            "scrub_state": "SCANNING",
            "scrub_pause": "2026-10-25T21:00:00Z",
        },
        path="pool",
    )
    assert sensor.native_value == "PAUSED"


def test_pool_scrub_state_sensor_passes_truenas_state_through() -> None:
    sensor = _make_sensor(
        TrueNASPoolScrubStateSensor,
        {"scan_function": "SCRUB", "scrub_state": "SCANNING", "scrub_pause": None},
        path="pool",
    )
    assert sensor.native_value == "SCANNING"


@pytest.mark.parametrize("pause", [None, "2026-10-25T21:00:00Z"])
@pytest.mark.parametrize("function", ["RESILVER", "unknown", None])
def test_pool_scrub_state_sensor_ignores_other_scans(
    function: str | None, pause: str | None
) -> None:
    """The pool's single scan record may hold a resilver, not a scrub.

    A pause marker on that record must not turn it into a PAUSED scrub either.
    """
    sensor = _make_sensor(
        TrueNASPoolScrubStateSensor,
        {"scan_function": function, "scrub_state": "SCANNING", "scrub_pause": pause},
        path="pool",
    )
    assert sensor.native_value is None


@pytest.mark.parametrize("key", ["pool_scrub_start", "pool_scrub_end"])
@pytest.mark.parametrize(
    ("function", "reports"),
    [("SCRUB", True), ("RESILVER", False), ("unknown", False), (None, False)],
)
def test_pool_scrub_time_sensors_report_only_a_scrub(
    key: str, function: str | None, reports: bool
) -> None:
    """Scrub start/end must not show a resilver's timestamps."""
    description = next(d for d in SENSOR_TYPES if d.key == key)
    assert description.func == "TrueNASPoolScrubDetailsSensor"
    moment = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    sensor = _make_sensor(
        TrueNASPoolScrubDetailsSensor,
        {"scan_function": function, description.data_attribute: moment},
        path="pool",
        desc=description,
    )
    assert sensor.native_value == (moment if reports else None)


async def test_sensor_dispatcher_covers_every_description_func() -> None:
    """A ``func`` without a dispatcher entry raises ``KeyError`` in
    ``entity.async_add_entities`` and aborts the whole sensor platform.
    """
    coordinator = make_coordinator()
    config_entry = MagicMock()
    add_entities = AsyncMock()
    with (
        patch.object(sensor_mod, "get_truenas_coordinator", return_value=coordinator),
        patch.object(sensor_mod.ep, "async_get_current_platform"),
        patch.object(sensor_mod, "entry_accepts_entities", return_value=False),
        patch.object(sensor_mod, "async_dispatcher_connect"),
        patch.object(sensor_mod, "async_add_entities", add_entities),
    ):
        await sensor_mod.async_setup_entry(MagicMock(), config_entry, MagicMock())

    dispatcher = add_entities.await_args.args[2]
    # App-stats sensors are built by the platform's own discovery, not through
    # the dispatcher (entity.py skips it for that func).
    funcs = {d.func for d in SENSOR_TYPES} - {"TrueNASAppStatsSensor"}
    assert funcs <= set(dispatcher)


def test_pool_scrub_progress_sensor_rounds_running_progress() -> None:
    sensor = _make_sensor(
        TrueNASPoolScrubProgressSensor,
        {
            "scan_function": "SCRUB",
            "scrub_state": "SCANNING",
            "scrub_percentage": 11.300981044769287,
        },
        path="pool",
    )
    assert sensor.native_value == 11.3


def test_pool_scrub_progress_sensor_finished_reads_100() -> None:
    sensor = _make_sensor(
        TrueNASPoolScrubProgressSensor,
        {
            "scan_function": "SCRUB",
            "scrub_state": "FINISHED",
            "scrub_percentage": 99.95,
        },
        path="pool",
    )
    assert sensor.native_value == 100.0


@pytest.mark.parametrize(
    ("scan", "expected"),
    [
        ({"function": "RESILVER", "state": "SCANNING", "percentage": 0}, 0.0),
        ({"function": "RESILVER", "state": "SCANNING", "percentage": 42.57}, 42.6),
        ({"function": "RESILVER", "state": "FINISHED", "percentage": 99.91}, 100.0),
        ({"function": "RESILVER", "state": "CANCELED", "percentage": 35.21}, 35.2),
        ({"function": "RESILVER", "state": "SCANNING", "percentage": None}, None),
        ({"function": "SCRUB", "state": "SCANNING", "percentage": 42.57}, None),
        ({"function": "SCRUB", "state": "FINISHED", "percentage": 99.91}, None),
        (None, None),
    ],
)
async def test_pool_resilver_progress_sensor(
    scan: dict | None, expected: float | None
) -> None:
    """Follow TrueNAS pool scans through aiotruenas's normalization."""
    from aiotruenas import TrueNASState

    client = MagicMock()
    client.call = AsyncMock(
        side_effect=lambda method, *args, **kwargs: (
            [{"id": 1, "name": "tank", "guid": "guid1", "scan": scan}]
            if method == "pool.query"
            else []
        )
    )
    pool = (await TrueNASState(client).get_pool())["guid1"]
    description = next(d for d in SENSOR_TYPES if d.key == "pool_resilver_progress")
    sensor = _make_sensor(
        TrueNASPoolResilverProgressSensor, pool, path="pool", desc=description
    )

    assert sensor.native_value == expected
    assert sensor.native_unit_of_measurement == PERCENTAGE


@pytest.mark.parametrize(
    ("function", "state", "end_time", "expected"),
    [
        ("RESILVER", "SCANNING", None, ("SCANNING", 1700000000, None)),
        (
            "RESILVER",
            "FINISHED",
            {"$date": 1700003600000},
            ("FINISHED", 1700000000, 1700003600),
        ),
        ("SCRUB", "FINISHED", {"$date": 1700003600000}, (None, None, None)),
        (None, None, None, (None, None, None)),
    ],
)
async def test_pool_resilver_details_sensors(
    function: str | None,
    state: str | None,
    end_time: dict | None,
    expected: tuple[str | None, int | None, int | None],
) -> None:
    """The details follow the current resilver record, including absent end time."""
    from aiotruenas import TrueNASState

    scan = {
        "function": function,
        "state": state,
        "start_time": {"$date": 1700000000000},
        "end_time": end_time,
    }
    pool = {
        "id": 1,
        "name": "tank",
        "guid": "guid1",
        "scan": scan if function else None,
    }
    client = MagicMock()
    client.call = AsyncMock(
        side_effect=lambda method, *args, **kwargs: (
            [pool] if method == "pool.query" else []
        )
    )
    normalized_pool = (await TrueNASState(client).get_pool())["guid1"]
    descriptions = {d.key: d for d in SENSOR_TYPES}
    for key, value in zip(
        ("pool_resilver_state", "pool_resilver_start", "pool_resilver_end"),
        expected,
        strict=True,
    ):
        sensor = _make_sensor(
            TrueNASPoolResilverDetailsSensor,
            normalized_pool,
            path="pool",
            desc=descriptions[key],
        )
        assert sensor.native_value == (
            datetime.fromtimestamp(value, tz=UTC) if isinstance(value, int) else value
        )


@pytest.mark.parametrize(
    ("function", "state", "fields", "scrub_remaining", "resilver_remaining"),
    [
        ("RESILVER", "SCANNING", {"total_secs_left": 4859}, None, 4859),
        ("RESILVER", "SCANNING", {}, None, None),
        ("RESILVER", "SCANNING", {"total_secs_left": None}, None, None),
        ("RESILVER", "SCANNING", {"total_secs_left": -1}, None, None),
        ("RESILVER", "SCANNING", {"total_secs_left": True}, None, None),
        ("RESILVER", "FINISHED", {"total_secs_left": 100}, None, None),
        ("RESILVER", "CANCELED", {"total_secs_left": 100}, None, None),
        ("SCRUB", "SCANNING", {"total_secs_left": 59}, 59, None),
        ("SCRUB", "SCANNING", {}, None, None),
        ("SCRUB", "FINISHED", {"total_secs_left": 100}, None, None),
        ("SCRUB", "CANCELED", {"total_secs_left": 100}, None, None),
        (
            "SCRUB",
            "SCANNING",
            {"total_secs_left": 100, "pause": {"$date": 1792962000000}},
            None,
            None,
        ),
    ],
)
async def test_pool_scan_remaining_time_sensors(
    function: str,
    state: str,
    fields: dict,
    scrub_remaining: int | None,
    resilver_remaining: int | None,
) -> None:
    """Only the matching active scan reports an estimated duration."""
    from aiotruenas import TrueNASState

    pool = {
        "id": 1,
        "name": "tank",
        "guid": "guid1",
        "scan": {"function": function, "state": state, **fields},
    }
    client = MagicMock()
    client.call = AsyncMock(
        side_effect=lambda method, *args, **kwargs: (
            [pool] if method == "pool.query" else []
        )
    )
    normalized_pool = (await TrueNASState(client).get_pool())["guid1"]
    descriptions = {d.key: d for d in SENSOR_TYPES}
    for key, sensor_class, expected in (
        (
            "pool_scrub_remaining_time",
            TrueNASPoolScrubRemainingTimeSensor,
            scrub_remaining,
        ),
        (
            "pool_resilver_remaining_time",
            TrueNASPoolResilverRemainingTimeSensor,
            resilver_remaining,
        ),
    ):
        sensor = _make_sensor(
            sensor_class, normalized_pool, path="pool", desc=descriptions[key]
        )
        assert sensor.native_value == expected
        assert sensor.native_unit_of_measurement == UnitOfTime.SECONDS
        assert sensor.device_class == SensorDeviceClass.DURATION


# ---------------------------
#   TrueNASDiskSensor
# ---------------------------
@pytest.mark.parametrize(
    ("devname", "disk_type", "expected"),
    [
        ("nvme0n1", "SSD", "mdi:expansion-card-variant"),
        ("sda", "HDD", "mdi:harddisk"),
        ("sda", "SSD", "mdi:chip"),
        ("sda", "SED", "mdi:chip"),
        ("sda", "WEIRD", "mdi:harddisk"),
    ],
)
def test_disk_sensor_icon(devname: str, disk_type: str, expected: str) -> None:
    sensor = _make_sensor(TrueNASDiskSensor, {"devname": devname, "type": disk_type})
    assert sensor.icon == expected


# ---------------------------
#   TrueNASUptimeSensor
# ---------------------------
_BOOT_TIME = datetime(2026, 11, 1, 8, 30, tzinfo=UTC)
_SYSTEM_DATA = TrueNASData(
    info=SystemInfo(
        hostname="nas1",
        version="25.10.1",
        manufacturer=None,
        product=None,
        serial=None,
        physical_memory=34359738368,
        boot_time=_BOOT_TIME,
        uptime_seconds=100.0,
        load_1m=0.11,
        load_5m=0.22,
        load_15m=0.33,
        is_virtual=False,
    ),
    stats=SystemStats(
        cpu_usage_percent=12.5,
        cpu_temperature=47.0,
        memory_available=8589934592,
        memory_usage_percent=74.6,
        arc_size=4294967296,
        interfaces={"eth0": InterfaceTraffic(rx_kbps=8192.0, tx_kbps=81.92)},
    ),
)


@pytest.mark.parametrize(
    ("key", "uid", "expected"),
    [
        ("system_uptime", None, _BOOT_TIME),
        ("system_cpu_temperature", None, 47.0),
        ("system_load_shortterm", None, 0.11),
        ("system_load_midterm", None, 0.22),
        ("system_load_longterm", None, 0.33),
        ("system_cpu_usage", None, 12.5),
        ("system_memory_usage", None, 75),
        ("system_cache_size-arc_value", None, 4294967296),
        ("system_memory_total", None, 34359738368),
        ("system_memory_free", None, 8589934592),
        ("traffic_rx", "eth0", 8192.0),
        ("traffic_tx", "eth0", 81.92),
    ],
)
def test_system_sensor_value_fn_reads_the_typed_snapshot(
    key: str, uid: str | None, expected: object
) -> None:
    desc = next(d for d in SENSOR_TYPES if d.key == key)
    assert desc.value_fn is not None
    assert desc.value_fn(_SYSTEM_DATA, uid) == expected
    # Unknown until TrueNAS first reports it, instead of a resting default.
    assert desc.value_fn(TrueNASData(), uid) is None


@pytest.mark.parametrize("uid", [None, "eth1"])
@pytest.mark.parametrize("key", ["traffic_rx", "traffic_tx"])
def test_traffic_value_fn_is_none_without_a_reading(key: str, uid: str | None) -> None:
    desc = next(d for d in SENSOR_TYPES if d.key == key)
    assert desc.value_fn is not None
    assert desc.value_fn(_SYSTEM_DATA, uid) is None


def test_system_sensor_value_fn_rounds_like_the_former_ds_keys() -> None:
    """Loads, CPU usage and throughput keep two decimals and memory usage is
    a whole percent, so the state does not change on noise alone."""
    data = TrueNASData(
        info=replace(
            _SYSTEM_DATA.info, load_1m=0.4521484375, load_5m=0.126, load_15m=0.333
        ),
        stats=replace(
            _SYSTEM_DATA.stats,
            cpu_usage_percent=12.3456,
            memory_usage_percent=74.4,
            interfaces={"eth0": InterfaceTraffic(rx_kbps=1.23456, tx_kbps=9.87654)},
        ),
    )
    values = {
        d.key: d.value_fn(data, "eth0") for d in SENSOR_TYPES if d.value_fn is not None
    }

    assert values["system_load_shortterm"] == 0.45
    assert values["system_load_midterm"] == 0.13
    assert values["system_load_longterm"] == 0.33
    assert values["system_cpu_usage"] == 12.35
    assert values["system_memory_usage"] == 74
    assert isinstance(values["system_memory_usage"], int)
    assert values["traffic_rx"] == 1.23
    assert values["traffic_tx"] == 9.88


def test_traffic_sensor_native_value_reads_its_interface() -> None:
    desc = next(d for d in SENSOR_TYPES if d.key == "traffic_rx")
    coordinator = make_coordinator(
        data={"interface": {"eth0": {"id": "eth0", "name": "eth0", "rx": 0}}},
        system_data=_SYSTEM_DATA,
    )
    sensor = TrueNASSensor(coordinator, desc, "eth0")

    assert sensor.native_value == 8192.0


def test_traffic_sensors_report_kilobits_per_second() -> None:
    """TrueNASSystem reports kbit/s; the suggested unit keeps the display."""
    for key in ("traffic_rx", "traffic_tx"):
        desc = next(d for d in SENSOR_TYPES if d.key == key)
        assert desc.native_unit_of_measurement == UnitOfDataRate.KILOBITS_PER_SECOND
        assert desc.suggested_unit_of_measurement == UnitOfDataRate.MEGABYTES_PER_SECOND


def test_sensor_native_value_uses_value_fn_with_snapshot_and_uid() -> None:
    value_fn = MagicMock(return_value=42)
    desc = TrueNASSensorEntityDescription(
        key="k", name="N", data_path="disk", data_attribute="value", value_fn=value_fn
    )
    coordinator = make_coordinator(
        data={"disk": {"o1": {"value": 7}}}, system_data=_SYSTEM_DATA
    )
    sensor = TrueNASSensor(coordinator, desc, "o1")

    assert sensor.native_value == 42
    value_fn.assert_called_once_with(_SYSTEM_DATA, "o1")


def test_uptime_sensor_reads_boot_time() -> None:
    desc = next(d for d in SENSOR_TYPES if d.key == "system_uptime")
    coordinator = make_coordinator(system_data=_SYSTEM_DATA)
    sensor = TrueNASUptimeSensor(coordinator, desc)

    assert sensor.native_value == _BOOT_TIME


_SYSTEM_INFO_DS = {"system_info": {"hostname": "nas1"}}


@pytest.mark.parametrize(
    "key", ["system_memory_usage", "system_memory_total", "system_memory_free"]
)
def test_memory_sensors_carry_free_and_total_from_the_snapshot(key: str) -> None:
    """Same attribute names and rounding as the former ds keys; ds itself no
    longer holds them."""
    desc = next(d for d in SENSOR_TYPES if d.key == key)
    data = replace(
        _SYSTEM_DATA,
        stats=replace(_SYSTEM_DATA.stats, memory_available=8589934592.456),
    )
    coordinator = make_coordinator(data=_SYSTEM_INFO_DS, system_data=data)
    sensor = TrueNASSensor(coordinator, desc)

    attributes = sensor.extra_state_attributes

    assert attributes["memory-free_value"] == 8589934592.46
    assert attributes["memory-total_value"] == 34359738368


@pytest.mark.parametrize(
    ("system_data", "expected"),
    [
        (TrueNASData(), set()),
        (replace(_SYSTEM_DATA, info=None), {"memory-free_value"}),
        (replace(_SYSTEM_DATA, stats=None), {"memory-total_value"}),
    ],
)
def test_memory_attributes_leave_out_values_not_known_yet(
    system_data: TrueNASData, expected: set[str]
) -> None:
    desc = next(d for d in SENSOR_TYPES if d.key == "system_memory_free")
    coordinator = make_coordinator(data=_SYSTEM_INFO_DS, system_data=system_data)
    sensor = TrueNASSensor(coordinator, desc)

    attributes = sensor.extra_state_attributes

    assert {"memory-free_value", "memory-total_value"} & attributes.keys() == expected


@pytest.mark.parametrize(
    "desc",
    [d for d in SENSOR_TYPES if d.value_fn or d.attributes_fn],
    ids=lambda d: d.key,
)
def test_snapshot_functions_never_raise(desc: TrueNASSensorEntityDescription) -> None:
    """Entity setup and the unit migration call value_fn/attributes_fn before
    the first poll, keyless with uid None: they must return, not raise."""
    for data in (TrueNASData(), _SYSTEM_DATA):
        for uid in (None, "eth0", "eth9"):
            if desc.value_fn:
                desc.value_fn(data, uid)
            if desc.attributes_fn:
                desc.attributes_fn(data, uid)
    if desc.value_fn:
        assert desc.value_fn(TrueNASData(), None) is None
    if desc.attributes_fn:
        assert desc.attributes_fn(TrueNASData(), None) == {}


def test_attributes_fn_extends_the_data_attributes() -> None:
    """attributes_fn adds to the data_attributes_list values and wins a clash."""
    desc = TrueNASSensorEntityDescription(
        key="k",
        name="N",
        data_path="disk",
        data_attributes_list=["a", "c"],
        attributes_fn=lambda _data, _uid: {"a": 2, "b": 3},
    )
    coordinator = make_coordinator(
        data={"disk": {"o1": {"a": 1, "c": 4}}}, system_data=_SYSTEM_DATA
    )
    sensor = TrueNASSensor(coordinator, desc, "o1")

    attributes = sensor.extra_state_attributes

    assert {key: attributes[key] for key in ("a", "b", "c")} == {"a": 2, "b": 3, "c": 4}


def test_data_size_system_sensor_scales_its_unit_from_the_snapshot() -> None:
    """The GiB/TiB display unit follows value_fn, not a ds key."""
    desc = next(d for d in SENSOR_TYPES if d.key == "system_memory_total")
    data = replace(
        _SYSTEM_DATA, info=replace(_SYSTEM_DATA.info, physical_memory=2 * 1024**4)
    )
    coordinator = make_coordinator(data=_SYSTEM_INFO_DS, system_data=data)
    sensor = TrueNASSensor(coordinator, desc)

    assert sensor.suggested_unit_of_measurement == UnitOfInformation.TEBIBYTES


async def test_uptime_restart_calls_reboot() -> None:
    sensor = _make_sensor(TrueNASUptimeSensor, {})
    await sensor.restart()
    sensor.coordinator.api.query.assert_awaited_once_with(
        "system.reboot", ["Home Assistant Integration"]
    )
    sensor.coordinator.note_expected_disconnect.assert_called_once_with("reboot")


async def test_uptime_stop_calls_shutdown() -> None:
    sensor = _make_sensor(TrueNASUptimeSensor, {})
    await sensor.stop()
    sensor.coordinator.api.query.assert_awaited_once_with(
        "system.shutdown", ["Home Assistant Integration"]
    )
    sensor.coordinator.note_expected_disconnect.assert_called_once_with("shutdown")


async def test_uptime_stop_skips_expected_disconnect_when_query_failed() -> None:
    """A failed system.shutdown RPC is a real error, not an expected

    disconnect -- see #145: pre-arming the dedup here would swallow the
    ERROR for an unrelated, still-live connection.
    """
    sensor = _make_sensor(TrueNASUptimeSensor, {})
    sensor.coordinator.api.error = "ERR_LOST_QUERY"
    with pytest.raises(HomeAssistantError):
        await sensor.stop()
    sensor.coordinator.note_expected_disconnect.assert_not_called()


async def test_uptime_refresh_calls_coordinator_refresh() -> None:
    sensor = _make_sensor(TrueNASUptimeSensor, {})
    await sensor.refresh()
    sensor.coordinator.async_refresh.assert_awaited_once()


# ---------------------------
#   TrueNASAlertSensor
# ---------------------------
def test_alert_sensor_exposes_levels_as_attributes() -> None:
    desc = next(d for d in SENSOR_TYPES if d.key == "alerts")
    alerts = {
        "count": 3,
        "messages": ["m1", "m2", "m3"],
        "uuids": ["u1", "u2", "u3"],
        "levels": ["ERROR", "INFO", "EMERGENCY"],
        "highest_level": "EMERGENCY",
        "emergency": 1,
        "alert": 0,
        "critical": 0,
        "error": 1,
        "warning": 0,
        "notice": 0,
        "info": 1,
        "unknown": 0,
        "disk_issues": False,
    }
    sensor = TrueNASAlertSensor(make_coordinator(data={"alerts": alerts}), desc, None)
    attrs = sensor.extra_state_attributes
    assert sensor.native_value == 3
    assert attrs["highest_level"] == "EMERGENCY"
    assert attrs["levels"] == ["ERROR", "INFO", "EMERGENCY"]
    for counter in (
        "emergency",
        "alert",
        "critical",
        "error",
        "warning",
        "notice",
        "info",
        "unknown",
    ):
        assert attrs[counter] == alerts[counter]
    assert attrs["uuids"] == ["u1", "u2", "u3"]
    assert "disk_issues" not in attrs


async def test_alert_dismiss_without_uuid_raises() -> None:
    sensor = _make_sensor(TrueNASAlertSensor, {})
    with pytest.raises(ServiceValidationError) as exc_info:
        await sensor.dismiss()
    assert exc_info.value.translation_key == "missing_uuid"


async def test_alert_dismiss_with_uuid_calls_query_and_refreshes() -> None:
    sensor = _make_sensor(TrueNASAlertSensor, {})
    await sensor.dismiss(uuid="u1")
    sensor.coordinator.api.query.assert_awaited_once_with("alert.dismiss", ["u1"])
    sensor.coordinator.async_refresh.assert_awaited_once()


async def test_alert_restore_without_uuid_raises() -> None:
    sensor = _make_sensor(TrueNASAlertSensor, {})
    with pytest.raises(ServiceValidationError) as exc_info:
        await sensor.restore()
    assert exc_info.value.translation_key == "missing_uuid"


async def test_alert_restore_with_uuid_calls_query_and_refreshes() -> None:
    sensor = _make_sensor(TrueNASAlertSensor, {})
    await sensor.restore(uuid="u2")
    sensor.coordinator.api.query.assert_awaited_once_with("alert.restore", ["u2"])
    sensor.coordinator.async_refresh.assert_awaited_once()


# ---------------------------
#   TrueNASRsyncSensor / TrueNASReplicationSensor / TrueNASSnapshotTaskSensor
# ---------------------------
async def test_rsync_start_skips_when_running() -> None:
    sensor = _make_sensor(TrueNASRsyncSensor, {"state": "RUNNING", "id": 1})
    await sensor.start()
    sensor.coordinator.async_run_task.assert_not_awaited()


async def test_rsync_start_runs_task() -> None:
    sensor = _make_sensor(TrueNASRsyncSensor, {"state": "FINISHED", "id": 1})
    await sensor.start()
    sensor.coordinator.async_run_task.assert_awaited_once_with(
        "rsynctask.run", 1, "rsynctask"
    )


async def test_replication_start_skips_when_waiting() -> None:
    sensor = _make_sensor(TrueNASReplicationSensor, {"state": "WAITING", "id": 2})
    await sensor.start()
    sensor.coordinator.async_run_task.assert_not_awaited()


async def test_replication_start_runs_task() -> None:
    sensor = _make_sensor(TrueNASReplicationSensor, {"state": "FINISHED", "id": 2})
    await sensor.start()
    sensor.coordinator.async_run_task.assert_awaited_once_with(
        "replication.run", 2, "replication"
    )


async def test_snapshottask_start_skips_when_running() -> None:
    sensor = _make_sensor(TrueNASSnapshotTaskSensor, {"state": "RUNNING", "id": 3})
    await sensor.start()
    sensor.coordinator.async_run_task.assert_not_awaited()


async def test_snapshottask_start_runs_task() -> None:
    sensor = _make_sensor(TrueNASSnapshotTaskSensor, {"state": "FINISHED", "id": 3})
    await sensor.start()
    sensor.coordinator.async_run_task.assert_awaited_once_with(
        "pool.snapshottask.run", 3, "snapshottask"
    )


_SNAPSHOTTASK_DESC = TrueNASSensorEntityDescription(
    key="snapshottask",
    name="",
    data_path="snapshottask",
    data_attribute="state",
    data_name="dataset",
)


@pytest.mark.parametrize(
    ("naming_schema", "expected_name"),
    [
        ("auto-%Y-%m-%d_%H-%M_daily", "tank/data daily"),
        ("auto-%Y-%m-%d_%H-%M-weekly", "tank/data weekly"),
        ("auto-%Y-%m-%d_%H-%M", "tank/data"),
        ("unknown", "tank/data"),
    ],
)
def test_snapshottask_name_uses_naming_schema_suffix(
    naming_schema: str, expected_name: str
) -> None:
    sensor = _make_sensor(
        TrueNASSnapshotTaskSensor,
        {"id": 3, "dataset": "tank/data", "naming_schema": naming_schema},
        path="snapshottask",
        desc=_SNAPSHOTTASK_DESC,
    )
    assert sensor.name == expected_name


@pytest.mark.parametrize(
    ("schedule", "expected_name"),
    [
        (
            {"minute": "0", "hour": "*", "dom": "*", "month": "*", "dow": "*"},
            "tank/data Hourly",
        ),
        (
            {"minute": "0", "hour": "0", "dom": "*", "month": "*", "dow": "*"},
            "tank/data Daily",
        ),
        (
            {"minute": "0", "hour": "0", "dom": "*", "month": "*", "dow": "1"},
            "tank/data Weekly",
        ),
        (
            {"minute": "0", "hour": "0", "dom": "1", "month": "*", "dow": "*"},
            "tank/data Monthly",
        ),
        (
            # Standard cron OR-semantics: dom and dow both pinned means
            # "either match", not "Monthly on that dom day" -- left
            # unclassified.
            {"minute": "0", "hour": "0", "dom": "1", "month": "*", "dow": "1"},
            "tank/data",
        ),
        (
            # No known preset matches (custom "every 2 hours" schedule) ->
            # no suffix, plain dataset-only name.
            {"minute": "0", "hour": "*/2", "dom": "*", "month": "*", "dow": "*"},
            "tank/data",
        ),
        (
            # A weekday range isn't a single fixed value -> not treated as
            # a pinned dow, so no suffix.
            {"minute": "0", "hour": "0", "dom": "*", "month": "*", "dow": "1-5"},
            "tank/data",
        ),
        (
            # A day-of-month list isn't a single fixed value either.
            {"minute": "0", "hour": "0", "dom": "1,15", "month": "*", "dow": "*"},
            "tank/data",
        ),
        (
            # A pinned month never occurs in any of the four presets, so the
            # whole schedule is left unclassified even though dom is pinned.
            {"minute": "0", "hour": "0", "dom": "1", "month": "1", "dow": "*"},
            "tank/data",
        ),
        (
            # A step on `minute` ("every 5 minutes") isn't a single fixed
            # value either, even though hour/dom/dow/month otherwise look
            # like the Hourly preset -> no suffix.
            {"minute": "*/5", "hour": "*", "dom": "*", "month": "*", "dow": "*"},
            "tank/data",
        ),
        (
            # Plain ints are accepted as pinned values too, not just
            # digit-only strings.
            {"minute": 0, "hour": 0, "dom": "*", "month": "*", "dow": "*"},
            "tank/data Daily",
        ),
        (
            # A missing `hour` key (None) is treated as wildcard, same as
            # an explicit "*".
            {"minute": "0", "hour": None, "dom": "*", "month": "*", "dow": "*"},
            "tank/data Hourly",
        ),
        (
            # A fully wildcard schedule (minute included) means "every
            # minute", not hourly -- Hourly requires minute to be pinned to
            # the run time within the hour, so this stays unclassified.
            {"minute": "*", "hour": "*", "dom": "*", "month": "*", "dow": "*"},
            "tank/data",
        ),
        ({}, "tank/data"),
        ("not-a-dict", "tank/data"),
    ],
)
def test_snapshottask_name_falls_back_to_schedule(
    schedule: dict | str, expected_name: str
) -> None:
    sensor = _make_sensor(
        TrueNASSnapshotTaskSensor,
        {
            "id": 3,
            "dataset": "tank/data",
            "naming_schema": "auto-%Y-%m-%d_%H-%M",
            "schedule": schedule,
        },
        path="snapshottask",
        desc=_SNAPSHOTTASK_DESC,
    )
    assert sensor.name == expected_name


def test_snapshottask_name_naming_schema_suffix_wins_over_schedule() -> None:
    sensor = _make_sensor(
        TrueNASSnapshotTaskSensor,
        {
            "id": 3,
            "dataset": "tank/data",
            "naming_schema": "auto-%Y-%m-%d_%H-%M_daily",
            "schedule": {
                "minute": "0",
                "hour": "*",
                "dom": "*",
                "month": "*",
                "dow": "*",
            },
        },
        path="snapshottask",
        desc=_SNAPSHOTTASK_DESC,
    )
    assert sensor.name == "tank/data daily"


# ---------------------------
#   TrueNASCloudsyncSensor
# ---------------------------
def _make_cloudsync(data: dict | None = None) -> TrueNASCloudsyncSensor:
    return _make_sensor(
        TrueNASCloudsyncSensor,
        {"id": 9, "description": "backup", **(data or {})},
        path="cloudsync",
    )


async def test_cloudsync_start_invalid_job_logs_and_returns() -> None:
    sensor = _make_cloudsync()
    sensor.coordinator.api.query.return_value = []
    await sensor.start()
    sensor.coordinator.async_run_task.assert_not_awaited()


async def test_cloudsync_start_already_running_skips() -> None:
    sensor = _make_cloudsync()
    sensor.coordinator.api.query.return_value = [{"job": {"state": "RUNNING"}}]
    await sensor.start()
    sensor.coordinator.async_run_task.assert_not_awaited()


async def test_cloudsync_start_success() -> None:
    sensor = _make_cloudsync()
    sensor.coordinator.api.query.return_value = [{"job": {"state": "FINISHED"}}]
    await sensor.start()
    sensor.coordinator.async_run_task.assert_awaited_once_with(
        "cloudsync.sync", 9, "cloudsync"
    )


async def test_cloudsync_stop_invalid_job_returns() -> None:
    sensor = _make_cloudsync()
    sensor.coordinator.api.query.return_value = []
    await sensor.stop()
    sensor.coordinator.api.query.assert_awaited_once()


async def test_cloudsync_stop_not_running_returns() -> None:
    sensor = _make_cloudsync()
    sensor.coordinator.api.query.return_value = [{"job": {"state": "FINISHED"}}]
    await sensor.stop()
    sensor.coordinator.api.query.assert_awaited_once()


async def test_cloudsync_stop_success() -> None:
    sensor = _make_cloudsync()
    sensor.coordinator.api.query.side_effect = [[{"job": {"state": "RUNNING"}}], None]
    await sensor.stop()
    sensor.coordinator.api.query.assert_awaited_with("cloudsync.abort", [9])


# ---------------------------
#   TrueNASDatasetSensor
# ---------------------------
def _make_dataset(data: dict | None = None) -> TrueNASDatasetSensor:
    return _make_sensor(
        TrueNASDatasetSensor,
        {"id": "tank/data", "name": "tank/data", **(data or {})},
        path="dataset",
    )


async def test_dataset_snapshot_success_uses_pool_snapshot() -> None:
    sensor = _make_dataset()
    sensor.coordinator.api.query.return_value = {"id": 1}
    await sensor.snapshot()
    sensor.coordinator.api.query.assert_awaited_once()
    assert sensor.coordinator.api.query.call_args.args[0] == "pool.snapshot.create"


async def test_dataset_snapshot_falls_back_to_zfs_snapshot() -> None:
    sensor = _make_dataset()
    sensor.coordinator.api.query.side_effect = [None, {"id": 1}]
    await sensor.snapshot()
    assert sensor.coordinator.api.query.await_count == 2
    assert sensor.coordinator.api.query.call_args.args[0] == "zfs.snapshot.create"


async def test_dataset_snapshot_both_fail_raises() -> None:
    sensor = _make_dataset()
    sensor.coordinator.api.query.side_effect = [None, None]
    sensor.coordinator.api.error = "no permission"
    with pytest.raises(HomeAssistantError) as exc_info:
        await sensor.snapshot()
    assert exc_info.value.translation_key == "dataset_action_failed"
    assert exc_info.value.translation_placeholders == {
        "action": "snapshot",
        "dataset": "tank/data",
        "host": sensor.coordinator.host,
        "reason": "no permission",
    }


async def test_dataset_lock_rejects_unencrypted() -> None:
    sensor = _make_dataset({"encrypted": False})
    with pytest.raises(ServiceValidationError) as exc_info:
        await sensor.lock()
    assert exc_info.value.translation_key == "dataset_not_encrypted"
    assert exc_info.value.translation_placeholders == {
        "dataset": "tank/data",
        "action": "lock",
    }


async def test_dataset_lock_already_locked_returns_early() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": True})
    await sensor.lock()
    sensor.coordinator.async_refresh.assert_awaited_once()
    sensor.coordinator.api.query.assert_not_awaited()


async def test_dataset_lock_runs_job_to_success() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": False})
    sensor.coordinator.api.query.side_effect = [
        42,
        {"state": "SUCCESS", "result": None},
    ]
    await sensor.lock(force_umount=True)
    assert sensor.coordinator.async_refresh.await_count == 2


async def test_dataset_unlock_rejects_unencrypted() -> None:
    sensor = _make_dataset({"encrypted": False})
    with pytest.raises(ServiceValidationError) as exc_info:
        await sensor.unlock(passphrase="secret")
    assert exc_info.value.translation_key == "dataset_not_encrypted"
    assert exc_info.value.translation_placeholders == {
        "dataset": "tank/data",
        "action": "unlock",
    }


async def test_dataset_unlock_no_passphrase_raises() -> None:
    sensor = _make_dataset({"encrypted": True})
    sensor.coordinator.config_entry.data.pop("dataset_passphrases", None)
    with pytest.raises(ServiceValidationError) as exc_info:
        await sensor.unlock()
    assert exc_info.value.translation_key == "missing_passphrase"
    assert exc_info.value.translation_placeholders == {"dataset": "tank/data"}


async def test_dataset_unlock_already_unlocked_returns_early() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": False})
    await sensor.unlock(passphrase="secret")
    sensor.coordinator.async_refresh.assert_awaited_once()
    sensor.coordinator.api.query.assert_not_awaited()


async def test_dataset_unlock_uses_stored_passphrase() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": True})
    sensor.coordinator.config_entry.data["dataset_passphrases"] = {
        "tank/data": "stored-secret"
    }
    sensor.coordinator.api.query.side_effect = [42, {"state": "SUCCESS", "result": {}}]
    await sensor.unlock()
    job_call = sensor.coordinator.api.query.call_args_list[0]
    assert job_call.args[1][1]["datasets"][0]["passphrase"] == "stored-secret"


async def test_dataset_unlock_job_success_with_failed_entries_raises() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": True})
    sensor.coordinator.api.query.side_effect = [
        42,
        {
            "state": "SUCCESS",
            "result": {"failed": {"tank/data": {"error": "bad passphrase"}}},
        },
    ]
    with pytest.raises(HomeAssistantError) as exc_info:
        await sensor.unlock(passphrase="wrong")
    assert exc_info.value.translation_key == "dataset_action_failed"
    assert exc_info.value.translation_placeholders == {
        "action": "unlock",
        "dataset": "tank/data",
        "host": sensor.coordinator.host,
        "reason": "tank/data: bad passphrase",
    }


async def test_dataset_unlock_job_failed_state_raises() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": True})
    sensor.coordinator.api.query.side_effect = [
        42,
        {"state": "FAILED", "error": "disk error"},
    ]
    with pytest.raises(HomeAssistantError) as exc_info:
        await sensor.unlock(passphrase="secret")
    assert exc_info.value.translation_key == "dataset_action_failed"
    assert exc_info.value.translation_placeholders == {
        "action": "unlock",
        "dataset": "tank/data",
        "host": sensor.coordinator.host,
        "reason": "disk error",
    }


async def test_dataset_run_job_invalid_job_id_raises() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": True})
    sensor.coordinator.api.query.return_value = None
    with pytest.raises(HomeAssistantError) as exc_info:
        await sensor.unlock(passphrase="secret")
    assert exc_info.value.translation_key == "dataset_action_failed"
    assert exc_info.value.translation_placeholders == {
        "action": "unlock",
        "dataset": "tank/data",
        "host": sensor.coordinator.host,
        "reason": "invalid job id",
    }


async def test_dataset_wait_for_job_missing_job_exhausts_retries() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": True})
    sensor.coordinator.api.query.side_effect = [42, None, None, None, None, None]
    with (
        patch("custom_components.truenas_ce.sensor.asyncio.sleep", new=AsyncMock()),
        pytest.raises(HomeAssistantError) as exc_info,
    ):
        await sensor.unlock(passphrase="secret")
    assert exc_info.value.translation_key == "dataset_action_failed"
    assert exc_info.value.translation_placeholders == {
        "action": "unlock",
        "dataset": "tank/data",
        "host": sensor.coordinator.host,
        "reason": "job 42 not found",
    }


async def test_dataset_wait_for_job_timeout_raises() -> None:
    sensor = _make_dataset({"encrypted": True, "locked": True})
    sensor.coordinator.api.query.side_effect = [42, {"state": "RUNNING"}]
    with (
        patch(
            "custom_components.truenas_ce.sensor.asyncio.sleep",
            new=AsyncMock(side_effect=TimeoutError),
        ),
        pytest.raises(HomeAssistantError) as exc_info,
    ):
        await sensor.unlock(passphrase="secret")
    assert exc_info.value.translation_key == "dataset_action_failed"
    assert exc_info.value.translation_placeholders == {
        "action": "unlock",
        "dataset": "tank/data",
        "host": sensor.coordinator.host,
        "reason": "timed out waiting for completion",
    }
    assert isinstance(exc_info.value.__cause__, TimeoutError)


async def test_dataset_passphrase_set_stores_in_config_entry() -> None:
    sensor = _make_dataset()
    sensor.hass = sensor.coordinator.hass
    await sensor.passphrase_set("new-secret")
    sensor.coordinator.hass.config_entries.async_update_entry.assert_called_once()


async def test_dataset_passphrase_set_no_name_raises() -> None:
    sensor = _make_dataset({"name": None})
    sensor._data["name"] = None
    with pytest.raises(ServiceValidationError) as exc_info:
        await sensor.passphrase_set("secret")
    assert exc_info.value.translation_key == "unknown_dataset_name"


# ---------------------------
#   TrueNASAppStatsSensor
# ---------------------------
def _app_stats_desc(key: str = "app_stats_cpu") -> TrueNASSensorEntityDescription:
    return TrueNASSensorEntityDescription(
        key=key, name="CPU", data_path="app_stats", data_attribute="cpu"
    )


def test_app_stats_standard_native_value_and_name() -> None:
    coordinator = make_coordinator(
        data={"app_stats": {"plex": {"app_name": "Plex", "cpu": 12.5}}}
    )
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    assert sensor.native_value == 12.5
    assert sensor.name == "Plex CPU"
    assert sensor.unique_id == "truenas-app_stats_cpu-plex"
    assert sensor.available is True


def test_app_stats_name_without_literal_name_no_translations() -> None:
    """Descriptions that only set translation_key (no literal `name`) must not
    leak HA's UNDEFINED sentinel into the name when no translations are loaded --
    regression test for the fix in PR #66.
    """
    desc = TrueNASSensorEntityDescription(
        key="app_stats_cpu",
        translation_key="app_stats_cpu",
        data_path="app_stats",
        data_attribute="cpu",
    )
    coordinator = make_coordinator(
        data={"app_stats": {"plex": {"app_name": "Plex", "cpu": 12.5}}}
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex")
    sensor.platform_data = None
    assert sensor.name == "Plex app_stats_cpu"


def test_app_stats_name_without_literal_name_translated() -> None:
    desc = TrueNASSensorEntityDescription(
        key="app_stats_cpu",
        translation_key="app_stats_cpu",
        data_path="app_stats",
        data_attribute="cpu",
    )
    coordinator = make_coordinator(
        data={"app_stats": {"plex": {"app_name": "Plex", "cpu": 12.5}}}
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex")
    sensor.platform_data = SimpleNamespace(
        platform_name="truenas_ce",
        domain="sensor",
        platform_translations={
            "component.truenas_ce.entity.sensor.app_stats_cpu.name": "CPU"
        },
    )
    assert sensor.name == "Plex CPU"


def test_app_stats_native_value_none_when_no_data() -> None:
    coordinator = make_coordinator(data={"app_stats": {}})
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    assert sensor.native_value is None


def test_app_stats_native_value_none_when_no_data_attribute() -> None:
    desc = TrueNASSensorEntityDescription(
        key="app_stats_cpu", name="CPU", data_path="app_stats"
    )
    coordinator = make_coordinator(data={"app_stats": {"plex": {"app_name": "Plex"}}})
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex")
    assert sensor.native_value is None


def test_app_stats_network_native_value_converts_bytes_to_kib() -> None:
    coordinator = make_coordinator(
        data={
            "app_stats": {
                "plex": {
                    "app_name": "Plex",
                    "networks": [{"interface_name": "eth0", "rx": 2048}],
                }
            }
        }
    )
    desc = TrueNASSensorEntityDescription(
        key="app_stats_network_rx",
        name="RX",
        data_path="app_stats",
        data_attribute="rx",
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex::eth0")
    assert sensor.native_value == 2.0


def test_app_stats_network_native_value_invalid_conversion_returns_none() -> None:
    coordinator = make_coordinator(
        data={
            "app_stats": {
                "plex": {
                    "app_name": "Plex",
                    "networks": [{"interface_name": "eth0", "rx": "bad"}],
                }
            }
        }
    )
    desc = TrueNASSensorEntityDescription(
        key="app_stats_network_rx",
        name="RX",
        data_path="app_stats",
        data_attribute="rx",
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex::eth0")
    assert sensor.native_value is None


def test_app_stats_network_name_resolved() -> None:
    coordinator = make_coordinator(
        data={
            "app_stats": {
                "plex": {"app_name": "Plex", "networks": [{"interface_name": "eth0"}]}
            }
        }
    )
    desc = TrueNASSensorEntityDescription(
        key="app_stats_network_rx", name="RX", data_path="app_stats"
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex::eth0")
    assert sensor.name == "Plex eth0 RX"


def test_app_stats_network_name_unresolved_uses_base_uid() -> None:
    coordinator = make_coordinator(data={"app_stats": {}})
    desc = TrueNASSensorEntityDescription(
        key="app_stats_network_rx", name="RX", data_path="app_stats"
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex::eth0")
    assert sensor.name == "plex RX"


def test_app_stats_network_name_malformed_uid_returns_none() -> None:
    coordinator = make_coordinator(data={"app_stats": {}})
    desc = TrueNASSensorEntityDescription(
        key="app_stats_network_rx", name="RX", data_path="app_stats"
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "malformed")
    assert sensor.name is None


def test_app_stats_extra_state_attributes_network() -> None:
    coordinator = make_coordinator(
        data={
            "app_stats": {
                "plex": {"app_name": "Plex", "networks": [{"interface_name": "eth0"}]}
            }
        }
    )
    desc = TrueNASSensorEntityDescription(
        key="app_stats_network_rx", name="RX", data_path="app_stats"
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex::eth0")
    attrs = sensor.extra_state_attributes
    assert attrs["app_name"] == "Plex"
    assert attrs["interface_name"] == "eth0"


def test_app_stats_extra_state_attributes_no_data_returns_attribution_only() -> None:
    coordinator = make_coordinator(data={"app_stats": {}})
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    attrs = sensor.extra_state_attributes
    assert "app_name" not in attrs


def test_app_stats_network_stale_interface_is_unavailable() -> None:
    """A stopped app keeps its interfaces as stale stubs; the sensor must go
    unavailable instead of being deleted and re-created on every stop/start."""
    coordinator = make_coordinator(
        data={
            "app_stats": {
                "plex": {
                    "app_name": "Plex",
                    "networks": [
                        {
                            "interface_name": "eth0",
                            "rx_bytes": None,
                            "tx_bytes": None,
                            "stale": True,
                        }
                    ],
                }
            }
        }
    )
    desc = TrueNASSensorEntityDescription(
        key="app_stats_network_rx",
        name="RX",
        data_path="app_stats",
        data_attribute="rx_bytes",
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex::eth0")
    assert sensor.available is False
    assert sensor.native_value is None
    assert sensor.name == "Plex eth0 RX"


def test_app_stats_network_live_interface_is_available() -> None:
    coordinator = make_coordinator(
        data={
            "app_stats": {
                "plex": {
                    "app_name": "Plex",
                    "networks": [
                        {"interface_name": "eth0", "rx_bytes": 2048, "tx_bytes": 1}
                    ],
                }
            }
        }
    )
    desc = TrueNASSensorEntityDescription(
        key="app_stats_network_rx",
        name="RX",
        data_path="app_stats",
        data_attribute="rx_bytes",
    )
    sensor = TrueNASAppStatsSensor(coordinator, desc, "plex::eth0")
    assert sensor.available is True
    assert sensor.native_value == 2.0


# ---------------------------
#   TrueNASAppStatsSensor -- restore-on-restart fallback
# ---------------------------
async def test_app_stats_seed_restored_value_when_no_data() -> None:
    """No live app_stats data yet (e.g. right after a restart, before
    TrueNAS's mandatory post-subscribe warm-up interval has elapsed) -- a
    restored last-known value is staged and reported as the current state,
    and the entity is available despite the still-empty ``_data``."""
    coordinator = make_coordinator(data={"app_stats": {}})
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SensorExtraStoredData(12.5, "%")
    )
    await sensor._seed_restored_value_if_needed()
    assert sensor._awaiting_first_app_stats_event is True
    assert sensor.native_value == 12.5
    assert sensor.available is True


async def test_app_stats_seed_restored_value_skipped_when_data_present() -> None:
    """A restart that lands after the first event already arrived (or a
    reload of an already-running entity) must not overwrite live data with a
    stale restored one -- the whole point is only to bridge the startup gap."""
    coordinator = make_coordinator(
        data={"app_stats": {"plex": {"app_name": "Plex", "cpu": 12.5}}}
    )
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    sensor.async_get_last_sensor_data = AsyncMock()
    await sensor._seed_restored_value_if_needed()
    sensor.async_get_last_sensor_data.assert_not_awaited()
    assert sensor._awaiting_first_app_stats_event is False
    assert sensor.native_value == 12.5


async def test_app_stats_seed_restored_value_skipped_for_network_sensor() -> None:
    """Network (rx/tx) sensors stay purely data-driven and never receive the
    restore-on-restart fallback -- unlike standard sensors, a still-empty
    interface reading after a restart is expected to report unavailable."""
    coordinator = make_coordinator(data={"app_stats": {}})
    sensor = TrueNASAppStatsSensor(coordinator, _net_desc(), "plex::eth0")
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SensorExtraStoredData(12.5, "KiB/s")
    )
    await sensor._seed_restored_value_if_needed()
    sensor.async_get_last_sensor_data.assert_not_awaited()
    assert sensor._awaiting_first_app_stats_event is False
    assert sensor.native_value is None


async def test_app_stats_seed_restored_value_noop_when_nothing_stored() -> None:
    """A brand-new app with no prior recorder history has nothing to restore
    -- falls back to today's existing "unavailable until first event" behavior."""
    coordinator = make_coordinator(data={"app_stats": {}})
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    sensor.async_get_last_sensor_data = AsyncMock(return_value=None)
    await sensor._seed_restored_value_if_needed()
    assert sensor._awaiting_first_app_stats_event is False
    assert sensor.native_value is None
    assert sensor.available is False


async def test_app_stats_restored_flag_cleared_once_real_data_arrives() -> None:
    """The moment a real app.stats event lands, the restored placeholder is
    dropped -- so a genuinely removed app still goes unavailable normally
    afterwards instead of showing a frozen value forever."""
    coordinator = make_coordinator(data={"app_stats": {}})
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    sensor._restored_native_value = 9.9
    sensor._awaiting_first_app_stats_event = True

    coordinator.data["app_stats"]["plex"] = {"app_name": "Plex", "cpu": 42.0}
    sensor._refresh_data()

    assert sensor._awaiting_first_app_stats_event is False
    assert sensor.native_value == 42.0


async def test_app_stats_restored_flag_survives_refresh_while_still_empty() -> None:
    """A poll cycle that still has no app_stats data yet (still inside the
    warm-up window) must not clear the restored fallback prematurely -- as
    long as the app is still known (see get_known_app_names())."""
    coordinator = make_coordinator(
        data={"app": {"plex": {"name": "plex"}}, "app_stats": {}}
    )
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    sensor._restored_native_value = 9.9
    sensor._awaiting_first_app_stats_event = True

    sensor._refresh_data()

    assert sensor._awaiting_first_app_stats_event is True
    assert sensor.native_value == 9.9


async def test_app_stats_restored_flag_cleared_when_app_no_longer_known() -> None:
    """If the app disappears from ds["app"] before its first real app.stats
    event ever arrives, the restored placeholder must be dropped -- otherwise
    it would report a frozen "available" value forever (nothing else ever
    clears the flag in that case, since _data never becomes truthy again).
    """
    coordinator = make_coordinator(data={"app": {}, "app_stats": {}})
    sensor = TrueNASAppStatsSensor(coordinator, _app_stats_desc(), "plex")
    sensor._restored_native_value = 9.9
    sensor._awaiting_first_app_stats_event = True

    sensor._refresh_data()

    assert sensor._awaiting_first_app_stats_event is False
    assert sensor.native_value is None


async def test_app_stats_network_restored_flag_survives_refresh_while_still_empty() -> (
    None
):
    """Defensive regression guard: network sensors never get
    ``_awaiting_first_app_stats_event`` set to True via the normal seeding
    path (see test_app_stats_seed_restored_value_skipped_for_network_sensor),
    but _refresh_data() must still behave correctly if the flag were ever set
    by some other means -- the composite network uid ("plex::eth0") must be
    resolved back to its base app name ("plex") before checking
    get_known_app_names(), not compared to it directly.
    """
    coordinator = make_coordinator(
        data={"app": {"plex": {"name": "plex"}}, "app_stats": {}}
    )
    sensor = TrueNASAppStatsSensor(coordinator, _net_desc(), "plex::eth0")
    sensor._restored_native_value = 9.9
    sensor._awaiting_first_app_stats_event = True

    sensor._refresh_data()

    assert sensor._awaiting_first_app_stats_event is True
    assert sensor.native_value == 9.9
    assert sensor.available is True
