"""Real-``hass`` coverage for entity.py's platform-setup wiring.

``_cleanup_orphaned_entities`` and ``async_add_entities`` both need a real
entity/device registry (``er.async_get``/``dr.async_get``) and, for
``async_add_entities``, the ``entity_platform`` context var that only exists
while a platform's own ``async_setup_entry`` is actually running -- none of
this can be faked with a bare-instance/``SimpleNamespace`` coordinator, unlike
most of this test suite. Like ``test_config_flow_flows.py``/``test_services.py``,
this therefore needs ``pytest-homeassistant-custom-component`` and only runs in
CI (see ``conftest.py``'s ``collect_ignore_glob`` for why it can't run on this
repo's Windows dev machine).
"""

from __future__ import annotations

import asyncio
from contextlib import AbstractContextManager, nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_NAME, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform as ep
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.truenas_ce as init_module
from custom_components.truenas_ce import sensor as sensor_mod
from custom_components.truenas_ce.const import (
    CONF_MONITORED_GROUPS,
    CONF_SYSTEM_ID,
    DOMAIN,
    GROUP_DATA_PATHS,
    LEGACY_DOMAIN,
    MONITOR_GROUP_SNAPSHOTS,
)
from custom_components.truenas_ce.entity import (
    _cleanup_orphaned_entities,
    _legacy_format_unique_id,
    _lowercased_unique_id,
    format_unique_id,
    migrate_entry_identity_namespace,
    migrate_legacy_device_identifier,
    migrate_legacy_unique_ids,
    resolve_entry_identity,
)
from custom_components.truenas_ce.migration import (
    async_adopt_legacy_entities,
    finalize_legacy_adoption,
)
from custom_components.truenas_ce.sensor_types import (
    SENSOR_TYPES,
    TrueNASSensorEntityDescription,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


# Entry-scoped device lookup (and per-entry identifier uniqueness) only exists
# on HA >= 2026.8; older cores -- incl. the one CI's pinned
# pytest-homeassistant-custom-component installs -- keep global identifiers and
# must go through the deprecated-but-only lookup.
_HAS_ENTRY_SCOPED_LOOKUP = hasattr(dr.DeviceRegistry, "async_get_devices")
_requires_entry_scoped_lookup = pytest.mark.skipif(
    not _HAS_ENTRY_SCOPED_LOOKUP,
    reason="per-entry device identifiers need Home Assistant >= 2026.8",
)
_requires_shared_devices = pytest.mark.skipif(
    _HAS_ENTRY_SCOPED_LOOKUP,
    reason="devices are shared between entries only before Home Assistant 2026.8",
)


# ---------------------------
#   migrate_entry_identity_namespace
# ---------------------------
async def test_migrate_entry_identity_namespace_renames_existing_records(
    hass: HomeAssistant,
) -> None:
    """Upgrading past the old CONF_NAME-based identity must not orphan the
    pre-existing registry records -- they get renamed in place instead of
    being left behind for new, identity-based duplicates to replace them.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"},
    )
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "TrueNAS_truenas.local")},
    )
    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "truenas-uptime", config_entry=entry, device_id=device.id
    )

    migrate_entry_identity_namespace(hass, entry)

    migrated_entity = ent_reg.async_get(entity.entity_id)
    assert migrated_entity is not None
    assert migrated_entity.unique_id == "system-guid-123-uptime"

    migrated_device = dev_reg.async_get(device.id)
    assert migrated_device is not None
    assert migrated_device.identifiers == {(DOMAIN, "system-guid-123_truenas.local")}


async def test_migrate_entry_identity_namespace_noop_when_identity_unchanged(
    hass: HomeAssistant,
) -> None:
    """No CONF_SYSTEM_ID and entry_id already equal to CONF_NAME: nothing to rename."""
    entry = MockConfigEntry(
        entry_id="TrueNAS", domain=DOMAIN, data={CONF_NAME: "TrueNAS"}
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "truenas-uptime", config_entry=entry
    )

    migrate_entry_identity_namespace(hass, entry)

    migrated_entity = ent_reg.async_get(entity.entity_id)
    assert migrated_entity is not None
    assert migrated_entity.unique_id == "truenas-uptime"


@_requires_shared_devices
async def test_migrate_entry_identity_namespace_skips_shared_device(
    hass: HomeAssistant,
) -> None:
    """A device shared by two entries (same old display name + pool name)
    must not have its identifiers rewritten for just one of them -- that
    would misattribute it once the other entry's own migration pass runs
    (Sourcery finding on the initial version of this migration).
    """
    entry_a = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-aaa"}
    )
    entry_a.add_to_hass(hass)
    entry_b = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-bbb"}
    )
    entry_b.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    shared_device = dev_reg.async_get_or_create(
        config_entry_id=entry_a.entry_id, identifiers={(DOMAIN, "TrueNAS_tank")}
    )
    dev_reg.async_get_or_create(
        config_entry_id=entry_b.entry_id, identifiers={(DOMAIN, "TrueNAS_tank")}
    )

    migrate_entry_identity_namespace(hass, entry_a)

    untouched_device = dev_reg.async_get(shared_device.id)
    assert untouched_device is not None
    assert untouched_device.identifiers == {(DOMAIN, "TrueNAS_tank")}


@_requires_entry_scoped_lookup
async def test_migrate_entry_identity_namespace_renames_per_entry_device(
    hass: HomeAssistant,
) -> None:
    """Since HA 2026.8 each entry owns its own device record even for the same
    old identifier, so nothing is shared: this entry's device is renamed in
    place and the other entry's device stays untouched."""
    entry_a = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-aaa"}
    )
    entry_a.add_to_hass(hass)
    entry_b = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-bbb"}
    )
    entry_b.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    own_device = dev_reg.async_get_or_create(
        config_entry_id=entry_a.entry_id, identifiers={(DOMAIN, "TrueNAS_tank")}
    )
    other_device = dev_reg.async_get_or_create(
        config_entry_id=entry_b.entry_id, identifiers={(DOMAIN, "TrueNAS_tank")}
    )
    assert own_device.id != other_device.id

    migrate_entry_identity_namespace(hass, entry_a)

    migrated_device = dev_reg.async_get(own_device.id)
    assert migrated_device is not None
    assert migrated_device.identifiers == {(DOMAIN, "system-aaa_tank")}
    other = dev_reg.async_get(other_device.id)
    assert other is not None
    assert other.identifiers == {(DOMAIN, "TrueNAS_tank")}


