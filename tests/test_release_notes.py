"""Unit tests for release_notes.py."""

from __future__ import annotations

import logging
import time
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
_SOURCE = (
    "https://raw.githubusercontent.com/truenas/documentation/27"
    "/content/GettingStarted/VersionNotes.md"
)
_LOGGER_NAME = "custom_components.truenas_ce.release_notes"


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == _LOGGER_NAME and record.levelno == logging.WARNING
    ]


def _session(text: str = _MARKDOWN, content_length: object = None) -> MagicMock:
    response = MagicMock()
    response.text = AsyncMock(return_value=text)
    response.content_length = content_length
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    return session


@pytest.mark.parametrize(
    ("version", "branch"),
    [
        ("27.0.1", "27"),
        ("27-RC.1", "27"),
        ("25.10.9", "25.10"),
        ("25.10.12", "25.10"),
        ("26.0.0", "26"),
        ("26.0.3", "26"),
        ("26-BETA.1", "26"),
        ("27.0.0-rc.1", "27"),
        ("27.0.0-beta.1", "27"),
    ],
)
def test_release_notes_url(version: str, branch: str) -> None:
    assert release_notes_url(version) == (
        f"https://www.truenas.com/docs/scale/{branch}"
        f"/gettingstarted/versionnotes/#{version}"
    )


@pytest.mark.parametrize(
    ("version", "tab"),
    [
        ("25.10.1", "25.10.1-25.10.8"),
        ("25.10.3", "25.10.1-25.10.8"),
        ("25.10.3.1", "25.10.1-25.10.8"),
        ("25.10.8", "25.10.1-25.10.8"),
        ("25.10.3-RC.1", "25.10.1-25.10.8"),
        ("25.10.0", "25.10.0"),
        ("25.10.0-RC.1", "25.10.0"),
        ("25.10.0.1", "25.10.0"),
        ("25.10-RC.1", "25.10.0"),
        ("25.10-BETA.1", "25.10.0"),
        ("25.10", "25.10.0"),
    ],
)
def test_release_notes_url_points_to_the_grouped_tab(version: str, tab: str) -> None:
    assert release_notes_url(version) == (
        f"https://www.truenas.com/docs/scale/25.10/gettingstarted/versionnotes/#{tab}"
    )


@pytest.mark.parametrize(
    "version",
    [
        "25.04.2",
        "24.10",
        "25.9.4",
        "25",
        "None",
        "",
        "27.0.0-MASTER-20261201",
        "٢٧.0.1",
    ],
)
def test_release_notes_url_without_documentation(version: str) -> None:
    assert release_notes_url(version) is None


@pytest.mark.parametrize(
    ("version", "branch"),
    [("27.0.1", "27"), ("26.0.1", "26"), ("25.10.3", "25.10"), ("25.10.9", "25.10")],
)
async def test_fetch_reads_the_branch_of_the_version(version: str, branch: str) -> None:
    session = _session("")

    await async_fetch_release_notes(session, version)

    assert session.get.call_args.args[0] == (
        f"https://raw.githubusercontent.com/truenas/documentation/{branch}"
        "/content/GettingStarted/VersionNotes.md"
    )


async def test_fetch_finds_a_version_inside_a_grouped_tab() -> None:
    markdown = (
        '<div data-tab-id="25.10.1-25.10.8" data-tab-label="25.10.1 – 25.10.8">\n'
        '{{< expand "25.10.4 Notable Changes" "v" >}}\nFour.\n{{< /expand >}}\n'
        '{{< expand "25.10.3 Notable Changes" "v" >}}\nThree.\n{{< /expand >}}\n'
        "</div>\n"
    )

    assert await async_fetch_release_notes(_session(markdown), "25.10.3") == "Three."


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


def _tab(body: str, version: str = "27.0.1") -> str:
    return f'<div data-tab-id="{version}">\n{body}\n</div>\n'


async def test_fetch_cleans_the_markup_exactly() -> None:
    body = """
<!--
a comment with a </div> in it
-->
<script>
alert("x")
</script>



### Fixes {#fixes}
Line<br />
{{< expand "Details" "v" >}}Kept.{{< /expand >}}
[SMB](ManageSMBShares#auditing), [site](https://example.org/a),
[broken](//[abc)
"""

    assert await async_fetch_release_notes(_session(_tab(body)), "27.0.1") == (
        "### Fixes\nLine\nKept.\n"
        f"[SMB]({_PAGE}ManageSMBShares#auditing), [site](https://example.org/a),\n"
        "[broken](//[abc)"
    )


async def test_fetch_keeps_the_collapsed_block_of_the_version_itself() -> None:
    body = 'Date.\n{{< expand "27.0.1 Notable Changes" "v" >}}\nFixed.\n{{< /expand >}}'

    notes = await async_fetch_release_notes(_session(_tab(body)), "27.0.1")

    assert notes == "Date.\n\nFixed."


