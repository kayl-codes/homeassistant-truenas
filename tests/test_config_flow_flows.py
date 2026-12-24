"""Full config-flow / options-flow coverage via a real HomeAssistant instance.

Unlike ``test_config_flow.py`` (which only exercises the pure/self-contained
helpers), this module drives ``TrueNASConfigFlow``/``TrueNASOptionsFlow``
through ``hass.config_entries.flow``/``hass.config_entries.options`` to cover
the user/migrate/reauth/reconfigure/options steps end to end. This requires
``pytest-homeassistant-custom-component`` for the ``hass``/
``enable_custom_integrations`` fixtures and ``MockConfigEntry``. That package
cannot be installed on this repo's Windows dev machine (its pytest11 plugin
unconditionally imports the POSIX-only ``fcntl`` module and would crash every
local pytest run), so it is only installed in CI (see
``.github/workflows/ci.yml``); ``conftest.py`` skips collecting this whole
module when the package is absent, e.g. on the local Windows dev machine.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.const import (
    CONF_API_KEY,
    CONF_HOST,
    CONF_NAME,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.truenas_ce import config_flow
from custom_components.truenas_ce.api import TrueNASAPI
from custom_components.truenas_ce.const import (
    CONF_BEHAVIORS,
    CONF_CRONJOB_SKIP_DISABLED,
    CONF_DATA_UNIT,
    CONF_DATASET_PASSPHRASES,
    CONF_MONITORED_GROUPS,
    CONF_POLL_INTERVAL,
    CONF_SNAPSHOT_RETENTION_DAYS,
    CONF_STATISTICS_CLEANUP_IGNORED,
    CONF_SYSTEM_ID,
    CONF_WATCHDOG_AUTO_START_APPS,
    CONF_WATCHDOG_NOTIFY,
    DEFAULT_CRONJOB_SKIP_DISABLED,
    DEFAULT_DATA_UNIT,
    DEFAULT_HOST,
    DEFAULT_SNAPSHOT_RETENTION_DAYS,
    DOMAIN,
    ERR_API_KEY_REQUIRED,
    ERR_INVALID_KEY,
    LEGACY_DOMAIN,
    MIGRATION_DONE,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

_API_PATH = "custom_components.truenas_ce.config_flow.TrueNASAPI"


def _user_input(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        CONF_NAME: "TrueNAS",
        CONF_HOST: "truenas.example.com",
        CONF_API_KEY: "test-key",
        CONF_VERIFY_SSL: False,
        CONF_CRONJOB_SKIP_DISABLED: DEFAULT_CRONJOB_SKIP_DISABLED,
        CONF_DATA_UNIT: DEFAULT_DATA_UNIT,
    } | overrides
    return data


@pytest.fixture(autouse=True)
def _mock_setup_entry() -> Iterator[AsyncMock]:
    """Prevent a real integration setup from running during flow tests."""
    with patch(
        "custom_components.truenas_ce.async_setup_entry", return_value=True
    ) as mock_setup:
        yield mock_setup


@pytest.fixture(autouse=True)
def _mock_guess_ip() -> Iterator[None]:
    """Avoid the DNS lookup pytest-homeassistant-custom-component forbids.

    ``async_step_user`` calls ``_async_guess_ip()`` (real
    ``socket.gethostbyname`` lookups) to prefill a default host; the test
    harness patches ``socket.gethostbyname`` to raise for any
    non-local/non-IP hostname.
    """
    with patch(
        "custom_components.truenas_ce.config_flow._async_guess_ip",
        AsyncMock(return_value=DEFAULT_HOST),
    ):
        yield


@pytest.fixture(autouse=True)
def _mock_resolve_host() -> Iterator[AsyncMock]:
    """Keep zeroconf's stored-hostname matching off the real DNS (#195)."""
    with patch(
        "custom_components.truenas_ce.config_flow._async_resolve_host",
        AsyncMock(return_value=set()),
    ) as mock_resolve:
        yield mock_resolve