# ---------------------------
#   migrate_legacy_device_identifier
# ---------------------------
async def test_migrate_legacy_device_identifier_renames_existing_record(
    hass: HomeAssistant,
) -> None:
    """The System device's old ``identity_hostname`` identifier must be
    renamed in place to the new hostname-free format -- otherwise every
    existing installation would get a second, duplicate System device the
    next time it starts, orphaning the original (area assignment, history).
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"}
    )
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "system-guid-123_truenas.local")},
    )

    migrate_legacy_device_identifier(
        hass, entry.entry_id, "system-guid-123", "truenas.local"
    )

    migrated_device = dev_reg.async_get(device.id)
    assert migrated_device is not None
    assert migrated_device.identifiers == {(DOMAIN, "system-guid-123")}


async def test_migrate_legacy_device_identifier_noop_when_no_legacy_record(
    hass: HomeAssistant,
) -> None:
    """Nothing to rename when the System device already uses the current
    (hostname-free) identifier, or doesn't exist yet -- must not raise or
    create a device."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"}
    )
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "system-guid-123")},
    )

    migrate_legacy_device_identifier(
        hass, entry.entry_id, "system-guid-123", "truenas.local"
    )

    untouched_device = dev_reg.async_get(device.id)
    assert untouched_device is not None
    assert untouched_device.identifiers == {(DOMAIN, "system-guid-123")}


def _forbid_deprecated_device_lookup() -> AbstractContextManager[Any]:
    """Fail loudly if code under test calls the deprecated lookup (#140),
    on cores where a replacement exists."""
    if not _HAS_ENTRY_SCOPED_LOOKUP:
        return nullcontext()
    return patch.object(
        dr.DeviceRegistry,
        "async_get_device",
        side_effect=AssertionError("deprecated async_get_device called"),
    )


@_requires_entry_scoped_lookup
async def test_migrate_legacy_device_identifier_ignores_other_entry_device(
    hass: HomeAssistant,
) -> None:
    """Device identifiers are only unique per config entry (#140): a legacy
    identifier owned by *another* entry's device must not be renamed by this
    entry's migration -- and the lookup must not hit the deprecated
    ``device_registry.async_get_device``."""
    entry_a = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"}
    )
    entry_a.add_to_hass(hass)
    entry_b = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"}
    )
    entry_b.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    other_device = dev_reg.async_get_or_create(
        config_entry_id=entry_b.entry_id,
        identifiers={(DOMAIN, "system-guid-123_truenas.local")},
    )

    with _forbid_deprecated_device_lookup():
        migrate_legacy_device_identifier(
            hass, entry_a.entry_id, "system-guid-123", "truenas.local"
        )

    untouched_device = dev_reg.async_get(other_device.id)
    assert untouched_device is not None
    assert untouched_device.identifiers == {(DOMAIN, "system-guid-123_truenas.local")}


@_requires_entry_scoped_lookup
async def test_migrate_legacy_device_identifier_other_entry_target_no_collision(
    hass: HomeAssistant,
) -> None:
    """Another entry already owning the *target* identifier is no collision
    since identifiers are per-entry (#140): this entry's legacy device is
    renamed in place without raising, the other entry's device untouched."""
    entry_a = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"}
    )
    entry_a.add_to_hass(hass)
    entry_b = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"}
    )
    entry_b.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    own_device = dev_reg.async_get_or_create(
        config_entry_id=entry_a.entry_id,
        identifiers={(DOMAIN, "system-guid-123_truenas.local")},
    )
    other_device = dev_reg.async_get_or_create(
        config_entry_id=entry_b.entry_id, identifiers={(DOMAIN, "system-guid-123")}
    )

    with _forbid_deprecated_device_lookup():
        migrate_legacy_device_identifier(
            hass, entry_a.entry_id, "system-guid-123", "truenas.local"
        )

    migrated_device = dev_reg.async_get(own_device.id)
    assert migrated_device is not None
    assert migrated_device.identifiers == {(DOMAIN, "system-guid-123")}
    other = dev_reg.async_get(other_device.id)
    assert other is not None
    assert other.identifiers == {(DOMAIN, "system-guid-123")}


