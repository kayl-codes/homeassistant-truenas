"""Unit tests for custom_components/truenas_ce/api.py.

Unlike config_flow.py/coordinator.py, TrueNASAPI has no Home Assistant
dependency at all -- it only wraps ``aiotruenas.TrueNASClient`` -- so it can
be imported and instantiated directly as a real package module. The
underlying ``aiotruenas`` client is replaced with a Mock/AsyncMock so no
network I/O happens.
"""

from __future__ import annotations

import asyncio
import gc
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiotruenas.exceptions import (
    TrueNASAuthenticationError,
    TrueNASCallError,
    TrueNASCallTimeoutError,
    TrueNASCertificateVerificationError,
    TrueNASConnectionClosedError,
    TrueNASConnectionRefusedError,
    TrueNASError,
    TrueNASHostUnknownError,
    TrueNASMalformedResponseError,
)

from custom_components.truenas_ce import api as api_module
from custom_components.truenas_ce.api import (
    TrueNASAPI,
    _classify_exception,
    _redact,
    _summarize_payload,
)
from custom_components.truenas_ce.const import (
    ERR_CERT_VERIFY_FAILED,
    ERR_CONNECTION_REFUSED,
    ERR_INVALID_KEY,
    ERR_LOST_LOGIN,
    ERR_LOST_QUERY,
    ERR_MALFORMED_RESULT,
    ERR_PERMISSION_DENIED,
    ERR_TIMEOUT,
    ERR_UNKNOWN,
    ERR_UNKNOWN_HOSTNAME,
    ERROR_API_FORMAT,
)


@pytest.fixture
def api() -> TrueNASAPI:
    """Build a TrueNASAPI whose underlying aiotruenas client is a mock.

    The mock starts disconnected, matching the falsy state a fresh,
    never-logged-in aiotruenas client would report. Its async methods are
    AsyncMocks so tests only attach return values/side effects as needed.
    """
    mock_client = MagicMock()
    mock_client.connected = False
    mock_client.connect = AsyncMock()
    mock_client.call = AsyncMock()
    mock_client.close = AsyncMock()
    with patch.object(api_module, "TrueNASClient", return_value=mock_client):
        return TrueNASAPI("truenas.local", "api-key")


@pytest.fixture
def connected_api(api: TrueNASAPI) -> TrueNASAPI:
    """The mocked TrueNASAPI in an already-connected state."""
    api._client.connected = True
    return api


@pytest.fixture
async def closed_api(api: TrueNASAPI) -> TrueNASAPI:
    """The mocked TrueNASAPI after close() -- permanently closed."""
    await api.close()
    return api


# ---------------------------
#   _summarize_payload
# ---------------------------
def test_summarize_payload_lists_shape() -> None:
    assert _summarize_payload([1, 2, 3]).startswith("list[3]")


def test_summarize_payload_empty_list_shape() -> None:
    assert _summarize_payload([]).startswith("list[0]")


def test_summarize_payload_dict_shape() -> None:
    assert _summarize_payload({"a": 1, "b": 2}).startswith("dict[2 keys]")


def test_summarize_payload_empty_dict_shape() -> None:
    assert _summarize_payload({}).startswith("dict[0 keys]")


def test_summarize_payload_other_type_shape() -> None:
    assert _summarize_payload("hello").startswith("str ")


def test_summarize_payload_none_shape() -> None:
    assert _summarize_payload(None) == "NoneType None"


# ---------------------------
#   _redact
# ---------------------------
def test_redact_masks_nested_sensitive_keys() -> None:
    data = [
        {
            "name": "cert",
            "privatekey": "-----BEGIN PRIVATE KEY-----",
            "nested": {"api_key": "secret", "keep": 1},
            "items": [{"password": "pw"}],
        }
    ]
    assert _redact(data) == [
        {
            "name": "cert",
            "privatekey": api_module._REDACTED,
            "nested": {"api_key": api_module._REDACTED, "keep": 1},
            "items": [{"password": api_module._REDACTED}],
        }
    ]


def test_redact_masks_cloud_and_ssh_credentials() -> None:
    """Credential fields from the TrueNAS 25.10 schema are masked in raw payloads.

    Shapes follow ``cloudsync.query`` (``credentials/provider``) and
    ``replication.query`` (``ssh_credentials/attributes``).
    """
    cloudsync = {
        "id": 1,
        "description": "offsite",
        "credentials": {
            "id": 3,
            "name": "s3",
            "provider": {
                "type": "S3",
                "access_key_id": "AKID-SAMPLE",
                "secret_access_key": "SAK-SAMPLE",
                "endpoint": "",
            },
        },
    }
    oauth = {
        "type": "DROPBOX",
        "client_secret": "CS-SAMPLE",
        "token": "TOK-SAMPLE",
        "access_token": "ACC-SAMPLE",
        "refresh_token": "REF-SAMPLE",
    }
    replication = {
        "id": 2,
        "encryption_key": "EK-SAMPLE",
        "ssh_credentials": {
            "id": 4,
            "type": "SSH_KEY_PAIR",
            "attributes": {"private_key": "PK-SAMPLE", "public_key": "ssh-ed25519"},
        },
    }
    swift = {
        "type": "OPENSTACK_SWIFT",
        "auth_token": "AT-SAMPLE",
        "application_credential_secret": "ACS-SAMPLE",
    }
    misc = [
        {"type": "WEBDAV", "pass": "PW-SAMPLE"},
        {"type": "GOOGLE_CLOUD_STORAGE", "service_account_credentials": "SA-SAMPLE"},
    ]

    text = repr(_redact([cloudsync, oauth, replication, swift, misc]))

    assert "SAMPLE" not in text
    # Non-secret fields stay readable for debugging.
    assert "offsite" in text
    assert "ssh-ed25519" in text
    assert "DROPBOX" in text


def test_redact_keeps_empty_values_and_scalars() -> None:
    assert _redact({"password": "", "passphrase": None}) == {
        "password": "",
        "passphrase": None,
    }
    assert _redact("privatekey") == "privatekey"


def test_redact_walks_tuples() -> None:
    assert _redact(({"password": "pw"}, "plain")) == (
        {"password": api_module._REDACTED},
        "plain",
    )


