"""The hourly ingest: move pages from the DynamoDB buffer into the memory graph.

Pages are added one at a time, in session order, until the time budget runs out;
the rest wait for the next run. A page is deleted from the buffer once it is in the
graph. A page that fails is retried on later runs, up to MAX_ATTEMPTS, then dropped,
so one bad page can't burn model calls every hour for a month.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from dassie.episodes import add_page
from dassie.navlogs import build_sessions, to_page
from dassie.store import NavlogStore

MAX_ATTEMPTS = 3

log = logging.getLogger(__name__)


@dataclass
class IngestSummary:
    pages_added: int = 0
    pages_failed: int = 0
    pages_dropped: int = 0
    pages_left: int = 0
    navlogs_skipped: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    errors: list[str] = field(default_factory=list)


async def run_ingest(
    graphiti,
    store: NavlogStore,
    group_id: str,
    time_left: Callable[[], float],
    min_seconds_left: float = 180,
) -> IngestSummary:
    """Ingest buffered pages while time_left() stays above min_seconds_left."""
    summary = IngestSummary()
    navlogs = store.content_navlogs()

    # Navlogs that will never become memories: too short, login pages, no URL.
    skipped = [n["id"] for n in navlogs if to_page(n) is None]
    store.delete(skipped)
    summary.navlogs_skipped = len(skipped)

    sessions = build_sessions(navlogs)
    tracker = store.load_tabs()
    usage_before = graphiti.token_tracker.get_total_usage()
    total = sum(len(s.pages) for s in sessions)
    done = 0
    started = time.monotonic()
    try:
        for session in sessions:
            saga, previous = tracker.start(session)
            for page in session.pages:
                if time_left() < min_seconds_left:
                    summary.pages_left = total - done
                    log.info("time budget used; %d pages left for the next run", summary.pages_left)
                    return summary
                done += 1
                try:
                    result = await add_page(
                        graphiti, page, saga=saga, previous_episode_uuid=previous, group_id=group_id
                    )
                except Exception as error:  # retried next run, up to MAX_ATTEMPTS
                    log.exception("failed to ingest %s", page.url)
                    summary.pages_failed += 1
                    summary.errors.append(f"{page.url}: {type(error).__name__}: {error}"[:300])
                    if store.record_failure(page.id) >= MAX_ATTEMPTS:
                        store.delete([page.id, *page.merged_ids])
                        summary.pages_dropped += 1
                    continue
                previous = result.episode.uuid
                tracker.record(page.tab_id, saga, page.captured_at, previous)
                store.delete([page.id, *page.merged_ids])
                summary.pages_added += 1
    finally:
        store.save_tabs(tracker)
        usage_after = graphiti.token_tracker.get_total_usage()
        summary.input_tokens = usage_after.input_tokens - usage_before.input_tokens
        summary.output_tokens = usage_after.output_tokens - usage_before.output_tokens
        log.info(
            "ingest: %d added, %d failed, %d left, %.0fs",
            summary.pages_added,
            summary.pages_failed,
            summary.pages_left,
            time.monotonic() - started,
        )
    return summary