async def test_migrate_legacy_device_identifier_removes_empty_same_entry_duplicate(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A same-entry device already owning the target identifier wins: the
    now-empty legacy duplicate is removed instead of raising a collision."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"}
    )
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    legacy_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "system-guid-123_truenas.local")},
    )
    real_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "system-guid-123")}
    )

    with _forbid_deprecated_device_lookup():
        migrate_legacy_device_identifier(
            hass, entry.entry_id, "system-guid-123", "truenas.local"
        )

    assert dev_reg.async_get(legacy_device.id) is None
    assert dev_reg.async_get(real_device.id) is not None
    assert "removing duplicate device" in caplog.text


# ---------------------------
#   migrate_legacy_unique_ids
# ---------------------------
_DATASET_DESC = TrueNASSensorEntityDescription(
    key="dataset_used",
    name="Used",
    data_path="dataset",
    data_reference="id",
    func="TrueNASEntity",
)


async def test_migrate_legacy_unique_ids_renames_lossy_reference(
    hass: HomeAssistant,
) -> None:
    """A dataset unique_id built with the old slugify()-based format must be
    renamed in place to the new format -- otherwise the entity_id, history
    and any automations referencing it would be silently replaced by a new,
    differently-IDed entity on upgrade.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(data={"dataset": {"tank/a-b": {"id": "tank/a-b"}}})

    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "system-guid-dataset_used-tank_a_b",  # old slugify()-based id
        config_entry=entry,
    )

    renames = migrate_legacy_unique_ids(hass, entry, coordinator, [_DATASET_DESC])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == format_unique_id(
        "system-guid", "dataset_used", "tank/a-b"
    )
    # The applied map is returned for the legacy-domain adoption to reuse.
    assert renames["system-guid-dataset_used-tank_a_b"] == migrated.unique_id


async def test_migrate_legacy_unique_ids_leaves_previous_collision_unrenamed(
    hass: HomeAssistant,
) -> None:
    """Two datasets that used to collide onto the same slugified unique_id
    (only one of which could ever be registered) must NOT be guessed at:
    which live reference the single legacy entry actually belonged to is
    unrecoverable, so renaming it to either one risks reassigning its
    history to the wrong dataset. It must be left unrenamed instead
    (Sourcery finding on the initial version of this migration).
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        data={
            "dataset": {
                "tank/a-b": {"id": "tank/a-b"},
                "tank/a_b": {"id": "tank/a_b"},
            }
        }
    )

    ent_reg = er.async_get(hass)
    # Only "tank/a-b" ever made it into the registry; "tank/a_b" was silently
    # dropped as a duplicate under the old algorithm.
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "system-guid-dataset_used-tank_a_b",
        config_entry=entry,
    )

    migrate_legacy_unique_ids(hass, entry, coordinator, [_DATASET_DESC])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == "system-guid-dataset_used-tank_a_b"


async def test_migrate_legacy_unique_ids_leaves_partial_collision_unrenamed(
    hass: HomeAssistant,
) -> None:
    """A collision is still a collision when one of the two live references
    happens to already equal its own legacy slug (e.g. "tank_a_b", unaffected
    by the fix) while the other one ("tank/a-b") collides onto that same
    slug. Skipping the unaffected side early must not hide that collision --
    the shared legacy entry must be left unrenamed either way (Sourcery
    finding on an earlier version of this migration).
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        data={
            "dataset": {
                "tank/a-b": {"id": "tank/a-b"},
                "tank_a_b": {"id": "tank_a_b"},
            }
        }
    )

    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "system-guid-dataset_used-tank_a_b",
        config_entry=entry,
    )

    migrate_legacy_unique_ids(hass, entry, coordinator, [_DATASET_DESC])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == "system-guid-dataset_used-tank_a_b"


async def test_migrate_legacy_unique_ids_noop_for_unaffected_reference(
    hass: HomeAssistant,
) -> None:
    """A reference unaffected by the fix (e.g. plain alnum) must not be touched."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(data={"dataset": {"tank": {"id": "tank"}}})

    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        format_unique_id("system-guid", "dataset_used", "tank"),
        config_entry=entry,
    )

    migrate_legacy_unique_ids(hass, entry, coordinator, [_DATASET_DESC])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == format_unique_id("system-guid", "dataset_used", "tank")


async def test_migrate_legacy_unique_ids_renames_composite_only_reference(
    hass: HomeAssistant,
) -> None:
    """A composite-reference description without a plain ``data_reference``
    (e.g. per-app network sensors) is a valid configuration -- see
    ``TrueNASEntityDescription.__post_init__`` -- and must still be migrated
    (Sourcery finding on the initial version of this migration).
    """
    net_desc = TrueNASSensorEntityDescription(
        key="net_rx",
        name="RX",
        data_path="app_stats",
        data_dynamic_keys=True,
        data_composite_references=("networks", "interface_name"),
        func="TrueNASEntity",
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        data={
            "app_stats": {
                "immich-server": {"networks": [{"interface_name": "eth0"}]},
            }
        }
    )

    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        _legacy_format_unique_id("system-guid", "net_rx", "immich-server::eth0"),
        config_entry=entry,
    )

    migrate_legacy_unique_ids(hass, entry, coordinator, [net_desc])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == format_unique_id(
        "system-guid", "net_rx", "immich-server::eth0"
    )