def test_redact_masks_script_and_command_fields_whole() -> None:
    """Free-text shell code (cloudsync pre/post script, cronjob command)."""
    data = {
        "pre_script": "rclone sync --s3-secret-access-key X a b",
        "post_script": "curl https://u:p@hook.local",
        "command": "/root/backup.sh nightly",
        "description": "nightly",
    }
    assert _redact(data) == {
        "pre_script": api_module._REDACTED,
        "post_script": api_module._REDACTED,
        "command": api_module._REDACTED,
        "description": "nightly",
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "AWS_SECRET_ACCESS_KEY=abc123 rclone",
            "AWS_SECRET_ACCESS_KEY=**REDACTED** rclone",
        ),
        ("password: hunter2", "password: **REDACTED**"),
        ('{"api_key": "k-123", "id": 1}', '{"api_key": "**REDACTED**", "id": 1}'),
        (
            "restic --password-file /x --token abc",
            "restic --password-file **REDACTED** --token **REDACTED**",
        ),
        ("Authorization: Bearer eyJabc.def", "Authorization: **REDACTED**"),
        (
            "connect to https://admin:pw@nas.local/api failed",
            "connect to https://**REDACTED**@nas.local/api failed",
        ),
        ("MYSQL_PASSWORD='p w' run", "MYSQL_PASSWORD='**REDACTED**' run"),
        ("restic --password 'my pass' x", "restic --password '**REDACTED**' x"),
        ('tool --token "a b" -v', 'tool --token "**REDACTED**" -v'),
        ("X-API-Key: k-123 sent", "X-API-Key: **REDACTED** sent"),
        ("--private-key abc", "--private-key **REDACTED**"),
    ],
)
def test_scrub_text_masks_secrets_in_free_text(text: str, expected: str) -> None:
    assert api_module.scrub_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Task failed: token expired",
        "[EINVAL] cloud_sync.query: Invalid filter",
        "https://nas.local/api/current",
        "pool tank is ONLINE",
        "--verbose --dry-run",
        "[EINVAL] cloudsync_create.credentials: Field required",
        "ssh://nas.local:22/ user@host",
    ],
)
def test_scrub_text_keeps_plain_text(text: str) -> None:
    assert api_module.scrub_text(text) == text


@pytest.mark.parametrize("chunk", ["a-", "a", "a:", "a.", "-password"])
def test_scrub_text_stays_linear_on_long_input(chunk: str) -> None:
    """Long blobs (base64, paths) must not stall the event loop."""
    text = chunk * 50_000
    start = time.perf_counter()
    api_module.scrub_text(text)
    assert time.perf_counter() - start < 1.0


def test_redact_scrubs_free_text_string_values() -> None:
    data = {"job": {"error": "rclone: secret_access_key=SAK-SAMPLE denied"}}
    assert _redact(data) == {
        "job": {"error": "rclone: secret_access_key=**REDACTED** denied"}
    }


def test_scrub_strings_walks_values_and_keeps_keys() -> None:
    data = {"password=x": ["token=T-SAMPLE", ("api_key=K-SAMPLE", 3)], "n": None}
    assert api_module.scrub_strings(data) == {
        "password=x": ["token=**REDACTED**", ("api_key=**REDACTED**", 3)],
        "n": None,
    }


def test_redact_does_not_mutate_input() -> None:
    data = {"password": "pw"}
    _redact(data)
    assert data == {"password": "pw"}


def test_summarize_payload_redacts_sensitive_values() -> None:
    result = _summarize_payload([{"privatekey": "KEY-MATERIAL"}])
    assert "KEY-MATERIAL" not in result
    assert api_module._REDACTED in result


def test_summarize_payload_truncates_long_text() -> None:
    result = _summarize_payload(list(range(1000)), limit=20)
    assert "truncated" in result
    assert result.index("truncated") < len(result)


def test_summarize_payload_does_not_truncate_short_text() -> None:
    result = _summarize_payload([1, 2], limit=500)
    assert "truncated" not in result


# ---------------------------
#   _classify_exception
# ---------------------------
def test_classify_exception_connection_closed_during_call() -> None:
    exc = TrueNASConnectionClosedError("closed", phase="call")
    assert _classify_exception(exc, during_call=True) == ERR_LOST_QUERY


def test_classify_exception_connection_closed_not_during_call() -> None:
    exc = TrueNASConnectionClosedError("closed", phase="login")
    assert _classify_exception(exc, during_call=False) == ERR_LOST_LOGIN


def test_classify_exception_maps_known_types() -> None:
    assert (
        _classify_exception(TrueNASCertificateVerificationError(), during_call=False)
        == ERR_CERT_VERIFY_FAILED
    )
    assert (
        _classify_exception(TrueNASHostUnknownError("bad host"), during_call=False)
        == ERR_UNKNOWN_HOSTNAME
    )
    assert (
        _classify_exception(TrueNASConnectionRefusedError("refused"), during_call=False)
        == ERR_CONNECTION_REFUSED
    )
    assert (
        _classify_exception(TrueNASCallTimeoutError("timeout"), during_call=True)
        == ERR_TIMEOUT
    )
    assert (
        _classify_exception(TrueNASAuthenticationError(), during_call=False)
        == ERR_INVALID_KEY
    )
    assert (
        _classify_exception(TrueNASMalformedResponseError("bad"), during_call=True)
        == ERR_MALFORMED_RESULT
    )


def test_classify_exception_falls_back_to_unknown() -> None:
    exc = TrueNASCallError("boom")
    assert _classify_exception(exc, during_call=True) == ERR_UNKNOWN


# ---------------------------
#   TrueNASAPI.__init__
# ---------------------------
def test_init_defaults_to_wss(api: TrueNASAPI) -> None:
    assert api.scheme == "wss"


def test_init_accepts_ws_scheme() -> None:
    with patch.object(api_module, "TrueNASClient", return_value=MagicMock()):
        api = TrueNASAPI("truenas.local", "key", scheme="WS")
    assert api.scheme == "ws"