async def test_fetch_keeps_its_own_collapsed_block_in_either_case() -> None:
    version = "26.0.0-BETA.1"
    body = '{{< expand "26.0.0-beta.1 Notable changes" "v" >}}Fixed.{{< /expand >}}'
    session = _session(_tab(body, "26.0.0-beta.1"))

    assert await async_fetch_release_notes(session, version) == "Fixed."


async def test_fetch_drops_other_notes_in_either_case() -> None:
    body = 'Date.\n{{< expand "27-rc.1 notable changes" "v" >}}Old.{{< /expand >}}'

    assert await async_fetch_release_notes(_session(_tab(body)), "27.0.1") == "Date."


async def test_fetch_counts_an_overlong_opening_tag() -> None:
    body = f'<div class="{"x" * 600}">Box.</div>\nAfter.'

    notes = await async_fetch_release_notes(_session(_tab(body)), "27.0.1")

    assert notes is not None
    assert notes.endswith("After.")


async def test_fetch_removes_scripts_and_comments_in_any_spelling() -> None:
    body = (
        "Start.\n<SCRIPT>alert(1)</SCRIPT >\n<!-- hidden --!>\n"
        "<Script\ntype='x'>\nalert(2)\n</script\t>\nEnd."
    )

    notes = await async_fetch_release_notes(_session(_tab(body)), "27.0.1")

    assert notes == "Start.\n\nEnd."


async def test_fetch_keeps_openers_quoted_as_code() -> None:
    body = "Fixes `<script>` and `<!--` injection:\n```\n<!--\n```\nDone."

    notes = await async_fetch_release_notes(_session(_tab(body)), "27.0.1")

    assert notes == body


@pytest.mark.parametrize(
    "hidden",
    [
        "<SCRIPT>alert(1)</SCRIPT>",
        "<script>alert(1)</script >",
        "<Script type='x'>alert(1)</sCrIpT\n>",
        "<!-- a comment --!>",
        "<!-- a </div> comment -->",
    ],
)
async def test_fetch_drops_hidden_markup_in_any_form(hidden: str) -> None:
    body = f"Before.\n{hidden}\nAfter."

    notes = await async_fetch_release_notes(_session(_tab(body)), "27.0.1")

    assert notes == "Before.\n\nAfter."


async def test_fetch_does_not_stall_on_many_unterminated_end_tags() -> None:
    # Each "</script " is a failed end-tag candidate; unbounded, every one of them
    # scanned to the end of the page (quadratic, about 7 s for 512 KiB).
    # No ">" anywhere: a wrapping tab would end the first candidate at its "</div>".
    markdown = "<script>" + "</script " * 50000
    started = time.perf_counter()

    notes = await async_fetch_release_notes(_session(markdown), "27.0.1")

    assert notes is None
    assert time.perf_counter() - started < 2


async def test_fetch_hides_the_rest_after_an_overlong_end_tag() -> None:
    # An end tag with more than 200 characters before its ">" is not recognised;
    # like an unclosed script, it hides the rest of the page.
    body = f"Before.\n<script>x</script {'y' * 250}>\nAfter."

    notes = await async_fetch_release_notes(_session(_tab(body)), "27.0.1")

    assert notes is None


async def test_fetch_prefers_the_tab_over_a_collapsed_block() -> None:
    markdown = (
        '{{< expand "27.0.1 Notable Changes" "v" >}}Block.{{< /expand >}}\n'
        + _tab("Tab.")
    )

    assert await async_fetch_release_notes(_session(markdown), "27.0.1") == "Tab."


@pytest.mark.parametrize(
    ("version", "markdown"),
    [
        ("27-RC.1", _MARKDOWN),
        ("26.0.0-BETA.1", _tab("Candidate notes.", "26.0.0-beta.1")),
    ],
)
async def test_fetch_prereleases(version: str, markdown: str) -> None:
    notes = await async_fetch_release_notes(_session(markdown), version)

    assert notes == "Candidate notes."


@pytest.mark.parametrize(
    "markdown",
    [
        "",
        '<div data-tab-id="27.0.1">never closed',
        _tab("<!-- empty -->"),
        _tab('Date.\n{{< expand "27.0.0 Notable Changes" "v" >}}\nOld.'),
        "<!-- never closed\n" + _tab("Hidden."),
        "<script>\n" + _tab("Hidden."),
    ],
)
async def test_fetch_without_usable_section(
    markdown: str, caplog: pytest.LogCaptureFixture
) -> None:
    assert await async_fetch_release_notes(_session(markdown), "27.0.1") is None
    assert _warnings(caplog) == [
        f"No release notes for TrueNAS 27.0.1 found in {_SOURCE}"
    ]