async def test_migrate_legacy_unique_ids_renames_lowercased_reference(
    hass: HomeAssistant,
) -> None:
    """A dataset unique_id built with the previous lowercased-only format
    must be renamed in place to the case-preserving format -- otherwise the
    entity_id, history and any automations referencing it would be silently
    replaced by a new, differently-IDed entity on upgrade.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(data={"dataset": {"tank/Data": {"id": "tank/Data"}}})

    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        _lowercased_unique_id("system-guid", "dataset_used", "tank/Data"),
        config_entry=entry,
    )

    migrate_legacy_unique_ids(hass, entry, coordinator, [_DATASET_DESC])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == format_unique_id(
        "system-guid", "dataset_used", "tank/Data"
    )


async def test_migrate_legacy_unique_ids_leaves_case_collision_unrenamed(
    hass: HomeAssistant,
) -> None:
    """Two datasets that used to collide onto the same lowercased unique_id
    (only one of which could ever be registered) must NOT be guessed at --
    left unrenamed instead, same as a slugify collision.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        data={
            "dataset": {
                "tank/Data": {"id": "tank/Data"},
                "tank/data": {"id": "tank/data"},
            }
        }
    )

    ent_reg = er.async_get(hass)
    # Only "tank/Data" ever made it into the registry; "tank/data" was
    # silently dropped as a duplicate under the old algorithm.
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        _lowercased_unique_id("system-guid", "dataset_used", "tank/Data"),
        config_entry=entry,
    )

    migrate_legacy_unique_ids(hass, entry, coordinator, [_DATASET_DESC])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == _lowercased_unique_id(
        "system-guid", "dataset_used", "tank/Data"
    )


_CERT_DESC = TrueNASSensorEntityDescription(
    key="certificate_expiry",
    name="Certificate expiry",
    data_path="certificate",
    data_reference="identity",
    data_legacy_reference="name",
    func="TrueNASEntity",
)


async def test_migrate_legacy_unique_ids_renames_moved_reference_field(
    hass: HomeAssistant,
) -> None:
    """A description whose reference field moved (#113: certificates keyed by
    ``name`` moved to the stable ``identity``/common-name field) must rename
    the registry entry built from the old field to the new field's value --
    otherwise every certificate rotated by an external ACME tool would keep
    orphaning its sensor on every renewal, even after the fix ships.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    # The current poll's "name" must match what the not-yet-migrated live
    # entity's unique_id was built from -- migration runs right after
    # upgrading, using the current data, so it can only reverse-map a
    # reference that is still present in this same poll (see the
    # module docstring on ``migrate_legacy_unique_ids`` for the equivalent
    # tradeoff on a reference that already vanished before the upgrade).
    coordinator = SimpleNamespace(
        data={
            "certificate": {
                "nas.example.com": {
                    "name": "letsencrypt-2026-08-27-090000",
                    "identity": "nas.example.com",
                }
            }
        }
    )

    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        format_unique_id(
            "system-guid", "certificate_expiry", "letsencrypt-2026-08-27-090000"
        ),
        config_entry=entry,
    )

    migrate_legacy_unique_ids(hass, entry, coordinator, [_CERT_DESC])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == format_unique_id(
        "system-guid", "certificate_expiry", "nas.example.com"
    )


async def test_migrate_legacy_unique_ids_leaves_moved_reference_collision_unrenamed(
    hass: HomeAssistant,
) -> None:
    """Two certificates whose *old* name happens to equal another's must not
    be guessed at -- same collision-safety as the lossy-reference migration.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        data={
            "certificate": {
                "nas.example.com": {
                    "name": "shared-name",
                    "identity": "nas.example.com",
                },
                "other.example.com": {
                    "name": "shared-name",
                    "identity": "other.example.com",
                },
            }
        }
    )

    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        format_unique_id("system-guid", "certificate_expiry", "shared-name"),
        config_entry=entry,
    )

    migrate_legacy_unique_ids(hass, entry, coordinator, [_CERT_DESC])

    migrated = ent_reg.async_get(entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == format_unique_id(
        "system-guid", "certificate_expiry", "shared-name"
    )


async def test_migrate_covers_every_reference_bearing_description_in_prod(
    hass: HomeAssistant,
) -> None:
    """A 2.8.0-shaped registry must upgrade cleanly for every description.

    Regression coverage for the incident where per-app network sensors
    (``data_composite_references``) were silently skipped by an earlier
    version of this migration and got orphaned on upgrade: instead of
    hand-picking one or two example descriptions like the tests above, this
    walks the *real*, current ``_ALL_DESCRIPTIONS`` (every sensor,
    binary_sensor, switch and update description actually shipped) and
    proves each reference-bearing one -- scalar (``data_reference``) or
    composite (``data_composite_references``) alike -- gets renamed from its
    old, pre-2.9 unique_id to its current one by
    ``migrate_entry_identity_namespace`` + ``migrate_legacy_unique_ids``
    (the same two passes ``async_setup_entry`` runs, in the same order,
    before orphan cleanup ever sees the registry). If a future description
    reintroduces the same gap, this fails without needing a new hand-written
    case.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid-123"},
    )
    entry.add_to_hass(hass)
    old_identity = "TrueNAS"
    new_identity = resolve_entry_identity(entry)

    data: dict[str, dict[str, Any]] = {}
    ent_reg = er.async_get(hass)
    # entity_id -> (old unique_id it was created with, new unique_id it must
    # carry after both migration passes)
    expected: dict[str, tuple[str, str]] = {}
    scalar_count = 0
    composite_count = 0

    for description in init_module._ALL_DESCRIPTIONS:
        if not description.data_path:
            continue
        uid = f"test-uid-{description.key}"
        if description.data_composite_references:
            container_key, leaf_key = description.data_composite_references
            data.setdefault(description.data_path, {})[uid] = {
                container_key: [{leaf_key: "Test-Ref"}]
            }
            reference: str = f"{uid}::Test-Ref"
            composite_count += 1
        elif description.data_reference:
            reference = f"Test-Ref-{description.key}"
            data.setdefault(description.data_path, {})[uid] = {
                description.data_reference: reference
            }
            scalar_count += 1
        else:
            continue

        old_uid = _legacy_format_unique_id(old_identity, description.key, reference)
        new_uid = format_unique_id(new_identity, description.key, reference)
        registry_entry = ent_reg.async_get_or_create(
            "sensor", DOMAIN, old_uid, config_entry=entry
        )
        expected[registry_entry.entity_id] = (old_uid, new_uid)

    # Sanity check the fixture actually exercised both reference categories,
    # not just a nonzero total -- a fixed size threshold on the combined
    # count would silently pass even if one category dropped to zero.
    assert scalar_count > 0
    assert composite_count > 0

    coordinator = SimpleNamespace(data=data)
    migrate_entry_identity_namespace(hass, entry)
    migrate_legacy_unique_ids(hass, entry, coordinator, init_module._ALL_DESCRIPTIONS)

    for entity_id, (old_uid, new_uid) in expected.items():
        migrated = ent_reg.async_get(entity_id)
        assert migrated is not None, (
            f"registry record for legacy unique_id {old_uid!r} was removed "
            "instead of renamed -- this would orphan its history on upgrade"
        )
        assert migrated.unique_id == new_uid, (
            f"legacy unique_id {old_uid!r} migrated to "
            f"{migrated.unique_id!r}, expected {new_uid!r}"
        )


# ---------------------------
#   _cleanup_orphaned_entities
# ---------------------------
async def test_cleanup_orphaned_entities_removes_stale_entity_and_empty_device(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_NAME: "TrueNAS"})
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(last_update_success=True, system_device_id=None)

    dev_reg = dr.async_get(hass)
    live_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "live-device")}
    )
    empty_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "empty-device")}
    )

    ent_reg = er.async_get(hass)
    active_entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "truenas-active-id",
        config_entry=entry,
        device_id=live_device.id,
    )
    orphan_entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "truenas-live-base-orphan",
        config_entry=entry,
        device_id=empty_device.id,
    )
    unrelated_entity = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "truenas-unrelated-id", config_entry=entry
    )

    with patch.object(
        init_module,
        "_collect_active_unique_ids",
        return_value=({"truenas-active-id"}, {"truenas-live-base"}),
    ):
        _cleanup_orphaned_entities(hass, entry, coordinator)

    assert ent_reg.async_get(active_entity.entity_id) is not None
    assert ent_reg.async_get(orphan_entity.entity_id) is None
    assert ent_reg.async_get(unrelated_entity.entity_id) is not None
    assert dev_reg.async_get(live_device.id) is not None
    assert dev_reg.async_get(empty_device.id) is None


async def test_cleanup_keeps_freshly_registered_empty_system_device(
    hass: HomeAssistant,
) -> None:
    """The System device must survive cleanup while it has no entities yet (#196).

    On a fresh install ``async_setup_entry`` registers the System device and
    runs cleanup before any platform attached an entity to it. Removing it
    there left ``coordinator.system_device_id`` dangling, so every other
    device's ``via_device_id`` link was rejected and their entities dropped.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_NAME: "TrueNAS"})
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    system_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "system-device")}
    )
    empty_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "empty-device")}
    )
    coordinator = SimpleNamespace(
        last_update_success=True, system_device_id=system_device.id
    )

    with patch.object(
        init_module, "_collect_active_unique_ids", return_value=(set(), set())
    ):
        _cleanup_orphaned_entities(hass, entry, coordinator)

    assert dev_reg.async_get(system_device.id) is not None
    # Other empty devices are still cleaned up as before.
    assert dev_reg.async_get(empty_device.id) is None