@pytest.fixture
def _api_init_kwargs() -> Iterator[list[dict[str, object]]]:
    """Record the keyword arguments each TrueNASAPI is built with."""
    seen: list[dict[str, object]] = []
    real_init = TrueNASAPI.__init__

    def spy(self: TrueNASAPI, *args: object, **kwargs: object) -> None:
        seen.append(kwargs)
        real_init(self, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(TrueNASAPI, "__init__", spy):
        yield seen


def _suggested_username(result: dict[str, object]) -> object:
    """Return the value a form shows in its username field."""
    for key in result["data_schema"].schema:  # type: ignore[attr-defined]
        if key == CONF_USERNAME:
            return key.description["suggested_value"]
    raise AssertionError("the form has no username field")


@contextmanager
def _learned_username(name: str | None) -> Iterator[None]:
    """Make every TrueNASAPI report ``name`` as the owner its login learned."""
    with patch(f"{_API_PATH}.username", new_callable=PropertyMock, return_value=name):
        yield


@pytest.fixture
def _mock_connection_ok() -> Iterator[None]:
    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        yield


@contextmanager
def _mock_connection_failure(errorcode: str) -> Iterator[None]:
    """Patch connection_test to fail with errorcode; disconnect stays a no-op."""
    with (
        patch(
            f"{_API_PATH}.connection_test",
            AsyncMock(return_value=(False, errorcode)),
        ),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        yield


# ---------------------------
#   user step
# ---------------------------
@pytest.mark.usefixtures("_mock_connection_ok")
async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _user_input()
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "TrueNAS"
    assert result["data"][CONF_HOST] == "truenas.example.com"
    # The data-unit display preference isn't needed to connect, so it belongs
    # in options (mutable later via the options flow) rather than the
    # immutable connection data.
    assert CONF_DATA_UNIT not in result["data"]
    assert result["options"][CONF_DATA_UNIT] == DEFAULT_DATA_UNIT


async def test_user_flow_blank_api_key_on_fresh_setup_sets_field_error(
    hass: HomeAssistant,
) -> None:
    """A blank key with no prior legacy key to fall back on (#158's Optional
    field now lets this through the frontend) must not open a pointless
    connection with an empty credential -- and the resulting error belongs
    on the key field itself, not on host.
    """
    with patch(
        f"{_API_PATH}.connection_test",
        AsyncMock(side_effect=AssertionError("must not attempt to connect")),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input(**{CONF_API_KEY: ""})
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_API_KEY: ERR_API_KEY_REQUIRED}


async def test_user_flow_creates_entry_with_system_id_as_unique_id(
    hass: HomeAssistant,
) -> None:
    """Once the box's stable identity is known it becomes the entry's unique_id."""
    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.query", AsyncMock(return_value="box-guid-123")),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input()
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SYSTEM_ID] == "box-guid-123"
    entry = hass.config_entries.async_get_entry(result["result"].entry_id)
    assert entry is not None
    assert entry.unique_id == "box-guid-123"


async def test_user_flow_aborts_on_duplicate_system_id(hass: HomeAssistant) -> None:
    """A second entry for the same box (different host) must not be created.

    The user-flow host-uniqueness guard alone would miss this, since the new
    entry uses a different host; the system_id-based unique_id check must
    catch it instead. The existing entry's host is folded onto the new one
    (see ``test_zeroconf_flow_updates_matched_entry_host_after_user_authenticates``
    for the equivalent zeroconf-triggered case), since re-adding it here only
    succeeded because the user supplied a real, working API key for it.
    """
    existing = MockConfigEntry(
        domain=DOMAIN,
        data=_user_input(**{CONF_HOST: "old-host.example.com"}),
        unique_id="box-guid-123",
    )
    existing.add_to_hass(hass)

    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.query", AsyncMock(return_value="box-guid-123")),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            _user_input(**{CONF_HOST: "new-host.example.com", CONF_NAME: "New Name"}),
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert existing.data[CONF_HOST] == "new-host.example.com"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_user_flow_allows_duplicate_name_for_distinct_host(
    hass: HomeAssistant,
) -> None:
    """Two different devices sharing the same display name may both be added.

    Real duplicate-device protection is host/system_id based (see the
    duplicate-host and duplicate-system_id tests), so a name collision alone
    must not block setup -- the user may legitimately want two boxes named
    the same (e.g. "TrueNAS") as long as they live at different hosts.
    """
    existing = MockConfigEntry(
        domain=DOMAIN, data=_user_input(**{CONF_HOST: "other-host.example.com"})
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _user_input()
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "truenas.example.com"


async def test_user_flow_aborts_on_duplicate_host(hass: HomeAssistant) -> None:
    existing = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_NAME: "Other"}))
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _user_input(**{CONF_NAME: "New Name"})
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_user_flow_connection_error_maps_to_ha_error(hass: HomeAssistant) -> None:
    with _mock_connection_failure(ERR_INVALID_KEY):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input()
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_HOST: ERR_INVALID_KEY}


# ---------------------------
#   zeroconf step
# ---------------------------
def _zeroconf_discovery_info(
    host: str = "192.168.1.50", port: int = 80
) -> ZeroconfServiceInfo:
    return ZeroconfServiceInfo(
        ip_address=ipaddress.ip_address(host),
        ip_addresses=[ipaddress.ip_address(host)],
        port=port,
        hostname="truenas.local.",
        type="_http._tcp.local.",
        name="truenas._http._tcp.local.",
        properties={},
    )