def test_init_rejects_invalid_scheme() -> None:
    with pytest.raises(ValueError, match="Invalid WebSocket scheme"):
        TrueNASAPI("truenas.local", "key", scheme="http")


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("[::1]:8443", ("[::1]", 8443)),
        ("[fe80::1%eth0]:8443", ("[fe80::1%eth0]", 8443)),
        ("[::1]", ("[::1]", None)),
        ("::1", ("::1", None)),
        ("nas.local:8443", ("nas.local:8443", None)),
        ("192.168.1.10:8443", ("192.168.1.10:8443", None)),
        ("[::1]:", ("[::1]:", None)),
        # The range of the port and the shape of the address are the client's
        # concern (it raises or fails to connect); the split only separates.
        ("[::1]:0", ("[::1]", 0)),
        ("[::1]:99999", ("[::1]", 99999)),
        ("[]:8443", ("[]:8443", None)),
        ("user@[::1]:8443", ("user@[::1]:8443", None)),
    ],
)
def test_split_ipv6_port(host: str, expected: tuple[str, int | None]) -> None:
    """Only ``[ipv6]:port`` is split; every other host string passes verbatim."""
    assert api_module._split_ipv6_port(host) == expected


def test_init_passes_bracketed_ipv6_port_to_client_separately() -> None:
    """aiotruenas 1.10.0 refuses "[::1]:8443" as a host and wants ``port=``."""
    with patch.object(api_module, "TrueNASClient") as client_cls:
        TrueNASAPI("[::1]:8443", "key")
    client_cls.assert_called_once_with(
        "[::1]", "key", verify_ssl=True, use_tls=True, port=8443, username=None
    )


def test_init_keeps_hostname_port_in_host_for_client() -> None:
    with patch.object(api_module, "TrueNASClient") as client_cls:
        TrueNASAPI("nas.local:8443", "key")
    client_cls.assert_called_once_with(
        "nas.local:8443", "key", verify_ssl=True, use_tls=True, port=None, username=None
    )


def test_init_passes_username_to_client() -> None:
    """The key owner reaches aiotruenas, which then logs in via auth.login_ex."""
    with patch.object(api_module, "TrueNASClient") as client_cls:
        TrueNASAPI("nas.local", "key", username="admin")
    assert client_cls.call_args.kwargs["username"] == "admin"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [("", None), ("   ", None), (" admin ", "admin")],
)
def test_init_strips_the_username(stored: str, expected: str | None) -> None:
    """A blank stored name must not turn into a login with an empty username."""
    with patch.object(api_module, "TrueNASClient") as client_cls:
        TrueNASAPI("nas.local", "key", username=stored)
    assert client_cls.call_args.kwargs["username"] == expected


def test_username_property_returns_the_clients_username() -> None:
    """The name learned by the client's login is what the entry stores."""
    with patch.object(api_module, "TrueNASClient") as client_cls:
        client_cls.return_value.username = "learned"
        api = TrueNASAPI("nas.local", "key")
    assert api.username == "learned"


def test_init_real_client_accepts_bracketed_ipv6_with_port() -> None:
    """The real aiotruenas client takes the split form (no ValueError)."""
    TrueNASAPI("[::1]:8443", "key")


# ---------------------------
#   connect
# ---------------------------
async def test_connect_fails_when_permanently_closed(closed_api: TrueNASAPI) -> None:
    assert await closed_api.connect() is False
    assert closed_api.error == ERR_UNKNOWN
    closed_api._client.connect.assert_not_awaited()


async def test_connect_returns_true_when_already_connected(
    connected_api: TrueNASAPI,
) -> None:
    assert await connected_api.connect() is True
    connected_api._client.connect.assert_not_awaited()