async def test_fetch_refuses_an_oversized_page(
    caplog: pytest.LogCaptureFixture,
) -> None:
    markdown = _tab("Notes.") + " " * 512 * 1024

    assert await async_fetch_release_notes(_session(markdown), "27.0.1") is None
    assert _warnings(caplog) == [
        f"TrueNAS release notes page {_SOURCE} is too large "
        f"({len(markdown)} characters)"
    ]


@pytest.mark.parametrize(
    ("stage", "error", "reason"),
    [
        ("connect", ClientError("refused"), "refused"),
        ("status", ClientError("404"), "404"),
        ("status", TimeoutError(), "TimeoutError"),
        (
            "text",
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte"),
            "'utf-8' codec can't decode byte 0xff in position 0: bad byte",
        ),
        ("text", LookupError("unknown encoding: x-foo"), "unknown encoding: x-foo"),
    ],
)
async def test_fetch_error(
    stage: str,
    error: Exception,
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _session()
    response = session.get.return_value.__aenter__.return_value
    if stage == "connect":
        session.get.return_value.__aenter__.side_effect = error
    elif stage == "status":
        response.raise_for_status.side_effect = error
    else:
        response.text.side_effect = error

    assert await async_fetch_release_notes(session, "27.0.1") is None
    assert _warnings(caplog) == [
        f"Could not fetch the TrueNAS 27.0.1 release notes from {_SOURCE}: {reason}"
    ]


async def test_fetch_skips_undocumented_version() -> None:
    session = _session()

    assert await async_fetch_release_notes(session, "25.04.2") is None
    session.get.assert_not_called()


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        pytest.param(
            _tab("Use `<div>` boxes.") + '<div data-tab-id="27.0.0">Other</div>',
            "Use `` boxes.",
            id="opener-in-code-span",
        ),
        pytest.param(
            _tab("Closing `</div>` tag.\nMore text"),
            "Closing `` tag.\nMore text",
            id="closer-in-code-span",
        ),
        pytest.param(
            _tab("Example:\n```html\n<div>\n```\nAfter."),
            "Example:\n```html\n\n```\nAfter.",
            id="opener-in-fence",
        ),
        pytest.param(
            '{{< expand "27.0.1 Notable Changes" "v" >}}\n'
            'Quote `{{< expand "x" "v" >}}` here.\n{{< /expand >}}\nTail.',
            "Quote `` here.",
            id="expand-in-code-span",
        ),
    ],
)
async def test_fetch_ignores_block_tags_quoted_as_code(
    markdown: str, expected: str
) -> None:
    # The section is found and complete. The cleanup still drops the quoted tags
    # themselves, as it does everywhere else; that is what ``expected`` shows.
    notes = await async_fetch_release_notes(_session(markdown), "27.0.1")

    assert notes == expected


async def test_fetch_refuses_a_page_announced_as_too_large(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _session(content_length=512 * 1024 + 1)

    assert await async_fetch_release_notes(session, "27.0.1") is None
    assert _warnings(caplog) == [
        f"TrueNAS release notes page {_SOURCE} is too large (524289 bytes)"
    ]
    session.get.return_value.__aenter__.return_value.text.assert_not_awaited()


async def test_fetch_does_not_stall_on_many_nested_blocks() -> None:
    # Each nested block is scanned on its own; scanning from every opener to the
    # end of the page would be quadratic in the number of blocks.
    nested = '{{< expand "27.0.0 Notable Changes" "v" >}}x{{< /expand >}}' * 8000
    started = time.perf_counter()

    notes = await async_fetch_release_notes(_session(_tab(nested + "Own.")), "27.0.1")

    assert notes == "Own."
    assert time.perf_counter() - started < 2


@pytest.mark.parametrize("length", [512 * 1024, None, "999999", -1])
async def test_fetch_reads_a_page_within_or_without_an_announced_size(
    length: object,
) -> None:
    session = _session(content_length=length)

    assert await async_fetch_release_notes(session, "27.0.1") is not None
    session.get.return_value.__aenter__.return_value.text.assert_awaited_once()


async def test_fetch_finds_a_lowercase_version_in_an_uppercase_tab() -> None:
    markdown = _tab("RC notes.", "27.0.0-RC.1")

    notes = await async_fetch_release_notes(_session(markdown), "27.0.0-rc.1")

    assert notes == "RC notes."


async def test_fetch_ignores_a_closer_quoted_inside_a_nested_block() -> None:
    markdown = _tab(
        '{{< expand "27.0.0 Notable Changes" "v" >}}\n'
        "Old `{{< /expand >}}` still old.\n"
        "{{< /expand >}}\nOwn."
    )

    assert await async_fetch_release_notes(_session(markdown), "27.0.1") == "Own."


async def test_fetch_falls_back_when_a_fence_is_never_closed() -> None:
    markdown = _tab("Intro\n```html\n<div>x") + _tab("Other", "27.0.0")

    assert await async_fetch_release_notes(_session(markdown), "27.0.1") is None