async def test_zeroconf_flow_confirms_and_creates_entry(hass: HomeAssistant) -> None:
    with patch.object(
        config_flow.TrueNASConfigFlow,
        "_probe_is_truenas",
        AsyncMock(return_value="192.168.1.50"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info(),
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zeroconf_confirm"
    assert result["description_placeholders"] == {CONF_HOST: "192.168.1.50"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.query", AsyncMock(return_value=None)),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input(**{CONF_HOST: "192.168.1.50"})
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "192.168.1.50"


async def test_zeroconf_flow_brackets_ipv6_host(hass: HomeAssistant) -> None:
    """A bare IPv6 discovery address is bracketed before being probed.

    Regression test: ``ZeroconfServiceInfo.host`` is the raw, unbracketed
    IPv6 literal; passing it straight through would build a malformed
    WebSocket URL (see ``helper.sanitize_host``).
    """
    with patch.object(
        config_flow.TrueNASConfigFlow,
        "_probe_is_truenas",
        AsyncMock(return_value="[2001:db8::1]"),
    ) as mock_probe:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info("2001:db8::1"),
        )
    assert mock_probe.call_args.args[0] == "[2001:db8::1]"
    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"] == {CONF_HOST: "[2001:db8::1]"}


async def test_zeroconf_flow_keeps_advertised_port(hass: HomeAssistant) -> None:
    """A box found only on its advertised port is configured with that port."""
    with patch.object(
        config_flow.TrueNASConfigFlow,
        "_probe_is_truenas",
        AsyncMock(return_value="192.168.1.50:8443"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info(),
        )
    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"] == {CONF_HOST: "192.168.1.50:8443"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.query", AsyncMock(return_value=None)),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input(**{CONF_HOST: "192.168.1.50:8443"})
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "192.168.1.50:8443"


async def test_zeroconf_flow_aborts_when_not_truenas(hass: HomeAssistant) -> None:
    with patch.object(
        config_flow.TrueNASConfigFlow,
        "_probe_is_truenas",
        AsyncMock(return_value=None),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info(),
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_truenas"


async def test_zeroconf_flow_aborts_on_already_configured_host(
    hass: HomeAssistant,
) -> None:
    existing = MockConfigEntry(
        domain=DOMAIN, data=_user_input(**{CONF_HOST: "192.168.1.50"})
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=_zeroconf_discovery_info(),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("state", "probed_host", "reloaded"),
    [
        (config_entries.ConfigEntryState.SETUP_RETRY, "192.168.1.50", True),
        # mDNS often comes up before the API: no retry until the probe answers.
        (config_entries.ConfigEntryState.SETUP_RETRY, None, False),
        (config_entries.ConfigEntryState.LOADED, "192.168.1.50", False),
        (config_entries.ConfigEntryState.NOT_LOADED, "192.168.1.50", False),
    ],
)
async def test_zeroconf_flow_reloads_entry_waiting_for_setup_retry(
    hass: HomeAssistant,
    state: config_entries.ConfigEntryState,
    probed_host: str | None,
    reloaded: bool,
) -> None:
    """An on-demand NAS announcing itself skips the setup-retry backoff (#196)."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        state=state,
        data=_user_input(**{CONF_HOST: "192.168.1.50"}),
    )
    existing.add_to_hass(hass)
    # Another box, also waiting to retry, must not be touched.
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="other-id",
        state=config_entries.ConfigEntryState.SETUP_RETRY,
        data=_user_input(**{CONF_HOST: "192.168.1.60"}),
    ).add_to_hass(hass)

    with (
        patch.object(
            config_flow.TrueNASConfigFlow,
            "_probe_is_truenas",
            AsyncMock(return_value=probed_host),
        ) as mock_probe,
        patch.object(hass.config_entries, "async_schedule_reload") as mock_reload,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            # The probe must hit the stored host the setup will use, not the
            # advertised port.
            data=_zeroconf_discovery_info(port=8443),
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    if reloaded:
        mock_reload.assert_called_once_with(existing.entry_id)
    else:
        mock_reload.assert_not_called()
    # The probe is only spent when a matching entry is actually retrying.
    if state is config_entries.ConfigEntryState.SETUP_RETRY:
        mock_probe.assert_awaited_once_with("192.168.1.50")
    else:
        mock_probe.assert_not_awaited()


async def test_zeroconf_flow_reloads_retrying_entry_once_per_cooldown(
    hass: HomeAssistant,
) -> None:
    """A burst of announcements from a booting NAS retries its setup once."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        state=config_entries.ConfigEntryState.SETUP_RETRY,
        data=_user_input(**{CONF_HOST: "192.168.1.50"}),
    )
    existing.add_to_hass(hass)

    with (
        patch.object(
            config_flow.TrueNASConfigFlow,
            "_probe_is_truenas",
            AsyncMock(return_value="192.168.1.50"),
        ) as mock_probe,
        patch.object(hass.config_entries, "async_schedule_reload") as mock_reload,
        # A frozen clock keeps a stalled test run from outlasting the cooldown.
        patch.object(config_flow.time, "monotonic", return_value=1000.0),
    ):
        for _ in range(3):
            await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": config_entries.SOURCE_ZEROCONF},
                data=_zeroconf_discovery_info(),
            )
    mock_reload.assert_called_once_with(existing.entry_id)
    # Announcements inside the cooldown open no further probe connection.
    mock_probe.assert_awaited_once_with("192.168.1.50")


async def _init_zeroconf_flow(
    hass: HomeAssistant, discovery_info: ZeroconfServiceInfo
) -> tuple[config_entries.ConfigFlowResult, AsyncMock]:
    """Start a zeroconf flow, returning its result and the probe mock."""
    with patch.object(
        config_flow.TrueNASConfigFlow,
        "_probe_is_truenas",
        AsyncMock(return_value=discovery_info.host),
    ) as mock_probe:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=discovery_info,
        )
    return result, mock_probe


def _runtime_data(query: AsyncMock) -> SimpleNamespace:
    """Stand-in for a loaded entry's coordinator with a connected API."""
    return SimpleNamespace(api=SimpleNamespace(query=query, connected=lambda: True))


async def test_zeroconf_flow_aborts_when_stored_ip_is_another_discovered_ip(
    hass: HomeAssistant, _mock_resolve_host: AsyncMock
) -> None:
    """A dual-stack announcement matches an entry set up by its IPv4 (#195)."""
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        data=_user_input(**{CONF_HOST: "192.168.1.50:443"}),
    ).add_to_hass(hass)
    discovery_info = ZeroconfServiceInfo(
        ip_address=ipaddress.ip_address("fe80::1"),
        ip_addresses=[
            ipaddress.ip_address("fe80::1"),
            ipaddress.ip_address("192.168.1.50"),
        ],
        port=80,
        hostname="nas.local.",
        type="_http._tcp.local.",
        name="nas._http._tcp.local.",
        properties={},
    )

    result, _ = await _init_zeroconf_flow(hass, discovery_info)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # A stored IP literal never needs a DNS lookup.
    _mock_resolve_host.assert_not_awaited()


