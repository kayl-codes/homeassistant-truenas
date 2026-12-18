"""Unit tests for release_notes.py."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientError

from custom_components.truenas_ce.release_notes import (
    async_fetch_release_notes,
    release_notes_url,
)

_MARKDOWN = """## Notable Changes and Known Issues {#notes}

<!-- Hugo-processed content -->
<div style="display: none;" id="release-tab-content-source">
  <div data-tab-id="27.0.1" data-tab-label="27.0.1">

December 15, 2026

* Fixes `zfs <dataset>` handling, see [Containers]({{< ref "/Containers.md" >}}).
* Read [the guide](/scale/27/guide/) and [upgrading](#upgrading).

![shot](/images/shot.png)
{{< hint type=warning >}}
Back up first.
{{< /hint >}}
<div class="note">Nested box</div>

<a href="#full-changelog" target="_blank">Click here</a> for more.

  </div>
  <div data-tab-id="27.0.0" data-tab-label="27.0.0">

Initial release.

{{< expand "27-RC.1 Notable Changes" "v" >}}
Candidate notes.
{{< /expand >}}

  </div>
  <div data-tab-id="25.10.1-25.10.2" data-tab-label="25.10.1 - 25.10.2">

{{< expand "25.10.2 Notable Changes" "v" >}}
Second.
{{< expand "25.10.2.1 Notable Changes" "v" >}}
Hotfix.
{{< /expand >}}
Second, continued.
{{< /expand >}}

  </div>
</div>
"""

_PAGE = "https://www.truenas.com/docs/scale/27/gettingstarted/versionnotes/"


def _session(text: str = _MARKDOWN, error: Exception | None = None) -> MagicMock:
    response = MagicMock()
    response.raise_for_status = MagicMock(side_effect=error)
    response.text = AsyncMock(return_value=text)
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    return session


@pytest.mark.parametrize(
    ("version", "branch"),
    [
        ("27.0.1", "27"),
        ("27-RC.1", "27"),
        ("25.10.3.1", "25.10"),
        ("25.10-BETA.1", "25.10"),
    ],
)
def test_release_notes_url(version: str, branch: str) -> None:
    assert release_notes_url(version) == (
        f"https://www.truenas.com/docs/scale/{branch}"
        f"/gettingstarted/versionnotes/#{version}"
    )


@pytest.mark.parametrize(
    "version", ["25.04.2", "24.10", "25", "None", "", "27.0.0-MASTER-20261201"]
)
def test_release_notes_url_without_documentation(version: str) -> None:
    assert release_notes_url(version) is None


async def test_fetch_cleans_the_section_of_the_version() -> None:
    session = _session()

    notes = await async_fetch_release_notes(session, "27.0.1")

    assert session.get.call_args.args[0] == (
        "https://raw.githubusercontent.com/truenas/documentation/27"
        "/content/GettingStarted/VersionNotes.md"
    )
    assert notes is not None
    assert notes.startswith("December 15, 2026")
    assert "`zfs <dataset>` handling, see Containers." in notes
    assert "[the guide](https://www.truenas.com/scale/27/guide/)" in notes
    assert f"[upgrading]({_PAGE}#upgrading)" in notes
    assert f"[Click here]({_PAGE}#full-changelog) for more." in notes
    assert "Back up first." in notes
    assert "Nested box" in notes
    for markup in ("{{", "<div", "<a ", "![", "Initial release"):
        assert markup not in notes


async def test_fetch_drops_nested_notes_of_other_releases() -> None:
    notes = await async_fetch_release_notes(_session(), "27.0.0")

    assert notes == "Initial release."


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("25.10.2", "Second.\n\nSecond, continued."),
        ("25.10.2.1", "Hotfix."),
    ],
)
async def test_fetch_reads_collapsed_blocks(version: str, expected: str) -> None:
    assert await async_fetch_release_notes(_session(), version) == expected


@pytest.mark.parametrize(
    "markdown",
    [
        "",
        '<div data-tab-id="27.0.1">never closed',
        '<div data-tab-id="27.0.1">\n<!-- empty -->\n</div>',
    ],
)
async def test_fetch_without_usable_section(
    markdown: str, caplog: pytest.LogCaptureFixture
) -> None:
    assert await async_fetch_release_notes(_session(markdown), "27.0.1") is None
    assert "No release notes for TrueNAS 27.0.1 found" in caplog.text


@pytest.mark.parametrize("error", [ClientError("404"), TimeoutError()])
async def test_fetch_error(error: Exception, caplog: pytest.LogCaptureFixture) -> None:
    assert await async_fetch_release_notes(_session(error=error), "27.0.1") is None
    assert "Could not fetch the TrueNAS 27.0.1 release notes" in caplog.text


async def test_fetch_skips_undocumented_version() -> None:
    session = _session()

    assert await async_fetch_release_notes(session, "25.04.2") is None
    session.get.assert_not_called()