async def test_cleanup_orphaned_entities_noop_after_failed_refresh(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_NAME: "TrueNAS"})
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(last_update_success=False)

    ent_reg = er.async_get(hass)
    stale_entity = ent_reg.async_get_or_create(
        "sensor", DOMAIN, "truenas-live-base-orphan", config_entry=entry
    )

    with patch.object(init_module, "_collect_active_unique_ids") as collect_mock:
        _cleanup_orphaned_entities(hass, entry, coordinator)
    collect_mock.assert_not_called()
    assert ent_reg.async_get(stale_entity.entity_id) is not None


async def test_cleanup_keeps_entities_when_dynamic_domain_is_empty(
    hass: HomeAssistant,
) -> None:
    """An empty ``app_stats`` payload must not wipe the app-stats entities.

    ``app.stats`` is a subscription-fed domain: right after a restart the
    coordinator has no sample yet, so the whole domain is legitimately empty
    for one poll. Running the real ``_collect_active_unique_ids`` here (not a
    patched one) is the point of this test -- it is the collection step that
    used to report the base as live and hand cleanup a full set of "orphans".
    """
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_NAME: "TrueNAS"})
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        last_update_success=True,
        system_device_id=None,
        config_entry=entry,
        data={"app_stats": {}},
        # "myapp" is installed (known via ds["app"]) but hasn't sent its
        # first app.stats event yet -- the standard-sensor active set is now
        # judged against this, not against the (still empty) app_stats data.
        get_known_app_names=lambda: {"myapp"},
    )

    ent_reg = er.async_get(hass)
    app_entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        format_unique_id("TrueNAS", "app_stats_cpu", "myapp"),
        config_entry=entry,
    )

    _cleanup_orphaned_entities(hass, entry, coordinator)

    assert ent_reg.async_get(app_entity.entity_id) is not None