async def test_zeroconf_flow_aborts_when_stored_hostname_resolves_to_ip(
    hass: HomeAssistant, _mock_resolve_host: AsyncMock
) -> None:
    """An entry set up by hostname is recognised by the discovered IP (#195)."""
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        data=_user_input(**{CONF_HOST: "nas.home.lan:8443"}),
    ).add_to_hass(hass)
    _mock_resolve_host.return_value = {"192.168.1.50"}

    result, mock_probe = await _init_zeroconf_flow(hass, _zeroconf_discovery_info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    _mock_resolve_host.assert_awaited_once_with(hass, "nas.home.lan")
    # Identity matching only runs once the probe confirmed a TrueNAS host.
    mock_probe.assert_awaited_once()


async def test_zeroconf_flow_reloads_retrying_entry_matched_by_hostname(
    hass: HomeAssistant, _mock_resolve_host: AsyncMock
) -> None:
    """An entry set up by hostname also skips the setup-retry backoff (#196)."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        state=config_entries.ConfigEntryState.SETUP_RETRY,
        data=_user_input(**{CONF_HOST: "nas.home.lan"}),
    )
    existing.add_to_hass(hass)
    _mock_resolve_host.return_value = {"192.168.1.50"}

    with patch.object(hass.config_entries, "async_schedule_reload") as mock_reload:
        result, _ = await _init_zeroconf_flow(hass, _zeroconf_discovery_info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    mock_reload.assert_called_once_with(existing.entry_id)


async def test_zeroconf_flow_skips_retry_of_hostname_match_until_api_answers(
    hass: HomeAssistant, _mock_resolve_host: AsyncMock
) -> None:
    """No early retry while only mDNS is up and the API does not answer yet."""
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        state=config_entries.ConfigEntryState.SETUP_RETRY,
        data=_user_input(**{CONF_HOST: "nas.home.lan"}),
    ).add_to_hass(hass)
    _mock_resolve_host.return_value = {"192.168.1.50"}

    with (
        patch.object(
            config_flow.TrueNASConfigFlow,
            "_probe_is_truenas",
            AsyncMock(return_value=None),
        ) as mock_probe,
        patch.object(hass.config_entries, "async_schedule_reload") as mock_reload,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info(),
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_truenas"
    # The abort comes from the API probe of the discovered host.
    mock_probe.assert_awaited_once_with("192.168.1.50", 80)
    mock_reload.assert_not_called()
    # Identity matching never even ran for a host that is not answering yet.
    _mock_resolve_host.assert_not_awaited()


async def test_zeroconf_flow_aborts_when_stored_host_is_mdns_hostname(
    hass: HomeAssistant,
) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        data=_user_input(**{CONF_HOST: "TrueNAS.local"}),
    ).add_to_hass(hass)

    result, _ = await _init_zeroconf_flow(hass, _zeroconf_discovery_info())
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_zeroconf_flow_aborts_when_box_reports_discovered_ipv6(
    hass: HomeAssistant,
) -> None:
    """The loaded entry's own box reports the discovered link-local IP (#195)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        state=config_entries.ConfigEntryState.LOADED,
        data=_user_input(**{CONF_HOST: "192.168.1.50"}),
    )
    entry.add_to_hass(hass)
    query = AsyncMock(
        return_value=[
            {"type": "INET", "address": "192.168.1.50", "netmask": 24},
            {"type": "INET6", "address": "fe80::d250:99ff:fefb:368d", "netmask": 64},
        ]
    )
    entry.runtime_data = _runtime_data(query)

    result, _ = await _init_zeroconf_flow(
        hass, _zeroconf_discovery_info("fe80::d250:99ff:fefb:368d")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    query.assert_awaited_once_with("interface.ip_in_use", config_flow._IP_IN_USE_PARAMS)


async def test_zeroconf_flow_offers_box_no_entry_matches(
    hass: HomeAssistant,
) -> None:
    """A different box (other IPs, other hostname) is still offered."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="system-id",
        state=config_entries.ConfigEntryState.LOADED,
        data=_user_input(**{CONF_HOST: "nas.home.lan"}),
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _runtime_data(
        AsyncMock(return_value=[{"type": "INET", "address": "10.0.0.2"}])
    )

    result, mock_probe = await _init_zeroconf_flow(hass, _zeroconf_discovery_info())
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zeroconf_confirm"
    mock_probe.assert_awaited_once()


async def test_zeroconf_flow_never_probes_stored_credentials(
    hass: HomeAssistant,
) -> None:
    """Discovery must never replay an existing entry's stored API key.

    Regression test for a credential-leak: the flow used to try every
    configured entry's real API key against a host that only had to mimic a
    tiny probe handshake to be treated as "confirmed TrueNAS" -- a spoofed
    LAN device could harvest every stored key that way. Now a probed host
    always falls through to the user-facing confirm step instead, so the
    entry's real (unrelated) key must never even be constructed against the
    newly discovered host.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="shared-id",
        data=_user_input(
            **{
                CONF_HOST: "old-host.example.com",
                CONF_API_KEY: "existing-real-key",
                CONF_SYSTEM_ID: "shared-id",
            }
        ),
    )
    entry.add_to_hass(hass)

    with (
        patch.object(
            config_flow.TrueNASConfigFlow,
            "_probe_is_truenas",
            AsyncMock(return_value="192.168.1.50"),
        ),
        patch(f"{_API_PATH}.__init__", return_value=None) as mock_init,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info(),
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zeroconf_confirm"
    mock_init.assert_not_called()
    assert entry.data[CONF_HOST] == "old-host.example.com"


async def test_zeroconf_flow_updates_matched_entry_host_after_user_authenticates(
    hass: HomeAssistant,
) -> None:
    """A rediscovered box's host is folded into its matching entry.

    But only once *this* flow has itself authenticated the box and confirmed
    its real system_id, not by trusting the discovery broadcast or replaying
    a stored credential (see
    ``test_zeroconf_flow_never_probes_stored_credentials``).
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="shared-id",
        data=_user_input(
            **{CONF_HOST: "old-host.example.com", CONF_SYSTEM_ID: "shared-id"}
        ),
    )
    entry.add_to_hass(hass)

    _query_responses = {
        "system.global.id": "shared-id",
        "system.info": {"hostname": "renamed-box"},
    }

    async def _query(method: str, *args: object, **kwargs: object) -> object:
        return _query_responses.get(method)

    with patch.object(
        config_flow.TrueNASConfigFlow,
        "_probe_is_truenas",
        AsyncMock(return_value="192.168.1.50"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info(),
        )
    assert result["step_id"] == "zeroconf_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "user"

    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.query", AsyncMock(side_effect=_query)),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            _user_input(
                **{
                    CONF_HOST: "192.168.1.50",
                    CONF_API_KEY: "freshly-typed-key",
                    CONF_NAME: "New Name",
                }
            ),
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.168.1.50"
    assert entry.unique_id == "shared-id"


async def test_zeroconf_flow_creates_new_entry_when_system_id_does_not_match(
    hass: HomeAssistant,
) -> None:
    """A rediscovered host with a different real system_id gets its own entry.

    Guards against merging into the wrong entry: an unrelated existing entry
    must be left untouched when the newly (user-authenticated) confirmed box
    turns out to be a different physical device.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="old-id",
        data=_user_input(
            **{
                CONF_HOST: "old-host.example.com",
                CONF_SYSTEM_ID: "old-id",
                CONF_NAME: "existing-box",
            }
        ),
    )
    entry.add_to_hass(hass)

    _query_responses = {
        "system.global.id": "different-id",
        "system.info": {"hostname": "new-box"},
    }

    async def _query(method: str, *args: object, **kwargs: object) -> object:
        return _query_responses.get(method)

    with patch.object(
        config_flow.TrueNASConfigFlow,
        "_probe_is_truenas",
        AsyncMock(return_value="192.168.1.50"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info(),
        )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.query", AsyncMock(side_effect=_query)),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            _user_input(
                **{CONF_HOST: "192.168.1.50", CONF_API_KEY: "freshly-typed-key"}
            ),
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "192.168.1.50"
    assert entry.data[CONF_HOST] == "old-host.example.com"
    assert entry.unique_id == "old-id"
    assert entry.data[CONF_SYSTEM_ID] == "old-id"
    new_entry = hass.config_entries.async_get_entry(result["result"].entry_id)
    assert new_entry is not None
    assert new_entry.unique_id == "different-id"
    assert new_entry.unique_id != entry.unique_id


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_zeroconf_flow_matches_correct_legacy_entry_among_multiple(
    hass: HomeAssistant,
) -> None:
    """With several legacy entries, the discovered host picks the matching one.

    Regression test: the takeover used to always offer the first legacy
    entry regardless of host, which would have offered the wrong box's
    entities here.
    """
    MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data=_legacy_entry().data | {CONF_HOST: "192.168.1.50"},
    ).add_to_hass(hass)
    MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data=_legacy_entry().data | {CONF_HOST: "192.168.1.51"},
    ).add_to_hass(hass)

    with patch.object(
        config_flow.TrueNASConfigFlow,
        "_probe_is_truenas",
        AsyncMock(return_value="192.168.1.51"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=_zeroconf_discovery_info(host="192.168.1.51"),
        )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "migrate"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "migrate_import"}
    )
    defaults = result["data_schema"]({})
    assert defaults[CONF_HOST] == "192.168.1.51"


