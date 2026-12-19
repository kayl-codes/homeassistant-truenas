"""TrueNAS system release notes, read from the official documentation sources.

``update.status`` carries no release notes, so they are taken from the
Markdown behind https://www.truenas.com/docs, one branch per release line.
"""

from __future__ import annotations

import re
from logging import getLogger
from urllib.parse import urljoin

from aiohttp import ClientError, ClientSession, ClientTimeout

from .api import SECRET_SCRUB_FILTER, scrub_exception

_LOGGER = getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)

_SOURCE_URL = (
    "https://raw.githubusercontent.com/truenas/documentation/{branch}"
    "/content/GettingStarted/VersionNotes.md"
)
_PAGE_URL = "https://www.truenas.com/docs/scale/{branch}/gettingstarted/versionnotes/"
_TIMEOUT = ClientTimeout(total=10)
# The largest page is about 110 000 characters; far bigger ones are not parsed.
_MAX_LENGTH = 512 * 1024

# "27.0.1", "25.10.3.1", "27-RC.1"; anything else (nightlies) has no notes.
_VERSION = re.compile(
    r"(\d{2})(?:\.(\d{1,2}))?(?:\.(\d+))?(?:\.\d+)*(?:-(?:BETA|RC)(?:\.\d+)?)?",
    re.IGNORECASE | re.ASCII,
)
# From this major version on, a documentation branch is named after it alone.
_FIRST_ANNUAL_MAJOR = 26
# Older release lines have no such page.
_FIRST_DOCUMENTED = (25, 10)
# The 25.10 page groups releases in tabs whose id is not the version: the patch
# releases 1 to 8 share one tab, and 25.10.0 also holds its hotfix and
# pre-releases. Every other release has a tab of its own, named after it.
_GROUPED_TABS = {"25.10": ((1, 8, "25.10.1-25.10.8"), (0, 0, "25.10.0"))}

# The repetitions are bounded so that a broken page cannot stall the event loop.
# The tail of a tag is optional: an over-long opener must still be counted.
_DIV_TAG = re.compile(r"<(/?)div\b(?:[^<>]{0,500}>)?")
_EXPAND_TAG = re.compile(r"\{\{<\s*(/?)expand\b(?:[^\n]{0,200}?>\}\})?")
_NESTED_NOTES = re.compile(
    r'\{\{<\s*expand\s+"([^"\n]{0,60}) Notable Changes"[^>\n]{0,100}>\}\}',
    re.IGNORECASE,
)

# An unclosed comment or script hides the rest of the page, as in a browser. Code
# is matched first (group 1) and kept: it may quote such an opener. HTML tags are
# case-insensitive, a comment may end in "--!>" and an end tag may carry blanks.
_CODE = r"```.*?```|`[^`\n]*`"
_HIDDEN = re.compile(
    rf"({_CODE})"
    r"|<!--(?:.*?--!?>|.*)"
    r"|<script\b(?:.*?</script\b[^>]{0,200}>|.*)",
    re.DOTALL | re.IGNORECASE,
)
_SHORTCODE_LINK = re.compile(r"\[([^\]\n]{0,300})\]\(\s{0,5}\{\{.{0,300}?\}\}\s{0,5}\)")
_SHORTCODE = re.compile(r"\{\{[<%].{0,500}?[%>]\}\}", re.DOTALL)
_IMAGE = re.compile(r"!\[[^\]\n]{0,300}\]\([^)\n]{0,500}\)")
_HTML_LINK = re.compile(
    r'<a\s[^>]{0,500}?href="([^"]{0,500})"[^>]{0,500}>(.{0,500}?)</a>', re.DOTALL
)
_LINK = re.compile(r"\]\(([^)\s]{1,500})\)")
# Only known tags: placeholders such as `<dataset>` in code must survive.
_HTML_TAG = re.compile(
    r"</?(?:a|b|br|code|div|em|i|img|kbd|li|ol|p|span|strong|sub|sup|u|ul)"
    r"(?:\s[^>]{0,500})?/?>"
)
_HEADING_ID = re.compile(r"[ \t]{0,5}\{#[\w-]{1,100}\}")
_BLANK_LINES = re.compile(r"\n{3,}")


def _docs_page(version: str) -> tuple[str, int] | None:
    """Return the documentation branch and patch number of ``version``, if any."""
    if not (match := _VERSION.fullmatch(version)):
        return None
    major, minor = int(match[1]), int(match[2] or 0)
    patch = int(match[3] or 0)
    if major >= _FIRST_ANNUAL_MAJOR:
        return str(major), patch
    if (major, minor) < _FIRST_DOCUMENTED:
        return None
    return f"{major}.{match[2]}", patch


def _tab_anchor(version: str, branch: str, patch: int) -> str:
    """Return the id of the tab that shows the notes of ``version``."""
    return next(
        (
            tab
            for first, last, tab in _GROUPED_TABS.get(branch, ())
            if first <= patch <= last
        ),
        version,
    )


