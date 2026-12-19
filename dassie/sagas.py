"""Keep a tab's browsing session in one saga across hourly ingest runs.

Each run only sees the pages captured since the last one, so a session that spans
the hour would otherwise be split into two sagas. The tracker remembers, per tab,
the saga it last wrote to, when that page was read and the episode it became. A
session that starts within SESSION_GAP of that page continues the saga.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from dassie.navlogs import SESSION_GAP, Session


@dataclass
class TabState:
    saga: str
    last_read_at: datetime
    last_episode_uuid: str | None


class SagaTracker:
    def __init__(self, tabs: dict[str, TabState] | None = None, gap: timedelta = SESSION_GAP):
        self.tabs: dict[str, TabState] = dict(tabs or {})
        self.gap = gap
        self.changed: set[str] = set()

    def start(self, session: Session) -> tuple[str, str | None]:
        """The saga for a session and the episode its first page follows."""
        state = self.tabs.get(session.tab_id)
        if state is not None and timedelta(0) <= session.started_at - state.last_read_at <= self.gap:
            return state.saga, state.last_episode_uuid
        return session.name, None

    def record(self, tab_id: str, saga: str, read_at: datetime, episode_uuid: str) -> None:
        self.tabs[tab_id] = TabState(saga, read_at, episode_uuid)
        self.changed.add(tab_id)