# ---------------------------
#   migrate step
# ---------------------------
def _legacy_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data={
            CONF_NAME: "TrueNAS",
            CONF_HOST: "legacy.example.com",
            CONF_API_KEY: "old-key",
            CONF_VERIFY_SSL: True,
            CONF_CRONJOB_SKIP_DISABLED: False,
            CONF_DATA_UNIT: "GB",
        },
        options={CONF_POLL_INTERVAL: "30"},
    )


async def test_user_flow_offers_migration_when_legacy_exists(
    hass: HomeAssistant,
) -> None:
    _legacy_entry().add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "migrate"
    assert result["menu_options"] == ["migrate_import", "migrate_manual"]


async def test_user_flow_skips_migration_when_legacy_ambiguous(
    hass: HomeAssistant,
) -> None:
    """With no host known yet and more than one legacy entry, none is offered.

    Picking one of several unrelated legacy boxes to take over would be a
    guess; the user can still migrate manually from the "start fresh" branch.
    """
    _legacy_entry().add_to_hass(hass)
    MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data=_legacy_entry().data | {CONF_HOST: "other-legacy.example.com"},
    ).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_migrate_import_prefills_and_creates_entry(hass: HomeAssistant) -> None:
    _legacy_entry().add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "migrate_import"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    # Non-secret fields are prefilled; the API key is deliberately left blank
    # (never pre-filled into the form -- see _base_schema) even though the
    # legacy entry's key is known internally.
    defaults = result["data_schema"]({})
    assert defaults[CONF_HOST] == "legacy.example.com"
    assert defaults[CONF_API_KEY] == ""

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "TrueNAS",
            CONF_HOST: "legacy.example.com",
            CONF_API_KEY: "old-key",
            CONF_VERIFY_SSL: True,
            CONF_CRONJOB_SKIP_DISABLED: False,
            CONF_DATA_UNIT: "GB",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "legacy.example.com"
    # The legacy entry never had CONF_DATA_UNIT in its own options, so the
    # value just submitted through the migration form is carried over there.
    assert CONF_DATA_UNIT not in result["data"]
    assert result["options"] == {CONF_POLL_INTERVAL: "30", CONF_DATA_UNIT: "GB"}


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_migrate_import_defaults_data_unit_from_legacy_options(
    hass: HomeAssistant,
) -> None:
    """The migration form's data-unit default reflects a value already
    customized via the legacy entry's own options flow, not the (possibly
    stale) value in its connection data -- and an explicit choice made
    during migration always wins over whatever the legacy entry had stored.
    """
    MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data=_legacy_entry().data,  # CONF_DATA_UNIT: "GB" here
        options={CONF_POLL_INTERVAL: "30", CONF_DATA_UNIT: "GiB"},
    ).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "migrate_import"}
    )
    defaults = result["data_schema"]({})
    assert defaults[CONF_DATA_UNIT] == "GiB"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "TrueNAS",
            CONF_HOST: "legacy.example.com",
            CONF_API_KEY: "old-key",
            CONF_VERIFY_SSL: True,
            CONF_CRONJOB_SKIP_DISABLED: False,
            CONF_DATA_UNIT: "GB",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_DATA_UNIT] == "GB"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_migrate_import_blank_api_key_keeps_legacy_key(
    hass: HomeAssistant,
) -> None:
    """Resubmitting the (blank) API key field keeps the taken-over legacy key."""
    _legacy_entry().add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "migrate_import"}
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "TrueNAS",
            CONF_HOST: "legacy.example.com",
            CONF_API_KEY: "",
            CONF_VERIFY_SSL: True,
            CONF_CRONJOB_SKIP_DISABLED: False,
            CONF_DATA_UNIT: "GB",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_API_KEY] == "old-key"