def release_notes_url(version: str) -> str | None:
    """Return the documentation page showing the notes of ``version``."""
    if (page := _docs_page(version)) is None:
        return None
    branch, patch = page
    return f"{_PAGE_URL.format(branch=branch)}#{_tab_anchor(version, branch, patch)}"


def _block(text: str, start: int, tag: re.Pattern[str]) -> tuple[str, int] | None:
    """Return the content of the block opened just before ``start`` and its end.

    ``tag`` matches both the opening and the closing tag, with the slash of the
    latter as its first group. A tag quoted as code does not count. ``None`` if
    the block is never closed.
    """
    # One pass that stops at the end of the block: code is consumed as a whole, so
    # a tag inside it is never seen, and the cost does not depend on the rest.
    scan = re.compile(rf"(?:{_CODE})|{tag.pattern}", re.DOTALL)
    depth = 1
    for match in scan.finditer(text, start):
        if match[1] is None:
            continue
        depth += -1 if match[1] else 1
        if not depth:
            return text[start : match.start()], match.end()
    return None


def _drop_nested_notes(section: str, version: str) -> str | None:
    """Remove the collapsed notes of other releases nested in ``section``.

    ``None`` if one of them is never closed: where it ends is unknown then.
    """
    position = 0
    while opener := _NESTED_NOTES.search(section, position):
        if opener[1].casefold() == version.casefold():
            position = opener.end()
            continue
        if (block := _block(section, opener.end(), _EXPAND_TAG)) is None:
            return None
        section = section[: opener.start()] + section[block[1] :]
        position = opener.start()
    return section


def _find_section(markdown: str, version: str) -> str | None:
    """Return the notes of ``version``: its own tab, or a collapsed block."""
    markdown = _HIDDEN.sub(lambda match: match[1] or "", markdown)
    escaped = re.escape(version)
    for pattern, tag in (
        (rf'<div\s+data-tab-id="{escaped}"[^>]{{0,500}}>', _DIV_TAG),
        (
            rf'\{{\{{<\s*expand\s+"{escaped} Notable Changes"[^>\n]{{0,100}}>\}}\}}',
            _EXPAND_TAG,
        ),
    ):
        # The documentation writes "beta" in either case.
        if (opener := re.search(pattern, markdown, re.IGNORECASE)) and (
            block := _block(markdown, opener.end(), tag)
        ):
            return _drop_nested_notes(block[0], version)
    return None


def _absolute(page: str, target: str) -> str:
    """Resolve ``target`` against ``page``; a malformed one is kept as it is."""
    try:
        return urljoin(page, target)
    except ValueError:
        return target


def _to_markdown(section: str, page: str) -> str:
    """Strip the site generator's markup and make relative links absolute."""
    text = _SHORTCODE_LINK.sub(r"\1", section)
    text = _SHORTCODE.sub("", text)
    text = _IMAGE.sub("", text)
    text = _HTML_LINK.sub(r"[\2](\1)", text)
    text = _LINK.sub(lambda match: f"]({_absolute(page, match[1])})", text)
    text = _HTML_TAG.sub("", text)
    text = _HEADING_ID.sub("", text)
    return _BLANK_LINES.sub("\n\n", text).strip()


async def async_fetch_release_notes(session: ClientSession, version: str) -> str | None:
    """Return the release notes of ``version`` as Markdown, or ``None``."""
    if (page := _docs_page(version)) is None:
        _LOGGER.debug("No release notes are published for TrueNAS %s", version)
        return None
    branch = page[0]
    url = _SOURCE_URL.format(branch=branch)
    try:
        async with session.get(url, timeout=_TIMEOUT) as response:
            response.raise_for_status()
            # A page that announces too much is not read. Without a length (chunked
            # transfer) only the check on the decoded text below applies.
            length = response.content_length
            if isinstance(length, int) and length > _MAX_LENGTH:
                _LOGGER.warning(
                    "TrueNAS release notes page %s is too large (%d bytes)",
                    url,
                    length,
                )
                return None
            markdown = await response.text()
    except (ClientError, TimeoutError, UnicodeDecodeError, LookupError) as err:
        _LOGGER.warning(
            "Could not fetch the TrueNAS %s release notes from %s: %s",
            version,
            url,
            scrub_exception(err) if str(err) else type(err).__name__,
        )
        return None
    if len(markdown) > _MAX_LENGTH:
        _LOGGER.warning(
            "TrueNAS release notes page %s is too large (%d characters)",
            url,
            len(markdown),
        )
        return None
    section = _find_section(markdown, version)
    notes = _to_markdown(section, _PAGE_URL.format(branch=branch)) if section else ""
    if not notes:
        _LOGGER.warning("No release notes for TrueNAS %s found in %s", version, url)
        return None
    return notes
