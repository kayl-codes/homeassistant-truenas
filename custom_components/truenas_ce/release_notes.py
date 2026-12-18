"""TrueNAS system release notes, read from the official documentation sources.

``update.status`` carries no release notes, so they are taken from the
Markdown behind https://www.truenas.com/docs, one branch per release line.
"""

from __future__ import annotations

import re
from logging import getLogger
from urllib.parse import urljoin

from aiohttp import ClientError, ClientSession, ClientTimeout

from .api import SECRET_SCRUB_FILTER

_LOGGER = getLogger(__name__)
_LOGGER.addFilter(SECRET_SCRUB_FILTER)

_SOURCE_URL = (
    "https://raw.githubusercontent.com/truenas/documentation/{branch}"
    "/content/GettingStarted/VersionNotes.md"
)
_PAGE_URL = "https://www.truenas.com/docs/scale/{branch}/gettingstarted/versionnotes/"
_TIMEOUT = ClientTimeout(total=10)

# "27.0.1", "25.10.3.1", "27-RC.1"; anything else (nightlies) has no notes.
_VERSION = re.compile(r"(\d{2})(?:\.(\d{1,2}))?(?:\.\d+)*(?:-(?:BETA|RC)(?:\.\d+)?)?")
# From this major version on, a documentation branch is named after it alone.
_FIRST_ANNUAL_MAJOR = 26
# Older release lines have no such page.
_FIRST_DOCUMENTED = (25, 10)

_DIV_TAG = re.compile(r"<(/?)div\b[^>]*>")
_EXPAND_TAG = re.compile(r"\{\{<\s*(/?)expand\b.*?>\}\}")
_NESTED_NOTES = re.compile(r'\{\{<\s*expand\s+"[^"]*Notable Changes"[^>]*>\}\}')

_HIDDEN = re.compile(r"<!--.*?-->|<script\b.*?</script>", re.DOTALL)
_SHORTCODE_LINK = re.compile(r"\[([^\]]*)\]\(\s*\{\{.*?\}\}\s*\)")
_SHORTCODE = re.compile(r"\{\{[<%].*?[%>]\}\}", re.DOTALL)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_HTML_LINK = re.compile(r'<a\s[^>]*?href="([^"]*)"[^>]*>(.*?)</a>', re.DOTALL)
_RELATIVE_LINK = re.compile(r"\]\(([#/][^)\s]*)\)")
# Only known tags: placeholders such as `<dataset>` in code must survive.
_HTML_TAG = re.compile(
    r"</?(?:a|b|br|code|div|em|i|img|kbd|li|ol|p|span|strong|sub|sup|u|ul)"
    r"(?:\s[^>]*)?/?>"
)
_HEADING_ID = re.compile(r"[ \t]*\{#[\w-]+\}")
_BLANK_LINES = re.compile(r"\n{3,}")


def _docs_branch(version: str) -> str | None:
    """Return the documentation branch for ``version``, if it has one."""
    if not (match := _VERSION.fullmatch(version)):
        return None
    major, minor = int(match[1]), int(match[2] or 0)
    if major >= _FIRST_ANNUAL_MAJOR:
        return str(major)
    if (major, minor) < _FIRST_DOCUMENTED:
        return None
    return f"{major}.{match[2]}"


def release_notes_url(version: str) -> str | None:
    """Return the documentation page showing the notes of ``version``."""
    if (branch := _docs_branch(version)) is None:
        return None
    return f"{_PAGE_URL.format(branch=branch)}#{version}"


def _block(text: str, start: int, tag: re.Pattern[str]) -> tuple[str, int] | None:
    """Return the content of the block opened just before ``start`` and its end.

    ``tag`` matches both the opening and the closing tag, with the slash of the
    latter as its first group. ``None`` if the block is never closed.
    """
    depth = 1
    for match in tag.finditer(text, start):
        depth += -1 if match[1] else 1
        if not depth:
            return text[start : match.start()], match.end()
    return None


def _drop_nested_notes(section: str) -> str:
    """Remove the collapsed notes of other releases nested in ``section``."""
    while opener := _NESTED_NOTES.search(section):
        if (block := _block(section, opener.end(), _EXPAND_TAG)) is None:
            break
        section = section[: opener.start()] + section[block[1] :]
    return section


def _find_section(markdown: str, version: str) -> str | None:
    """Return the notes of ``version``: its own tab, or a collapsed block."""
    escaped = re.escape(version)
    for pattern, tag in (
        (rf'<div\s+data-tab-id="{escaped}"[^>]*>', _DIV_TAG),
        (rf'\{{\{{<\s*expand\s+"{escaped} Notable Changes"[^>]*>\}}\}}', _EXPAND_TAG),
    ):
        if (opener := re.search(pattern, markdown)) and (
            block := _block(markdown, opener.end(), tag)
        ):
            return _drop_nested_notes(block[0])
    return None


def _to_markdown(section: str, page: str) -> str:
    """Strip the site generator's markup and make relative links absolute."""
    text = _HIDDEN.sub("", section)
    text = _SHORTCODE_LINK.sub(r"\1", text)
    text = _SHORTCODE.sub("", text)
    text = _IMAGE.sub("", text)
    text = _HTML_LINK.sub(
        lambda match: f"[{match[2]}]({urljoin(page, match[1])})", text
    )
    text = _RELATIVE_LINK.sub(lambda match: f"]({urljoin(page, match[1])})", text)
    text = _HTML_TAG.sub("", text)
    text = _HEADING_ID.sub("", text)
    return _BLANK_LINES.sub("\n\n", text).strip()


async def async_fetch_release_notes(session: ClientSession, version: str) -> str | None:
    """Return the release notes of ``version`` as Markdown, or ``None``."""
    if (branch := _docs_branch(version)) is None:
        _LOGGER.debug("No release notes are published for TrueNAS %s", version)
        return None
    url = _SOURCE_URL.format(branch=branch)
    try:
        async with session.get(url, timeout=_TIMEOUT) as response:
            response.raise_for_status()
            markdown = await response.text()
    except (ClientError, TimeoutError, UnicodeDecodeError) as err:
        _LOGGER.warning(
            "Could not fetch the TrueNAS %s release notes from %s: %s",
            version,
            url,
            err or type(err).__name__,
        )
        return None
    section = _find_section(markdown, version)
    notes = _to_markdown(section, _PAGE_URL.format(branch=branch)) if section else ""
    if not notes:
        _LOGGER.warning("No release notes for TrueNAS %s found in %s", version, url)
        return None
    return notes