async def test_migrate_manual_skips_takeover(hass: HomeAssistant) -> None:
    _legacy_entry().add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "migrate_manual"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_migrate_manual_marks_migration_done(hass: HomeAssistant) -> None:
    """Migrate-manual's entry must never be auto-adopted by the legacy entry later.

    Regression test: entering the *same* host the legacy entry uses (the
    normal case, since it's the same physical box) used to let
    ``async_adopt_legacy_entities`` silently override the user's explicit
    "from scratch" choice on the first coordinator setup, because nothing
    recorded that this entry had already gone through the migration decision.
    """
    _legacy_entry().add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "migrate_manual"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: "legacy.example.com",
            CONF_API_KEY: "new-key",
            CONF_VERIFY_SSL: True,
            CONF_CRONJOB_SKIP_DISABLED: False,
            CONF_DATA_UNIT: "GB",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][MIGRATION_DONE] is True


# ---------------------------
#   reauth step
# ---------------------------
@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reauth_flow_updates_api_key(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input())
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
        },
        data=entry.data,
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "new-key"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == "new-key"


async def test_reauth_flow_stores_system_id_on_success(hass: HomeAssistant) -> None:
    """A successful reauth also picks up system.global.id, if resolvable."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input())
    entry.add_to_hass(hass)

    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.query", AsyncMock(return_value="box-guid-123")),
        patch(f"{_API_PATH}.disconnect", AsyncMock(return_value=None)),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_REAUTH,
                "entry_id": entry.entry_id,
            },
            data=entry.data,
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "new-key"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == "new-key"
    assert entry.data[CONF_SYSTEM_ID] == "box-guid-123"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reauth_flow_succeeds_without_system_id_when_lookup_fails(
    hass: HomeAssistant,
) -> None:
    """A failed system.global.id lookup must not block reauthentication."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input())
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
        },
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "new-key"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == "new-key"
    assert CONF_SYSTEM_ID not in entry.data


async def test_reauth_flow_shows_error_on_failed_connection(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input())
    entry.add_to_hass(hass)

    with _mock_connection_failure(ERR_INVALID_KEY):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_REAUTH,
                "entry_id": entry.entry_id,
            },
            data=entry.data,
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "bad-key"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_HOST: ERR_INVALID_KEY}


# ---------------------------
#   username (auth.login_ex, issue #242)
# ---------------------------
@pytest.mark.usefixtures("_mock_connection_ok")
async def test_user_flow_stores_the_username_the_login_learned(
    hass: HomeAssistant,
) -> None:
    """A blank username is looked up from the key and stored in the entry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with _learned_username("Claude"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input(**{CONF_USERNAME: ""})
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_USERNAME] == "Claude"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_user_flow_passes_a_typed_username_to_the_api(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _user_input(**{CONF_USERNAME: "  admin  "})
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_USERNAME] == "admin"
    assert _api_init_kwargs[-1]["username"] == "admin"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_user_flow_without_any_username_stores_none(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    """Nothing typed and nothing learned: no empty name is saved."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _user_input(**{CONF_USERNAME: ""})
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_USERNAME not in result["data"]
    assert _api_init_kwargs[-1]["username"] is None


async def test_user_flow_forgets_a_wrong_username_once_cleared(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    """After a failed login with a typed name, clearing it falls back to learning."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with _mock_connection_failure(ERR_INVALID_KEY):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input(**{CONF_USERNAME: "wrong"})
        )
    assert result["type"] is FlowResultType.FORM
    assert _suggested_username(result) == "wrong"

    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.disconnect", AsyncMock()),
        _learned_username("Claude"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input(**{CONF_USERNAME: ""})
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_USERNAME] == "Claude"
    assert _api_init_kwargs[-1]["username"] is None


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reauth_flow_relearns_the_username_when_cleared(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    """A new key owned by someone else: clear the old name and let it be learned."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "old"}))
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    with _learned_username("Claude"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "new-key", CONF_USERNAME: ""}
        )
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_USERNAME] == "Claude"
    assert _api_init_kwargs[-1]["username"] is None


