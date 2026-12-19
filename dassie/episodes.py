"""Add one page to the memory graph. Shared by the trial and the ingest Lambda."""

from __future__ import annotations

from graphiti_core.nodes import EpisodeType

from dassie.entity_types import ENTITY_TYPES, EXTRACTION_INSTRUCTIONS
from dassie.navlogs import Page, episode_body

MAX_EPISODE_NAME = 200
# The read API takes the page URL back out of the episode's source description.
SOURCE_PREFIX = "web page read in the browser: "


async def add_page(
    graphiti,
    page: Page,
    *,
    saga: str,
    previous_episode_uuid: str | None,
    group_id: str,
):
    """Add a page as an episode in its saga. Returns Graphiti's AddEpisodeResults."""
    return await graphiti.add_episode(
        name=page.title[:MAX_EPISODE_NAME],
        episode_body=episode_body(page),
        source=EpisodeType.text,
        source_description=f"{SOURCE_PREFIX}{page.url}",
        reference_time=page.captured_at,
        entity_types=ENTITY_TYPES,
        custom_extraction_instructions=EXTRACTION_INSTRUCTIONS,
        saga=saga,
        saga_previous_episode_uuid=previous_episode_uuid,
        group_id=group_id,
    )