async def test_connect_when_already_connected_clears_error(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._error = "stale error"
    assert await connected_api.connect() is True
    assert connected_api.error == ""


async def test_connect_success_clears_error(api: TrueNASAPI) -> None:
    api._error = "stale error"
    assert await api.connect() is True
    assert api.error == ""


async def test_connect_maps_exception_and_returns_false(api: TrueNASAPI) -> None:
    api._client.connect.side_effect = TrueNASHostUnknownError("nope")
    assert await api.connect() is False
    assert api.error == ERR_UNKNOWN_HOSTNAME


async def test_connect_failure_logs_error_by_default(
    api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    api._client.connect.side_effect = TrueNASConnectionRefusedError("refused")
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        assert await api.connect() is False
    error_records = [record for record in caplog.records if record.levelname == "ERROR"]
    assert error_records
    assert all(record.exc_info is not None for record in error_records)


async def test_connect_quiet_logs_debug_not_error(
    api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Zeroconf discovery probes many non-TrueNAS devices (issue #46 follow-

    up): a failed probe connection must stay quiet -- DEBUG, no traceback --
    instead of flooding the log with an ERROR per candidate.
    """
    api._client.connect.side_effect = TrueNASConnectionRefusedError("refused")
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        assert await api.connect(quiet=True) is False
    assert api.error == ERR_CONNECTION_REFUSED
    assert not any(record.levelname == "ERROR" for record in caplog.records)
    connect_debug_records = [
        record
        for record in caplog.records
        if record.levelname == "DEBUG"
        and "Error while communicating with host" in record.getMessage()
    ]
    assert len(connect_debug_records) == 1
    assert connect_debug_records[0].exc_info is None


async def test_connect_forwards_quiet_to_client(api: TrueNASAPI) -> None:
    """``quiet`` is forwarded to aiotruenas's own ``connect()``.

    aiotruenas >=1.2.0 owns TLS-warning suppression itself (downgrading its
    "verify_ssl=False" warning to DEBUG when ``quiet=True``, see its own
    ``test_client.py``); this integration only needs to pass the flag
    through.
    """
    assert await api.connect(quiet=True) is True
    api._client.connect.assert_awaited_once_with(quiet=True)


async def test_connect_defaults_to_non_quiet_client_connect(api: TrueNASAPI) -> None:
    assert await api.connect() is True
    api._client.connect.assert_awaited_once_with(quiet=False)


# ---------------------------
#   disconnect / close
# ---------------------------
async def test_disconnect_closes_client_but_stays_reconnectable(
    api: TrueNASAPI,
) -> None:
    await api.disconnect()
    api._client.close.assert_awaited_once()
    assert await api.connect() is True


async def test_close_prevents_reconnecting(api: TrueNASAPI) -> None:
    await api.close()
    api._client.close.assert_awaited_once()
    assert await api.connect() is False
    assert api.error == ERR_UNKNOWN


# ---------------------------
#   connected
# ---------------------------
def test_connected_reflects_client_state(api: TrueNASAPI) -> None:
    api._client.connected = True
    assert api.connected() is True
    api._client.connected = False
    assert api.connected() is False


# ---------------------------
#   connection_test
# ---------------------------
async def test_connection_test_fails_when_permanently_closed(
    closed_api: TrueNASAPI,
) -> None:
    ok, error = await closed_api.connection_test()
    assert ok is False
    assert error == ERR_UNKNOWN


async def test_connection_test_fails_when_connect_raises(api: TrueNASAPI) -> None:
    api._client.connect.side_effect = TrueNASConnectionRefusedError("refused")
    ok, error = await api.connection_test()
    assert ok is False
    assert error == ERR_CONNECTION_REFUSED


async def test_connection_test_fails_when_query_returns_none(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.call.return_value = None
    ok, error = await connected_api.connection_test()
    assert ok is False
    assert error == ERR_MALFORMED_RESULT


async def test_connection_test_connects_before_querying(api: TrueNASAPI) -> None:
    """From a disconnected state, connection_test connects, then queries."""

    def _mark_connected(*, quiet: bool = False) -> None:
        api._client.connected = True

    api._client.connect.side_effect = _mark_connected
    api._client.call.return_value = {"version": "25.04", "hostname": "truenas.local"}
    ok, error = await api.connection_test()
    assert ok is True
    assert error == ""
    api._client.connect.assert_awaited_once()
    api._client.call.assert_awaited_once_with("system.info", None)


async def test_connection_test_succeeds(connected_api: TrueNASAPI) -> None:
    connected_api._client.call.return_value = {
        "version": "25.04",
        "hostname": "truenas.local",
    }
    ok, error = await connected_api.connection_test()
    assert ok is True
    assert error == ""


async def test_connection_test_fails_when_hostname_missing(
    connected_api: TrueNASAPI,
) -> None:
    """A truthy-but-malformed payload (e.g. ``{}``) must not pass as success."""
    connected_api._client.call.return_value = {"version": "25.04"}
    ok, error = await connected_api.connection_test()
    assert ok is False
    assert error == ERR_MALFORMED_RESULT


async def test_connection_test_eacces_maps_to_permission_denied(
    connected_api: TrueNASAPI,
) -> None:
    """A key whose user lacks a role for system.info gets a specific error,

    not the raw TrueNAS reason that the config flow can only show as
    "unknown".
    """
    connected_api._client.call.side_effect = TrueNASCallError(
        "Not authorized", code=13, errname="EACCES", reason="[EACCES] Not authorized"
    )
    ok, error = await connected_api.connection_test()
    assert ok is False
    assert error == ERR_PERMISSION_DENIED
    assert connected_api.error == ERR_PERMISSION_DENIED


async def test_connection_test_other_call_error_keeps_reason(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.call.side_effect = TrueNASCallError(
        "boom", code=22, errname="EINVAL", reason="bad params"
    )
    ok, error = await connected_api.connection_test()
    assert ok is False
    assert error == "bad params"


async def test_connection_test_ignores_stale_eacces_from_earlier_query(
    connected_api: TrueNASAPI,
) -> None:
    """An EACCES from an earlier query must not leak into a later test result."""
    connected_api._client.call.side_effect = TrueNASCallError(
        "Not authorized", code=13, errname="EACCES", reason="[EACCES] Not authorized"
    )
    assert await connected_api.query("smb.status") is None

    connected_api._client.call.side_effect = None
    connected_api._client.call.return_value = {"version": "25.04"}
    ok, error = await connected_api.connection_test()
    assert ok is False
    assert error == ERR_MALFORMED_RESULT


async def test_private_query_returns_errname_per_call(
    connected_api: TrueNASAPI,
) -> None:
    """Each _query call reports only its own errname."""
    connected_api._client.call.side_effect = TrueNASCallError(
        "Not authorized", code=13, errname="EACCES", reason="[EACCES] Not authorized"
    )
    assert await connected_api._query("smb.status") == (
        None,
        "[EACCES] Not authorized",
        "EACCES",
    )

    connected_api._client.connected = False
    connected_api._client.connect.side_effect = TrueNASConnectionRefusedError("down")
    assert await connected_api._query("system.info") == (
        None,
        ERR_CONNECTION_REFUSED,
        "",
    )
    assert connected_api.error == ERR_CONNECTION_REFUSED


async def test_private_query_success_returns_empty_errname(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.call.return_value = {"ok": True}
    assert await connected_api._query("system.info") == ({"ok": True}, "", "")


async def test_private_query_non_call_error_returns_empty_errname(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.call.side_effect = TrueNASCallTimeoutError("slow")
    assert await connected_api._query("system.info") == (None, ERR_TIMEOUT, "")
    assert connected_api.error == ERR_TIMEOUT


async def test_private_query_call_error_without_errname_returns_empty_string(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.call.side_effect = TrueNASCallError("boom", reason="x")
    assert await connected_api._query("system.info") == (None, "x", "")


async def test_connection_test_not_fooled_by_concurrent_eacces(
    connected_api: TrueNASAPI,
) -> None:
    """An EACCES of a query overlapping system.info must not be reported as
    the connection test's permission error when system.info fails otherwise.
    """
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_call(service: str, *args: Any, **kwargs: Any) -> Any:
        if service == "system.info":
            started.set()
            await release.wait()
            raise TrueNASCallTimeoutError("slow")
        raise TrueNASCallError(
            "Not authorized",
            code=13,
            errname="EACCES",
            reason="[EACCES] Not authorized",
        )

    connected_api._client.call.side_effect = fake_call
    test_task = asyncio.create_task(connected_api.connection_test())
    await started.wait()
    assert await connected_api.query("smb.status") is None
    release.set()
    assert await test_task == (False, ERR_TIMEOUT)
    # error is per task: this task's own last call was the failed smb.status.
    assert connected_api.error == "[EACCES] Not authorized"


async def test_connection_test_not_fooled_by_concurrent_call_error(
    connected_api: TrueNASAPI,
) -> None:
    """A call error of a query overlapping system.info must not replace the
    connection test's own malformed-result error.
    """
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_call(service: str, *args: Any, **kwargs: Any) -> Any:
        if service == "system.info":
            started.set()
            await release.wait()
            return {"version": "25.04"}
        raise TrueNASCallError("boom", reason="unrelated failure")

    connected_api._client.call.side_effect = fake_call
    test_task = asyncio.create_task(connected_api.connection_test())
    await started.wait()
    assert await connected_api.query("smb.status") is None
    release.set()
    assert await test_task == (False, ERR_MALFORMED_RESULT)
    # error is per task: this task's own last call was the failed smb.status.
    assert connected_api.error == "unrelated failure"


async def test_error_not_overwritten_by_concurrent_task(
    connected_api: TrueNASAPI,
) -> None:
    """A query failing in another task must not leak into this task's error.

    Entity actions read ``api.error`` right after awaiting ``query()``; a poll
    job failing meanwhile on the shared instance must not turn a successful
    action into a reported failure (or the other way round).
    """
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_call(service: str, *args: Any, **kwargs: Any) -> Any:
        if service == "vm.start":
            started.set()
            await release.wait()
            return None
        raise TrueNASCallError("boom", reason="poll failure")

    connected_api._client.call.side_effect = fake_call

    async def action() -> str:
        await connected_api.query("vm.start", [1])
        return connected_api.error

    action_task = asyncio.create_task(action())
    await started.wait()

    async def poll() -> str:
        await connected_api.query("pool.query")
        return connected_api.error

    assert await asyncio.create_task(poll()) == "poll failure"
    release.set()
    assert await action_task == ""


async def test_own_failure_survives_concurrent_success(
    connected_api: TrueNASAPI,
) -> None:
    """A concurrent successful query must not clear this task's failure."""
    failed = asyncio.Event()
    release = asyncio.Event()

    async def fake_call(service: str, *args: Any, **kwargs: Any) -> Any:
        if service == "vm.start":
            raise TrueNASCallError("boom", reason="action failure")
        return []

    connected_api._client.call.side_effect = fake_call

    async def action() -> str:
        await connected_api.query("vm.start", [1])
        # Read the error only after the concurrent success below has run, so a
        # shared error would have been cleared by then.
        failed.set()
        await release.wait()
        return connected_api.error

    action_task = asyncio.create_task(action())
    await failed.wait()
    assert await connected_api.query("pool.query") == []
    assert connected_api.error == ""
    release.set()
    assert await action_task == "action failure"


async def test_success_clears_previous_error_in_same_task(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.call.side_effect = TrueNASCallError("boom", reason="nope")
    await connected_api.query("smb.status")
    assert connected_api.error == "nope"
    connected_api._client.call.side_effect = None
    connected_api._client.call.return_value = {"ok": True}
    await connected_api.query("smb.status")
    assert connected_api.error == ""


async def test_child_task_error_invisible_to_parent(
    connected_api: TrueNASAPI,
) -> None:
    """A child task's error must not leak back into a non-empty parent error."""
    connected_api._client.call.side_effect = TrueNASCallError("boom", reason="parent")
    await connected_api.query("smb.status")

    async def child() -> str:
        connected_api._client.call.side_effect = TrueNASCallError(
            "boom", reason="child"
        )
        await connected_api.query("pool.query")
        return connected_api.error

    assert await asyncio.create_task(child()) == "child"
    assert connected_api.error == "parent"


async def test_error_is_kept_per_instance(connected_api: TrueNASAPI) -> None:
    """Two API instances (two config entries) never share their error."""
    other = TrueNASAPI("other.local", "key")
    assert other.error == ""
    connected_api._client.call.side_effect = TrueNASCallError("boom", reason="nope")
    await connected_api.query("smb.status")
    other._error = "other failure"
    assert connected_api.error == "nope"
    assert other.error == "other failure"


async def test_error_mapping_drops_discarded_and_cleared_instances(
    connected_api: TrueNASAPI,
) -> None:
    """A long-lived task using many short-lived instances must not keep them."""
    other = TrueNASAPI("other.local", "key")
    other._error = "other failure"
    probes = [TrueNASAPI(f"short{index}.local", "key") for index in range(5)]
    for probe in probes:
        probe._error = "probe failure"
    refs = [probe._error_key for probe in probes]
    assert len(api_module._CALL_ERRORS.get()) == 6
    del probe, probes
    gc.collect()
    assert all(ref() is None for ref in refs)

    connected_api._client.call.side_effect = TrueNASCallError("boom", reason="nope")
    await connected_api.query("smb.status")
    assert dict(api_module._CALL_ERRORS.get()) == {
        other._error_key: "other failure",
        connected_api._error_key: "nope",
    }

    connected_api._client.call.side_effect = None
    connected_api._client.call.return_value = {"ok": True}
    await connected_api.query("smb.status")
    assert dict(api_module._CALL_ERRORS.get()) == {other._error_key: "other failure"}
    assert connected_api.error == ""
    assert other.error == "other failure"


async def test_unchanged_error_write_still_drops_discarded_instances(
    connected_api: TrueNASAPI,
) -> None:
    """Rewriting the current value must not skip dropping discarded instances."""
    probe = TrueNASAPI("short.local", "key")
    probe._error = "probe failure"
    ref = probe._error_key
    del probe
    gc.collect()
    assert ref() is None
    assert connected_api.error == ""

    connected_api._client.call.return_value = {"ok": True}
    await connected_api.query("smb.status")
    assert dict(api_module._CALL_ERRORS.get()) == {}
    assert connected_api.error == ""


# ---------------------------
#   query
# ---------------------------
async def test_query_returns_none_when_connect_fails(closed_api: TrueNASAPI) -> None:
    assert await closed_api.query("system.info") is None


async def test_query_returns_data_on_success(connected_api: TrueNASAPI) -> None:
    connected_api._client.call.return_value = {"ok": True}
    assert await connected_api.query("system.info") == {"ok": True}
    connected_api._client.call.assert_awaited_once_with("system.info", None)


async def test_query_job_waits_for_job_result(connected_api: TrueNASAPI) -> None:
    connected_api._client.call.return_value = {"state": "SUCCESS"}
    assert await connected_api.query("container.stop", [1], job=True) == {
        "state": "SUCCESS"
    }
    connected_api._client.call.assert_awaited_once_with("container.stop", [1], job=True)


async def test_query_call_error_uses_reason(connected_api: TrueNASAPI) -> None:
    connected_api._client.call.side_effect = TrueNASCallError(
        "boom", reason="invalid params"
    )
    assert await connected_api.query("system.info") is None
    assert connected_api.error == "invalid params"


async def test_query_call_error_scrubs_secrets_from_error_and_log(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Secrets echoed in an RPC error reason reach neither ``error`` nor the log.

    The ERROR record carries a traceback, which re-renders ``str(exc)``; it
    must be clean too.
    """
    connected_api._client.call.side_effect = TrueNASCallError(
        "password=PW-SAMPLE rejected", reason="[EINVAL] password=PW-SAMPLE rejected"
    )
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        assert await connected_api.query("system.info") is None
    assert connected_api.error == "[EINVAL] password=**REDACTED** rejected"
    assert any(record.exc_info for record in caplog.records)
    assert "PW-SAMPLE" not in caplog.text


async def test_connect_failure_scrubs_secrets_in_exception_chain(
    api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    error = TrueNASConnectionRefusedError("refused by wss://u:PW-SAMPLE@nas")
    error.__cause__ = ConnectionRefusedError(
        111, "refused by http://user:PW-SAMPLE@proxy:3128"
    )
    api._client.connect.side_effect = error
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        assert await api.connect() is False
    assert "PW-SAMPLE" not in caplog.text
    assert "wss://**REDACTED**@nas" in caplog.text


async def test_query_other_error_warning_is_scrubbed(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    connected_api._client.call.side_effect = TrueNASCallTimeoutError(
        "timeout calling with token=T-SAMPLE"
    )
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        assert await connected_api.query("system.info") is None
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]
    assert len(warnings) == 1
    assert "token=**REDACTED**" in warnings[0]
    assert "T-SAMPLE" not in caplog.text


async def test_query_call_error_falls_back_to_str_then_unknown(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.call.side_effect = TrueNASCallError("boom")
    assert await connected_api.query("system.info") is None
    assert connected_api.error == "boom"


async def test_query_other_truenas_error_classifies_during_call(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.call.side_effect = TrueNASCallTimeoutError("timeout")
    assert await connected_api.query("system.info") is None
    assert connected_api.error == ERR_TIMEOUT


async def test_query_propagates_non_truenas_exceptions(
    connected_api: TrueNASAPI,
) -> None:
    """Non-TrueNASError exceptions are deliberately not swallowed by query().

    The aiotruenas client only raises TrueNASError subclasses; anything else
    indicates a bug and must surface to the caller (the coordinator wraps
    each poll job defensively), so query() lets it propagate instead of
    mapping it to an ERR_* code.
    """
    connected_api._client.call.side_effect = RuntimeError("unexpected bug")
    with pytest.raises(RuntimeError, match="unexpected bug"):
        await connected_api.query("system.info")


async def test_query_logs_summarized_payload_when_debug_enabled(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    connected_api._client.call.return_value = {"ok": True}
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        assert await connected_api.query("system.info") == {"ok": True}
    assert "dict[1 keys]" in caplog.text


async def test_query_debug_logs_redact_params_and_response(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Debug logs must not leak secrets from query params or responses."""
    connected_api._client.call.return_value = [{"privatekey": "PRIVATE-KEY-DATA"}]
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        await connected_api.query(
            "pool.dataset.unlock", ["tank", {"passphrase": "PASS-DATA"}]
        )
    assert "PRIVATE-KEY-DATA" not in caplog.text
    assert "PASS-DATA" not in caplog.text
    assert api_module._REDACTED in caplog.text


async def test_query_permission_denied_logs_debug_not_error(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A read-only API key's EACCES on an admin-only method (issue #46) must

    stay quiet: DEBUG, no traceback -- not an ERROR flooding the log every
    poll cycle.
    """
    connected_api._client.call.side_effect = TrueNASCallError(
        "Not authorized", code=13, errname="EACCES", reason="[EACCES] Not authorized"
    )
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        assert await connected_api.query("smb.status") is None
    assert connected_api.error == "[EACCES] Not authorized"
    assert not any(record.levelname == "ERROR" for record in caplog.records)
    debug_records = [record for record in caplog.records if record.levelname == "DEBUG"]
    assert any("API error" in record.getMessage() for record in debug_records)
    assert all(record.exc_info is None for record in debug_records)


async def test_query_non_permission_call_error_still_logs_error(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exc = TrueNASCallError("boom", code=22, errname="EINVAL", reason="bad params")
    connected_api._client.call.side_effect = exc
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        assert await connected_api.query("system.info") is None
    error_records = [record for record in caplog.records if record.levelname == "ERROR"]
    assert error_records
    assert all(record.exc_info is not None for record in error_records)
    expected_message = ERROR_API_FORMAT % ("truenas.local", "system.info", exc)
    assert any(record.getMessage() == expected_message for record in error_records)


# ---------------------------
#   error / scheme properties
# ---------------------------
def test_error_property_defaults_empty(api: TrueNASAPI) -> None:
    assert api.error == ""


# ---------------------------
#   subscribe_events / unsubscribe_events
# ---------------------------
async def test_subscribe_events_returns_queue(connected_api: TrueNASAPI) -> None:
    mock_queue = MagicMock()
    connected_api._client.subscribe = AsyncMock(return_value=("sub-123", mock_queue))
    sub_id, queue = await connected_api.subscribe_events("app.stats")
    assert sub_id == "sub-123"
    assert queue is mock_queue


async def test_subscribe_events_returns_none_on_failure(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.subscribe = AsyncMock(
        side_effect=TrueNASCallError("boom", reason="nope")
    )
    sub_id, queue = await connected_api.subscribe_events("app.stats")
    assert sub_id is None
    assert queue is None
    assert connected_api.error == "nope"


async def test_subscribe_events_permission_denied_logs_debug_not_error(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    connected_api._client.subscribe = AsyncMock(
        side_effect=TrueNASCallError(
            "Not authorized",
            code=13,
            errname="EACCES",
            reason="[EACCES] Not authorized",
        )
    )
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        sub_id, queue = await connected_api.subscribe_events("app.stats")
    assert sub_id is None
    assert queue is None
    assert not any(record.levelname == "ERROR" for record in caplog.records)


async def test_subscribe_events_non_permission_call_error_still_logs_error(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exc = TrueNASCallError("boom", code=22, errname="EINVAL", reason="bad params")
    connected_api._client.subscribe = AsyncMock(side_effect=exc)
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        sub_id, queue = await connected_api.subscribe_events("app.stats")
    assert sub_id is None
    assert queue is None
    error_records = [record for record in caplog.records if record.levelname == "ERROR"]
    assert error_records
    assert all(record.exc_info is not None for record in error_records)
    expected_message = ERROR_API_FORMAT % ("truenas.local", "app.stats", exc)
    assert any(record.getMessage() == expected_message for record in error_records)


async def test_unsubscribe_events_calls_client(connected_api: TrueNASAPI) -> None:
    connected_api._client.unsubscribe = AsyncMock()
    await connected_api.unsubscribe_events("sub-123")
    connected_api._client.unsubscribe.assert_awaited_once_with("sub-123")


async def test_unsubscribe_events_handles_call_error(connected_api: TrueNASAPI) -> None:
    connected_api._client.unsubscribe = AsyncMock(
        side_effect=TrueNASCallError("boom", reason="no such sub")
    )
    await connected_api.unsubscribe_events("sub-123")
    assert connected_api.error == ""


async def test_unsubscribe_events_logs_only_debug_with_subscription_id(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unsubscribe failures during expected shutdown/disconnect races stay quiet.

    Only the DEBUG log (which already carries the subscription_id for
    diagnostics) should fire; no redundant ERROR-level duplicate.
    """
    exc = TrueNASCallError("boom", code=22, errname="EINVAL", reason="bad params")
    connected_api._client.unsubscribe = AsyncMock(side_effect=exc)
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        await connected_api.unsubscribe_events("sub-123")
    assert not [record for record in caplog.records if record.levelname == "ERROR"]
    debug_records = [record for record in caplog.records if record.levelname == "DEBUG"]
    assert any("sub-123" in record.getMessage() for record in debug_records)


async def test_unsubscribe_events_handles_generic_error(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.unsubscribe = AsyncMock(
        side_effect=TrueNASError("boom"),
    )
    await connected_api.unsubscribe_events("sub-123")
    assert connected_api.error == ERR_UNKNOWN


async def test_get_subscription_events_success(connected_api: TrueNASAPI) -> None:
    events = [
        {"id": 1, "name": "app.stats", "data": {"foo": "bar"}},
        {"id": 2, "name": "app.other", "data": {"baz": "qux"}},
    ]
    connected_api._client.get_subscription_events = AsyncMock(return_value=events)

    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123"
    )

    assert len(result) == 2
    assert result[0]["id"] == 1
    assert result[1]["id"] == 2
    assert error == ""
    assert is_connection_error is False
    assert connected_api.error == ""


async def test_get_subscription_events_debug_log_is_redacted(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Drained events are logged redacted, but returned unchanged."""
    events = [{"id": 1, "fields": {"password": "EVENT-PW"}}]
    connected_api._client.get_subscription_events = AsyncMock(return_value=events)
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        result, _, _ = await connected_api.get_subscription_events("sub-123")
    assert result[0]["fields"]["password"] == "EVENT-PW"
    assert "EVENT-PW" not in caplog.text
    assert api_module._REDACTED in caplog.text


async def test_get_subscription_events_empty_still_subscribed(
    connected_api: TrueNASAPI,
) -> None:
    """An empty read while still subscribed is a routine "nothing new yet".

    Must not be misclassified as a connection error just because the result
    happened to be empty -- only a *missing* subscription afterward means
    the connection actually dropped (see the disconnect-sentinel test).
    """
    connected_api._client.get_subscription_events = AsyncMock(return_value=[])
    connected_api._client.is_subscribed = AsyncMock(return_value=True)

    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123"
    )

    assert result == []
    assert error == ""
    assert is_connection_error is False
    connected_api._client.is_subscribed.assert_awaited_once_with("sub-123")


async def test_get_subscription_events_empty_after_disconnect_sentinel(
    connected_api: TrueNASAPI,
) -> None:
    """A mid-read disconnect must be reported even though the underlying client

    signals it by silently draining a queue-terminator sentinel and returning
    [] rather than raising -- an empty result alone is ambiguous with a
    routine "nothing new yet" timeout, so this is only detectable by also
    checking that the subscription itself is now gone.
    """
    connected_api._client.get_subscription_events = AsyncMock(return_value=[])
    connected_api._client.is_subscribed = AsyncMock(return_value=False)

    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123"
    )

    assert result == []
    assert error == ERR_LOST_QUERY
    assert is_connection_error is True
    assert connected_api.error == ERR_LOST_QUERY


async def test_get_subscription_events_empty_is_subscribed_raises(
    connected_api: TrueNASAPI,
) -> None:
    """A TrueNASError from is_subscribed() itself must still be classified

    normally by the existing except-block, not left unhandled just because
    it's raised from the new disambiguation check rather than from the read.
    """
    connected_api._client.get_subscription_events = AsyncMock(return_value=[])
    connected_api._client.is_subscribed = AsyncMock(
        side_effect=TrueNASConnectionRefusedError("refused"),
    )

    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123"
    )

    assert result == []
    assert error == ERR_CONNECTION_REFUSED
    assert is_connection_error is True


async def test_get_subscription_events_call_error(connected_api: TrueNASAPI) -> None:
    connected_api._client.get_subscription_events = AsyncMock(
        side_effect=TrueNASCallError("boom", reason="nope")
    )
    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123"
    )
    assert result == []
    assert error == "nope"
    assert is_connection_error is False
    assert connected_api.error == "nope"


async def test_get_subscription_events_permission_denied_logs_debug_not_error(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    connected_api._client.get_subscription_events = AsyncMock(
        side_effect=TrueNASCallError(
            "Not authorized",
            code=13,
            errname="EACCES",
            reason="[EACCES] Not authorized",
        )
    )
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        (
            result,
            error,
            is_connection_error,
        ) = await connected_api.get_subscription_events("sub-123")
    assert result == []
    assert error
    assert is_connection_error is False
    assert not any(record.levelname == "ERROR" for record in caplog.records)


async def test_get_subscription_events_non_permission_call_error_still_logs_error(
    connected_api: TrueNASAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exc = TrueNASCallError("boom", code=22, errname="EINVAL", reason="bad params")
    connected_api._client.get_subscription_events = AsyncMock(side_effect=exc)
    with caplog.at_level("DEBUG", logger=api_module.__name__):
        (
            result,
            error,
            is_connection_error,
        ) = await connected_api.get_subscription_events("sub-123")
    assert result == []
    assert error
    assert is_connection_error is False
    error_records = [record for record in caplog.records if record.levelname == "ERROR"]
    assert error_records
    assert all(record.exc_info is not None for record in error_records)
    expected_message = ERROR_API_FORMAT % ("truenas.local", "sub-123", exc)
    assert any(record.getMessage() == expected_message for record in error_records)


async def test_get_subscription_events_generic_error(connected_api: TrueNASAPI) -> None:
    connected_api._client.get_subscription_events = AsyncMock(
        side_effect=TrueNASError("boom"),
    )
    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123"
    )
    assert result == []
    assert error == ERR_UNKNOWN
    assert is_connection_error is False
    assert connected_api.error == ERR_UNKNOWN


async def test_get_subscription_events_connection_closed_mid_call(
    connected_api: TrueNASAPI,
) -> None:
    """A TrueNASConnectionClosedError raised mid-call is the one TrueNASError

    subtype that genuinely means THIS call's own connection was lost, as
    opposed to an application-level TrueNASCallError or any other
    TrueNASError -- so it's the one generic-exception case that must report
    is_connection_error=True (see get_subscription_events()'s docstring).
    """
    connected_api._client.get_subscription_events = AsyncMock(
        side_effect=TrueNASConnectionClosedError("boom", phase="call"),
    )
    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123"
    )
    assert result == []
    assert error == ERR_LOST_QUERY
    assert is_connection_error is True


async def test_get_subscription_events_other_connection_error_mid_call(
    connected_api: TrueNASAPI,
) -> None:
    """is_connection_error must be True for every TrueNASConnectionError

    subtype, not just TrueNASConnectionClosedError -- it's checked via
    isinstance(exc, TrueNASConnectionError), so e.g. a
    TrueNASConnectionRefusedError raised mid-call (the connection dropping
    between the initial connect() check and the actual read) must also
    report it, not just the initial-connect-failure branch above.
    """
    connected_api._client.get_subscription_events = AsyncMock(
        side_effect=TrueNASConnectionRefusedError("refused"),
    )
    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123"
    )
    assert result == []
    assert error == ERR_CONNECTION_REFUSED
    assert is_connection_error is True


async def test_subscribe_events_connect_returns_false(api: TrueNASAPI) -> None:
    """subscribe_events: connection failure when connect() returns False."""
    api._client.connected = False
    api.connect = AsyncMock(return_value=False)

    sub_id, queue = await api.subscribe_events("app.stats")

    assert sub_id is None
    assert queue is None
    assert api.error == ERR_CONNECTION_REFUSED


async def test_get_subscription_events_connect_returns_false(api: TrueNASAPI) -> None:
    """get_subscription_events: connection failure when connect() returns False."""
    api._client.connected = False
    api.connect = AsyncMock(return_value=False)

    result, error, is_connection_error = await api.get_subscription_events("sub-123")

    assert result == []
    assert error == ERR_CONNECTION_REFUSED
    assert is_connection_error is True
    assert api.error == ERR_CONNECTION_REFUSED


async def test_is_subscribed_returns_false_when_not_connected(api: TrueNASAPI) -> None:
    api._client = None
    assert await api.is_subscribed("sub-123") is False


async def test_is_subscribed_delegates_when_connected(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._client.is_subscribed = AsyncMock(return_value=True)
    assert await connected_api.is_subscribed("sub-123") is True
    connected_api._client.is_subscribed.assert_called_once_with("sub-123")


async def test_is_subscribed_degrades_to_false_on_client_error(
    connected_api: TrueNASAPI,
) -> None:
    """A transient client/protocol error must degrade to 'not subscribed'
    (#101 review) so callers fall back to resubscribing/polling instead of
    letting the exception escape the source getter."""
    connected_api._client.is_subscribed = AsyncMock(
        side_effect=TrueNASCallError("boom")
    )
    assert await connected_api.is_subscribed("sub-123") is False


async def test_subscribe_events_clears_previous_error_on_success(
    connected_api: TrueNASAPI,
) -> None:
    connected_api._error = "previous error"
    mock_queue = MagicMock()
    connected_api._client.subscribe = AsyncMock(return_value=("sub-123", mock_queue))

    sub_id, queue = await connected_api.subscribe_events("app.stats")

    assert sub_id == "sub-123"
    assert queue is mock_queue
    assert connected_api.error == ""


async def test_get_subscription_events_passes_timeout(
    connected_api: TrueNASAPI,
) -> None:
    events = [{"id": 1}]
    connected_api._client.get_subscription_events = AsyncMock(return_value=events)

    result, error, is_connection_error = await connected_api.get_subscription_events(
        "sub-123", event_timeout=1.5
    )

    assert result == events
    connected_api._client.get_subscription_events.assert_awaited_once_with(
        "sub-123", event_timeout=1.5
    )
    assert error == ""
    assert is_connection_error is False
    assert connected_api.error == ""


async def test_get_subscription_events_truenas_call_error(
    connected_api: TrueNASAPI,
) -> None:
    error = TrueNASCallError("boom")
    connected_api._client.get_subscription_events = AsyncMock(side_effect=error)

    (
        result,
        returned_error,
        is_connection_error,
    ) = await connected_api.get_subscription_events("sub-123", event_timeout=1.0)

    assert result == []
    assert returned_error == str(error)
    assert is_connection_error is False
    assert connected_api.error == str(error)