@pytest.mark.parametrize(
    "disabled_by", [None, er.RegistryEntryDisabler.INTEGRATION], ids=["on", "off"]
)
async def test_cleanup_removes_buttons_of_a_vanished_scrub_task(
    hass: HomeAssistant, disabled_by: er.RegistryEntryDisabler | None
) -> None:
    """Buttons of an exported pool's scrub task go, enabled or not (#252).

    A re-imported pool gets a new scrub task id, hence new button unique_ids.
    The old task's registry entries (disabled when "enable newly added
    entities" is off) used to stay and push the new entity_ids to ``_2``.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_NAME: "TrueNAS", CONF_SYSTEM_ID: "system-guid"}
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        last_update_success=True,
        system_device_id=None,
        config_entry=entry,
        data={"scrub": {"3": {"id": 3, "pool_name": "tank"}}},
        get_known_app_names=set,
    )
    ent_reg = er.async_get(hass)

    def _button(key: str, task_id: str | None, **kwargs: Any) -> er.RegistryEntry:
        uid = format_unique_id("system-guid", key, task_id)
        return ent_reg.async_get_or_create(
            "button", DOMAIN, uid, config_entry=entry, **kwargs
        )

    stale = _button(
        "scrub_run",
        "4",
        disabled_by=disabled_by,
        suggested_object_id="tank_scrub_run",
    )
    kept = _button("scrub_run", "3", suggested_object_id="other_scrub_run")
    refresh = _button("system_refresh", None)
    assert stale.entity_id == "button.tank_scrub_run"

    _cleanup_orphaned_entities(hass, entry, coordinator)

    assert ent_reg.async_get(stale.entity_id) is None
    assert ent_reg.async_get(kept.entity_id) is not None
    assert ent_reg.async_get(refresh.entity_id) is not None
    # The symptom of #252: the re-imported pool's new button gets the free id.
    reimported = _button("scrub_run", "9", suggested_object_id="tank_scrub_run")
    assert reimported.entity_id == "button.tank_scrub_run"


# ---------------------------
#   async_add_entities (via a real platform-setup pass)
# ---------------------------
def _fake_api(extra_responses: dict[str, Any] | None = None) -> SimpleNamespace:
    """A fake TrueNASAPI returning a minimal but valid system.info payload.

    Every other query returns None -- matching the coordinator's normal
    handling of a not-yet-responding TrueNAS -- unless ``extra_responses``
    overrides it for a specific method. The coordinator's core jobs (disk,
    scrub, app, alerts, certificates, arc, smb, pool, update-check, ...) run
    unconditionally every update regardless of monitored groups, so a caller
    only needs to override the one query it actually cares about; this keeps
    the platform-forward pass real while avoiding any actual network I/O.

    system.info must carry a real "hostname" -- the coordinator's
    essential-hostname check (see ``TrueNASCoordinator._async_update_data``)
    treats a dict-shaped reply without one as a failed poll and aborts setup,
    so an empty payload here would fail these tests before they reach the
    entity-creation behaviour they actually exercise.

    ``Any`` mirrors ``TrueNASAPI.query()``'s own return type -- per-method
    structural types aren't modelled here because production code (see
    ``apiparser.parse_api``) is deliberately defensive about API response
    shapes rather than trusting a fixed schema.
    """
    responses = extra_responses or {}

    async def _query(method: str, *args: object, **kwargs: object) -> Any:
        if method in responses:
            return responses[method]
        return {"hostname": "truenas.local"} if method == "system.info" else None

    # ``TrueNASState`` (aiotruenas's domain layer) calls ``client.call(...)``
    # directly for migrated endpoints instead of going through
    # ``TrueNASAPI.query()`` -- route both through the same ``responses``
    # dict so ``extra_responses`` works regardless of which path a given
    # endpoint currently uses.
    fake_client = SimpleNamespace(call=AsyncMock(side_effect=_query))

    return SimpleNamespace(
        connected=MagicMock(return_value=True),
        connect=AsyncMock(return_value=True),
        close=AsyncMock(),
        query=AsyncMock(side_effect=_query),
        client=fake_client,
        error="",
        scheme="ws",
    )


async def test_async_setup_entry_creates_entities_via_real_platform_setup(
    hass: HomeAssistant,
) -> None:
    """A real ``async_setup_entry`` run forwards to every platform, so this
    exercises ``entity.async_add_entities``'s live wiring (service
    registration, dispatcher-connect, coordinator-identity check, entity
    creation) exactly as production does -- not reachable via a bare-instance
    coordinator since it needs the real ``entity_platform`` context var.
    """
    pool = {
        "id": 1,
        "name": "tank",
        "guid": "guid1",
        "scan": {"function": "RESILVER", "state": "SCANNING", "percentage": 42.5},
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "TrueNAS",
            CONF_HOST: "truenas.local",
            CONF_API_KEY: "test-key",
            CONF_VERIFY_SSL: False,
        },
        options={CONF_MONITORED_GROUPS: []},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.truenas_ce.coordinator.TrueNASAPI",
        return_value=_fake_api(extra_responses={"pool.query": [pool]}),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    unique_id = format_unique_id(
        resolve_entry_identity(entry), "pool_resilver_progress", pool["guid"]
    )
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "42.5"


async def test_refresh_during_unload_leaves_no_stale_entities(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A refresh landing while the entry unloads must not re-add entities (#212).

    The platforms are reset first, then the push sources are stopped; a poll or
    push update arriving in between still reaches the coordinator listeners.
    Re-added entities would stay behind on the discarded platforms, bound to
    the old coordinator, and every later setup would log "does not generate
    unique IDs" until Home Assistant restarts.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "TrueNAS",
            CONF_HOST: "truenas.local",
            CONF_API_KEY: "test-key",
            CONF_VERIFY_SSL: False,
        },
        options={CONF_MONITORED_GROUPS: []},
    )
    entry.add_to_hass(hass)

    states_during_refresh: list[ConfigEntryState] = []

    def _refresh_during_unload() -> None:
        states_during_refresh.append(entry.state)
        discover_app_stats.reset_mock()
        old_coordinator.async_update_listeners()

    with (
        patch(
            "custom_components.truenas_ce.coordinator.TrueNASAPI",
            side_effect=lambda *args, **kwargs: _fake_api(),
        ),
        patch(
            "custom_components.truenas_ce.sensor._discover_app_stats",
            wraps=sensor_mod._discover_app_stats,
        ) as discover_app_stats,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        loaded_before = _loaded_entity_ids(hass)
        old_coordinator = entry.runtime_data
        old_coordinator.stop_app_stats = AsyncMock(side_effect=_refresh_during_unload)

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert states_during_refresh == [ConfigEntryState.UNLOAD_IN_PROGRESS]
    assert "does not generate unique IDs" not in caplog.text
    # Without the guard the colliding entities are ignored on the new platforms.
    assert _loaded_entity_ids(hass) == loaded_before
    # The app-stats sensors are discovered for the new coordinator only; a call
    # for the old one after reset_mock() means the refresh during the unload
    # reached the discovery.
    assert discover_app_stats.call_args_list
    assert all(
        call.args[1] is entry.runtime_data for call in discover_app_stats.call_args_list
    )


@pytest.mark.parametrize(
    ("next_setup_started", "cancelled"), [(False, False), (True, False), (False, True)]
)
async def test_batch_added_while_unload_begins_is_removed(
    hass: HomeAssistant, next_setup_started: bool, cancelled: bool
) -> None:
    """A batch whose add finishes after the unload began is removed again (#212).

    With ``next_setup_started`` the unload has already finished and the next
    setup stored a new coordinator, so the entry state alone looks live again.
    With ``cancelled`` the add is cancelled after attaching the batch.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "TrueNAS",
            CONF_HOST: "truenas.local",
            CONF_API_KEY: "test-key",
            CONF_VERIFY_SSL: False,
        },
        options={CONF_MONITORED_GROUPS: []},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.truenas_ce.coordinator.TrueNASAPI",
        return_value=_fake_api(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        platform = next(
            p
            for p in ep.async_get_platforms(hass, DOMAIN)
            if p.domain == "sensor" and p.entities
        )
        entity_id, entity = next(iter(platform.entities.items()))
        # Drop one entity so the next refresh re-creates it in a new batch.
        await entity.async_remove()
        original_add = platform.async_add_entities
        coordinator = entry.runtime_data
        added_ids: list[str] = []

        async def _add_then_begin_unload(*args: Any, **kwargs: Any) -> None:
            await original_add(*args, **kwargs)
            added_ids.extend(entity.entity_id for entity in args[0])
            if next_setup_started:
                entry.runtime_data = SimpleNamespace()
            else:
                entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
            if cancelled:
                raise asyncio.CancelledError

        try:
            with patch.object(
                platform, "async_add_entities", side_effect=_add_then_begin_unload
            ):
                coordinator.async_update_listeners()
                await hass.async_block_till_done()
        finally:
            entry.runtime_data = coordinator
            entry.mock_state(hass, ConfigEntryState.LOADED)

    # The entity was re-added in a batch of its own and then removed again.
    assert entity_id in added_ids
    assert entity_id not in platform.entities


@pytest.mark.parametrize(
    "phase", ["loaded", "unloading", "next_setup_started", "cancelled_while_unloading"]
)
async def test_app_stats_batch_added_while_unload_begins_is_removed(
    hass: HomeAssistant, phase: str
) -> None:
    """App-stats sensors whose add finishes after the unload began are removed (#212).

    They are added from a dispatcher callback rather than from
    ``entity.async_add_entities``, so they need the same cleanup after the add.
    In the ``loaded`` phase nothing happens during the add and they stay.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "TrueNAS",
            CONF_HOST: "truenas.local",
            CONF_API_KEY: "test-key",
            CONF_VERIFY_SSL: False,
        },
        options={CONF_MONITORED_GROUPS: []},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.truenas_ce.coordinator.TrueNASAPI",
        return_value=_fake_api(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = entry.runtime_data
        platform = next(
            p for p in ep.async_get_platforms(hass, DOMAIN) if p.domain == "sensor"
        )
        original_add = platform.async_add_entities
        added: list[tuple[str, str | None]] = []

        async def _add_then_change_phase(*args: Any, **kwargs: Any) -> None:
            await original_add(*args, **kwargs)
            # The add itself succeeded before the phase changes.
            assert all(entity.entity_id in platform.entities for entity in args[0])
            added.extend((entity.entity_id, entity.unique_id) for entity in args[0])
            if phase == "next_setup_started":
                entry.runtime_data = SimpleNamespace()
            elif phase != "loaded":
                entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
            if phase == "cancelled_while_unloading":
                raise asyncio.CancelledError

        try:
            with (
                # A newly known app makes the next refresh discover its sensors.
                patch.object(coordinator, "get_known_app_names", return_value={"plex"}),
                patch.object(
                    platform, "async_add_entities", side_effect=_add_then_change_phase
                ),
            ):
                coordinator.async_update_listeners()
                await hass.async_block_till_done()
        finally:
            entry.runtime_data = coordinator
            entry.mock_state(hass, ConfigEntryState.LOADED)

    assert added
    assert all(unique_id and "plex" in unique_id for _, unique_id in added)
    added_ids = {entity_id for entity_id, _ in added}
    expected = added_ids if phase == "loaded" else set()
    assert added_ids & set(platform.entities) == expected


def _loaded_entity_ids(hass: HomeAssistant) -> set[str]:
    """Return the entity_ids currently held by this integration's platforms."""
    return {
        entity_id
        for platform in ep.async_get_platforms(hass, DOMAIN)
        for entity_id in platform.entities
    }


async def test_async_setup_entry_creates_snapshottask_sensor_via_dispatcher(
    hass: HomeAssistant,
) -> None:
    """A description's ``func`` must have a matching dispatcher entry in its
    platform module -- a missing one raises ``KeyError`` and aborts that
    platform's entire setup (the ``TrueNASSnapshotTaskSensor`` regression).
    """
    snapshottask_row = {"id": 1, "dataset": "tank/data", "state": {"state": "PENDING"}}
    fake_api = _fake_api(
        extra_responses={"pool.snapshottask.query": [snapshottask_row]}
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "TrueNAS",
            CONF_HOST: "truenas.local",
            CONF_API_KEY: "test-key",
            CONF_VERIFY_SSL: False,
        },
        options={CONF_MONITORED_GROUPS: [MONITOR_GROUP_SNAPSHOTS]},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.truenas_ce.coordinator.TrueNASAPI",
        return_value=fake_api,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # Same group -> data_path mapping production code uses for orphan-cleanup
    # (GROUP_DATA_PATHS), so this targets "the snapshot task description" by
    # the same identity the rest of the codebase does -- not by which sensor
    # class currently implements it.
    (snapshottask_data_path,) = GROUP_DATA_PATHS[MONITOR_GROUP_SNAPSHOTS]
    snapshottask_description = next(
        d for d in SENSOR_TYPES if d.data_path == snapshottask_data_path
    )
    ent_reg = er.async_get(hass)
    identity = resolve_entry_identity(entry)
    unique_id = format_unique_id(identity, snapshottask_description.key, 1)
    entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id is not None
    assert hass.states.get(entity_id) is not None


# ---------------------------
#   Legacy ``truenas`` adoption end-to-end (#158 follow-up)
# ---------------------------
async def test_legacy_adoption_reclaims_entity_id_and_device_area(
    hass: HomeAssistant,
) -> None:
    """A legacy name-based, slugified entity must hand its id + area over.

    Regression: since #103/#107 the new entities carry an identity-based,
    unslugified unique_id, so the adoption looked them up under the legacy
    unique_id, found none, and every entity came back under a new entity_id
    (detached history) with its device lacking the old area.
    """
    legacy = MockConfigEntry(
        domain=LEGACY_DOMAIN, data={CONF_NAME: "TrueNAS", CONF_HOST: "nas.local"}
    )
    legacy.add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "TrueNAS",
            CONF_HOST: "nas.local",
            CONF_SYSTEM_ID: "system-guid",
        },
    )
    entry.add_to_hass(hass)

    area = ar.async_get(hass).async_create("Basement")
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    legacy_device = dev_reg.async_get_or_create(
        config_entry_id=legacy.entry_id,
        identifiers={(LEGACY_DOMAIN, "TrueNAS_Datasets")},
    )
    dev_reg.async_update_device(legacy_device.id, area_id=area.id)
    legacy_entity = ent_reg.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        "truenas-dataset_used-tank_a_b",  # legacy: name prefix + slugified ref
        config_entry=legacy,
        device_id=legacy_device.id,
        suggested_object_id="truenas_dataset_tank_a_b",
    )
    coordinator = SimpleNamespace(data={"dataset": {"tank/a-b": {"id": "tank/a-b"}}})

    renames = migrate_legacy_unique_ids(hass, entry, coordinator, [_DATASET_DESC])
    with patch.object(
        hass.config_entries, "async_set_disabled_by", AsyncMock(return_value=True)
    ):
        records = await async_adopt_legacy_entities(hass, entry, renames)
    assert ent_reg.async_get(legacy_entity.entity_id) is None

    # What the platform setup does: create the new entity + its fresh device.
    new_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "system-guid_Datasets")},
    )
    new_unique_id = format_unique_id("system-guid", "dataset_used", "tank/a-b")
    ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        new_unique_id,
        config_entry=entry,
        device_id=new_device.id,
        suggested_object_id="truenas_ce_dataset_tank_a_b",
    )

    finalize_legacy_adoption(hass, records)

    adopted = ent_reg.async_get(legacy_entity.entity_id)
    assert adopted is not None
    assert adopted.platform == DOMAIN
    assert adopted.unique_id == new_unique_id
    updated_device = dev_reg.async_get(new_device.id)
    assert updated_device is not None
    assert updated_device.area_id == area.id