# The frontend may leave a cleared optional field out of the submitted data
# instead of sending "". A schema ``default`` would then silently refill the
# old name, so the three tests below omit the key altogether.
@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reauth_flow_forgets_the_username_when_the_field_is_omitted(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "old"}))
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "new-key"}
    )
    assert result["reason"] == "reauth_successful"
    assert _api_init_kwargs[-1]["username"] is None
    assert CONF_USERNAME not in entry.data


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reconfigure_flow_forgets_the_username_when_the_field_is_omitted(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "stale"}))
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: entry.data[CONF_HOST]}
    )
    assert result["reason"] == "reconfigure_successful"
    assert _api_init_kwargs[-1]["username"] is None
    assert CONF_USERNAME not in entry.data


async def test_user_flow_forgets_a_wrong_username_when_the_field_is_omitted(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with _mock_connection_failure(ERR_INVALID_KEY):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input(**{CONF_USERNAME: "wrong"})
        )
    assert result["type"] is FlowResultType.FORM
    # The failed attempt really carried the name the retry has to forget.
    assert _api_init_kwargs[-1]["username"] == "wrong"

    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))),
        patch(f"{_API_PATH}.disconnect", AsyncMock()),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _user_input()
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _api_init_kwargs[-1]["username"] is None
    assert CONF_USERNAME not in result["data"]


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reauth_flow_drops_the_username_when_nothing_is_learned(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "old"}))
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "new-key", CONF_USERNAME: ""}
    )
    assert result["reason"] == "reauth_successful"
    assert CONF_USERNAME not in entry.data
    assert entry.data[CONF_API_KEY] == "new-key"


async def test_reauth_flow_keeps_the_entry_when_the_login_fails(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "old"}))
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    with _mock_connection_failure(ERR_INVALID_KEY):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "bad-key", CONF_USERNAME: "typo"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_HOST: ERR_INVALID_KEY}
    assert _suggested_username(result) == "typo"
    assert entry.data[CONF_API_KEY] == "test-key"
    assert entry.data[CONF_USERNAME] == "old"


async def test_reauth_flow_keeps_data_saved_during_the_connection_test(
    hass: HomeAssistant,
) -> None:
    """Reauth must not write back the entry data it read before the test."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input())
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )

    async def save_meanwhile() -> tuple[bool, None]:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "saved_meanwhile": "yes"}
        )
        return True, None

    with (
        patch(f"{_API_PATH}.connection_test", AsyncMock(side_effect=save_meanwhile)),
        patch(f"{_API_PATH}.disconnect", AsyncMock()),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "new-key"}
        )
    assert result["reason"] == "reauth_successful"
    assert entry.data["saved_meanwhile"] == "yes"
    assert entry.data[CONF_API_KEY] == "new-key"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_forms_show_the_stored_username(hass: HomeAssistant) -> None:
    """The reconfigure form suggests the stored name; a new setup shows none."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert _suggested_username(result) == ""

    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "admin"}))
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert _suggested_username(result) == "admin"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reauth_flow_prefills_and_updates_the_username(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    """Reauth shows the stored name and saves the one the user corrects it to."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "old"}))
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert _suggested_username(result) == "old"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "new-key", CONF_USERNAME: "new"}
    )
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_USERNAME] == "new"
    assert _api_init_kwargs[-1]["username"] == "new"


@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reauth_flow_stores_the_username_the_login_learned(
    hass: HomeAssistant,
) -> None:
    """An entry without a username gets the one the new key's login reports."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input())
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    with _learned_username("Claude"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "new-key", CONF_USERNAME: ""}
        )
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_USERNAME] == "Claude"


# ---------------------------
#   reconfigure step
# ---------------------------
@pytest.mark.usefixtures("_mock_connection_ok")
async def test_reconfigure_flow_updates_host(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input())
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "new-host.example.com", CONF_VERIFY_SSL: False},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "new-host.example.com"


@pytest.mark.parametrize(
    ("learned", "expected"),
    [
        pytest.param("Claude", "Claude", id="relearned"),
        pytest.param(None, None, id="dropped when nothing is learned"),
    ],
)
async def test_reconfigure_flow_clears_the_username_when_blank(
    hass: HomeAssistant,
    _api_init_kwargs: list[dict[str, object]],
    learned: str | None,
    expected: str | None,
) -> None:
    """A cleared field forgets the stored name and has the login learn it again."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "stale"}))
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    with (
        patch(
            f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))
        ) as test_connection,
        patch(f"{_API_PATH}.disconnect", AsyncMock()),
        _learned_username(learned),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: entry.data[CONF_HOST], CONF_USERNAME: ""},
        )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data.get(CONF_USERNAME) == expected
    # The stale name must not reach the login, or nothing would be looked up.
    assert _api_init_kwargs[-1]["username"] is None
    test_connection.assert_awaited_once()


async def test_reconfigure_flow_checks_the_connection_for_a_new_username(
    hass: HomeAssistant, _api_init_kwargs: list[dict[str, object]]
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "admin"}))
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    with (
        patch(
            f"{_API_PATH}.connection_test", AsyncMock(return_value=(True, None))
        ) as test_connection,
        patch(f"{_API_PATH}.disconnect", AsyncMock()),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: entry.data[CONF_HOST], CONF_USERNAME: "other"},
        )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_USERNAME] == "other"
    assert _api_init_kwargs[-1]["username"] == "other"
    test_connection.assert_awaited_once()


async def test_reconfigure_flow_keeps_the_entry_when_a_new_username_fails(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(**{CONF_USERNAME: "admin"}))
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    with _mock_connection_failure(ERR_INVALID_KEY):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: entry.data[CONF_HOST], CONF_USERNAME: "wrong"},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_HOST: ERR_INVALID_KEY}
    assert entry.data[CONF_USERNAME] == "admin"


async def test_reconfigure_flow_rejects_unknown_dataset_passphrase(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input())
    entry.runtime_data = SimpleNamespace(ds={"dataset": {"1": {"name": "tank/data"}}})
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: entry.data[CONF_HOST],
            CONF_VERIFY_SSL: entry.data[CONF_VERIFY_SSL],
            CONF_DATASET_PASSPHRASES: "tank/unknown#secret",
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_DATASET_PASSPHRASES: "unknown_dataset"}
    assert result["description_placeholders"] == {"datasets": "tank/unknown"}


# ---------------------------
#   options flow
# ---------------------------
async def test_options_flow_updates_entry(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(), options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    new_options = {
        CONF_POLL_INTERVAL: "30",
        CONF_DATA_UNIT: "GB",
        CONF_BEHAVIORS: [],
        CONF_MONITORED_GROUPS: [],
        CONF_SNAPSHOT_RETENTION_DAYS: 14,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], new_options
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # The watchdog lists are empty by default and are saved with the rest.
    assert result["data"] == {
        **new_options,
        CONF_WATCHDOG_AUTO_START_APPS: [],
        CONF_WATCHDOG_NOTIFY: [],
    }


async def test_options_flow_stores_snapshot_retention_as_int(
    hass: HomeAssistant,
) -> None:
    """The NumberSelector submits a float; the stored option must be an int."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(), options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_POLL_INTERVAL: "30",
            CONF_DATA_UNIT: "GB",
            CONF_BEHAVIORS: [],
            CONF_MONITORED_GROUPS: [],
            CONF_SNAPSHOT_RETENTION_DAYS: 14.0,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    stored = result["data"][CONF_SNAPSHOT_RETENTION_DAYS]
    assert stored == 14
    assert isinstance(stored, int)


