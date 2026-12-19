"""Turn captured navlogs into ordered browsing sessions of pages, ready to ingest.

Pure functions with no I/O apart from load_jsonl, so the filtering and grouping
rules can be unit tested without a database or an LLM.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

MIN_TEXT_CHARS = 1000  # same floor the 2024 pipeline used before calling the LLM
MIN_SEARCH_TEXT_CHARS = 100  # a results page is short but still says what I was looking for
MAX_TEXT_CHARS = 5000  # the extension already truncates body_text to this
SESSION_GAP = timedelta(minutes=30)
SEARCH_TITLE_SUFFIX = "- Google Search"

NOISE_HOSTS = {
    "accounts.google.com",
    "mail.google.com",
    "calendar.google.com",
    "localhost",
    "127.0.0.1",
}
NOISE_PATH_MARKERS = ("/login", "/signin", "/sign-in", "/logout", "/oauth", "/auth/")


@dataclass(frozen=True)
class Page:
    id: str
    url: str
    title: str
    text: str
    tab_id: str
    captured_at: datetime
    search_terms: str | None = None
    # Ids of repeat visits to the same URL in the session, merged into this page
    merged_ids: tuple[str, ...] = ()

    @property
    def is_search(self) -> bool:
        return self.search_terms is not None


@dataclass
class Session:
    tab_id: str
    pages: list[Page] = field(default_factory=list)

    @property
    def started_at(self) -> datetime:
        return self.pages[0].captured_at

    @property
    def name(self) -> str:
        return f"tab-{self.tab_id}-{self.started_at:%Y%m%dT%H%M}"


def load_jsonl(path: str | Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def captured_at(navlog: dict) -> datetime | None:
    """When the page was read: the extension's millisecond timestamp, else created_at."""
    ts = navlog.get("timestamp")
    if ts not in (None, ""):
        try:
            return datetime.fromtimestamp(float(ts) / 1000, tz=UTC)
        except (TypeError, ValueError):
            pass
    created = navlog.get("created_at")
    if created:
        try:
            parsed = datetime.fromisoformat(created)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def search_terms(title: str) -> str | None:
    if title.endswith(SEARCH_TITLE_SUFFIX):
        terms = title[: -len(SEARCH_TITLE_SUFFIX)].strip()
        return terms or None
    return None


def is_noise_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return True
    host = (parsed.hostname or "").lower()
    if host in NOISE_HOSTS:
        return True
    path = parsed.path.lower()
    return any(marker in path for marker in NOISE_PATH_MARKERS)


def to_page(navlog: dict) -> Page | None:
    """A content navlog as a Page, or None when it should not become a memory."""
    if navlog.get("type") != "content":
        return None
    url = navlog.get("url") or ""
    if not url or is_noise_url(url):
        return None
    when = captured_at(navlog)
    if when is None:
        return None
    title = (navlog.get("title") or "").strip()
    text = (navlog.get("body_text") or "").strip()
    terms = search_terms(title)
    min_chars = MIN_SEARCH_TEXT_CHARS if terms else MIN_TEXT_CHARS
    if len(text) < min_chars:
        return None
    return Page(
        id=str(navlog.get("id") or f"{navlog.get('tabId')}-{navlog.get('timestamp')}"),
        url=url,
        title=title or url,
        text=text[:MAX_TEXT_CHARS],
        tab_id=str(navlog.get("tabId") or "unknown"),
        captured_at=when,
        search_terms=terms,
    )


def build_sessions(navlogs: list[dict], gap: timedelta = SESSION_GAP) -> list[Session]:
    """Group pages by tab, split a tab's pages where there is a long gap, and order
    sessions by start time. Within a session a URL is kept once, with its longest
    text, at its first position."""
    by_tab: dict[str, list[Page]] = {}
    for navlog in navlogs:
        page = to_page(navlog)
        if page is not None:
            by_tab.setdefault(page.tab_id, []).append(page)

    sessions: list[Session] = []
    for tab_id, pages in by_tab.items():
        pages.sort(key=lambda p: p.captured_at)
        current: Session | None = None
        for page in pages:
            if current is None or page.captured_at - current.pages[-1].captured_at > gap:
                current = Session(tab_id=tab_id)
                sessions.append(current)
            current.pages.append(page)

    for session in sessions:
        session.pages = _dedupe_urls(session.pages)
    sessions.sort(key=lambda s: s.started_at)
    return sessions


def _dedupe_urls(pages: list[Page]) -> list[Page]:
    first_index: dict[str, int] = {}
    kept: list[Page] = []
    for page in pages:
        if page.url in first_index:
            i = first_index[page.url]
            earlier = kept[i]
            if len(page.text) > len(earlier.text):
                kept[i] = Page(
                    id=page.id,
                    url=page.url,
                    title=page.title,
                    text=page.text,
                    tab_id=page.tab_id,
                    captured_at=earlier.captured_at,
                    search_terms=page.search_terms,
                    merged_ids=(*earlier.merged_ids, earlier.id),
                )
            else:
                kept[i] = replace(earlier, merged_ids=(*earlier.merged_ids, page.id))
            continue
        first_index[page.url] = len(kept)
        kept.append(page)
    return kept


def episode_body(page: Page) -> str:
    """The text Graphiti reads for one page."""
    header = f"Title: {page.title}\nURL: {page.url}\n"
    if page.is_search:
        header += f"Searched the web for: {page.search_terms}\n"
    return f"{header}\n{page.text}"