@pytest.mark.parametrize("fraction", [1.5, 0.5, 13.999])
async def test_options_flow_rejects_fractional_snapshot_retention(
    hass: HomeAssistant, fraction: float
) -> None:
    """A fractional number of days is refused, not truncated to fewer days.

    The NumberSelector does not enforce its step on the server, so an API
    client can submit 1.5; int() would store 1 and delete earlier than asked.
    """
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(), options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_POLL_INTERVAL: "30",
            CONF_DATA_UNIT: "GB",
            CONF_BEHAVIORS: [],
            CONF_MONITORED_GROUPS: [],
            CONF_SNAPSHOT_RETENTION_DAYS: fraction,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_SNAPSHOT_RETENTION_DAYS: "invalid_retention_days"}
    assert CONF_SNAPSHOT_RETENTION_DAYS not in entry.options
    # The form is shown again with what was submitted, not with the old values.
    shown = result["data_schema"]({})
    assert shown[CONF_SNAPSHOT_RETENTION_DAYS] == fraction
    assert shown[CONF_POLL_INTERVAL] == "30"


@pytest.mark.parametrize("ignored", [True, False])
async def test_options_flow_keeps_the_statistics_cleanup_ignore_flag(
    hass: HomeAssistant, ignored: bool
) -> None:
    """The form omits the repair-only ignore flag; saving must not drop it.

    Dropping it would bring the dismissed "orphaned statistics" repair back.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=_user_input(),
        options={CONF_STATISTICS_CLEANUP_IGNORED: ignored},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_POLL_INTERVAL: "30",
            CONF_DATA_UNIT: "GB",
            CONF_BEHAVIORS: [],
            CONF_MONITORED_GROUPS: [],
            CONF_SNAPSHOT_RETENTION_DAYS: 14,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_STATISTICS_CLEANUP_IGNORED] is ignored


async def test_options_flow_snapshot_retention_defaults_to_off(
    hass: HomeAssistant,
) -> None:
    """Deleting snapshots is opt-in: a fresh form must default to 0 (keep)."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(), options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    defaults = result["data_schema"]({})
    assert (
        defaults[CONF_SNAPSHOT_RETENTION_DAYS] == DEFAULT_SNAPSHOT_RETENTION_DAYS == 0
    )


@pytest.mark.parametrize("edge", [0, 365])
async def test_options_flow_accepts_snapshot_retention_bounds(
    hass: HomeAssistant, edge: int
) -> None:
    """The documented bounds (0 = off, 365 days) themselves are valid."""
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(), options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_POLL_INTERVAL: "30",
            CONF_DATA_UNIT: "GB",
            CONF_BEHAVIORS: [],
            CONF_MONITORED_GROUPS: [],
            CONF_SNAPSHOT_RETENTION_DAYS: edge,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SNAPSHOT_RETENTION_DAYS] == edge


@pytest.mark.parametrize("bad", [-1, 366])
async def test_options_flow_rejects_out_of_range_snapshot_retention(
    hass: HomeAssistant, bad: int
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_user_input(), options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_POLL_INTERVAL: "30",
                CONF_DATA_UNIT: "GB",
                CONF_BEHAVIORS: [],
                CONF_MONITORED_GROUPS: [],
                CONF_SNAPSHOT_RETENTION_DAYS: bad,
            },
        )


async def test_options_flow_snapshot_retention_shows_stored_value(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=_user_input(),
        options={CONF_SNAPSHOT_RETENTION_DAYS: 30},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["data_schema"]({})[CONF_SNAPSHOT_RETENTION_DAYS] == 30


async def test_options_flow_defaults_data_unit_from_legacy_data(
    hass: HomeAssistant,
) -> None:
    """A pre-existing entry with CONF_DATA_UNIT only in .data (from before it
    moved to .options) still shows its actual current preference in the
    options form, instead of silently reverting to DEFAULT_DATA_UNIT the
    moment the user saves any other, unrelated option.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, data=_user_input(**{CONF_DATA_UNIT: "GB"}), options={}
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    defaults = result["data_schema"]({})
    assert defaults[CONF_DATA_UNIT] == "GB"
