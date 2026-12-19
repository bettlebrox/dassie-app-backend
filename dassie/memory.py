"""Read and curate the memory graph, in the JSON shapes explore-react already uses.

Learned themes are Graphiti communities, or the most mentioned entities until
communities have been built. Curated themes are Entity nodes with the extra
label Theme and curated=true: a saved topic whose related pages and entities
are found by searching the graph for its title.
"""

from __future__ import annotations

from datetime import datetime

from graphiti_core.nodes import CommunityNode, EntityNode, EpisodicNode
from graphiti_core.search.search_config import SearchScope

from dassie.episodes import SOURCE_PREFIX

THEME_LABEL = "Theme"
CUSTOM = "custom"
COMMUNITY = "community"
ENTITY = "entity"
EPISODE = "episode"
DEFAULT_MAX = 25
GRAPH_MAX_ENTITIES = 40
GRAPH_MAX_ARTICLES = 30


# ---------------------------------------------------------------- shapes


def iso(value) -> str:
    if value is None:
        return ""
    if hasattr(value, "to_native"):
        value = value.to_native()
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def episode_url(source_description: str) -> str:
    if source_description.startswith(SOURCE_PREFIX):
        return source_description[len(SOURCE_PREFIX) :].strip()
    return ""


def page_text(content: str) -> str:
    """The page text without the Title/URL header episode_body() adds."""
    header, sep, body = content.partition("\n\n")
    return body if sep and header.startswith("Title:") else content


def theme_item(
    *,
    id: str,
    title: str,
    summary: str | None,
    created_at,
    updated_at,
    source: str,
    article_count: int = 0,
    score: float | None = None,
) -> dict:
    item = {
        "id": id,
        "title": title,
        "original_title": title,
        "summary": summary or None,
        "created_at": iso(created_at),
        "updated_at": iso(updated_at or created_at),
        "source": source,
        "recurrent_count": 0,
        "sporadic_count": 0,
        "article_count": article_count,
    }
    if score is not None:
        item["score"] = score
    return item


def node_theme(node: EntityNode | CommunityNode, article_count: int = 0, score=None) -> dict:
    if isinstance(node, CommunityNode):
        source = COMMUNITY
    elif THEME_LABEL in node.labels:
        source = CUSTOM
    else:
        source = ENTITY
    return theme_item(
        id=node.uuid,
        title=node.name,
        summary=node.summary,
        created_at=node.created_at,
        updated_at=None,
        source=source,
        article_count=article_count,
        score=score,
    )


def article_item(episode: EpisodicNode, score: float | None = None) -> dict:
    item = {
        "id": episode.uuid,
        "title": episode.name,
        "original_title": episode.name,
        "summary": None,
        "created_at": iso(episode.created_at),
        "updated_at": iso(episode.created_at),
        "source": EPISODE,
        "themes": [],
        "logged_at": iso(episode.valid_at),
        "text": page_text(episode.content),
        "url": episode_url(episode.source_description),
        "image": None,
    }
    if score is not None:
        item["score"] = score
    return item


def sort_themes(themes: list[dict], sort_field: str) -> list[dict]:
    if sort_field == "recently_browsed":
        return sorted(themes, key=lambda t: t.get("last_read", ""), reverse=True)
    return sorted(themes, key=lambda t: t["article_count"], reverse=True)


# ---------------------------------------------------------------- queries

COMMUNITY_THEMES = """
MATCH (c:Community {group_id: $gid})
OPTIONAL MATCH (c)-[:HAS_MEMBER]->(:Entity)<-[:MENTIONS]-(ep:Episodic)
RETURN c.uuid AS uuid, c.name AS name, c.summary AS summary, c.created_at AS created_at,
       count(DISTINCT ep) AS articles, max(ep.valid_at) AS last_read
"""

ENTITY_THEMES = """
MATCH (e:Entity {group_id: $gid})<-[:MENTIONS]-(ep:Episodic)
WHERE NOT e:Theme
WITH e, count(DISTINCT ep) AS articles, max(ep.valid_at) AS last_read
ORDER BY articles DESC LIMIT $limit
RETURN e.uuid AS uuid, e.name AS name, e.summary AS summary, e.created_at AS created_at,
       articles, last_read
"""

CURATED_THEMES = """
MATCH (t:Entity:Theme {group_id: $gid})
RETURN t.uuid AS uuid, t.name AS name, t.summary AS summary, t.created_at AS created_at,
       0 AS articles, null AS last_read
"""

FIND_THEME = """
MATCH (n {group_id: $gid})
WHERE (n:Entity OR n:Community) AND toLower(n.name) = toLower($name)
RETURN n.uuid AS uuid,
       CASE WHEN n:Theme THEN 0 WHEN n:Community THEN 1 ELSE 2 END AS rank,
       CASE WHEN n:Community THEN 'community' ELSE 'entity' END AS kind
ORDER BY rank LIMIT 1
"""

COMMUNITY_MEMBERS = """
MATCH (c:Community {uuid: $uuid})-[:HAS_MEMBER]->(e:Entity)
OPTIONAL MATCH (e)<-[:MENTIONS]-(ep:Episodic)
WITH e, count(ep) AS mentions ORDER BY mentions DESC LIMIT $limit
RETURN e.uuid AS uuid
"""

ENTITY_NEIGHBOURS = """
MATCH (e:Entity {uuid: $uuid})-[:RELATES_TO]-(n:Entity)
WITH DISTINCT n LIMIT $limit
RETURN n.uuid AS uuid
"""

EPISODES_MENTIONING = """
MATCH (ep:Episodic)-[:MENTIONS]->(e:Entity)
WHERE e.uuid IN $uuids
WITH ep, collect(DISTINCT e.uuid) AS mentioned
ORDER BY ep.valid_at DESC LIMIT $limit
RETURN ep.uuid AS uuid, mentioned
"""

FACTS_BETWEEN = """
MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)
WHERE a.uuid IN $uuids AND b.uuid IN $uuids AND r.invalid_at IS NULL AND r.expired_at IS NULL
RETURN r.uuid AS uuid, a.uuid AS source, b.uuid AS target, r.name AS name, r.fact AS fact
"""

RECENT_EPISODES = """
MATCH (ep:Episodic {group_id: $gid})
RETURN ep.uuid AS uuid ORDER BY ep.valid_at DESC LIMIT $limit
"""


class Memory:
    def __init__(self, graphiti, group_id: str):
        self.graphiti = graphiti
        self.group_id = group_id

    async def _query(self, cypher: str, **params) -> list:
        records, _, _ = await self.graphiti.driver.execute_query(cypher, params=params)
        return records

    async def _episodes(self, uuids: list[str]) -> list[EpisodicNode]:
        if not uuids:
            return []
        found = await self.graphiti.nodes.episode.get_by_uuids(uuids, self.group_id)
        by_uuid = {e.uuid: e for e in found}
        return [by_uuid[u] for u in uuids if u in by_uuid]

    async def _search(self, query: str, limit: int):
        return await self.graphiti.search(
            query,
            group_ids=[self.group_id],
            scope=[SearchScope.nodes, SearchScope.episodes, SearchScope.communities],
            limit=limit,
        )

    # -------------------------------------------------------- search

    async def search(self, query: str, limit: int = DEFAULT_MAX) -> dict:
        results = await self._search(query, limit)
        themes = [
            node_theme(c, score=s)
            for c, s in zip(results.communities, _scores(results.community_reranker_scores, results.communities))
        ] + [
            node_theme(n, score=s)
            for n, s in zip(results.nodes, _scores(results.node_reranker_scores, results.nodes))
        ]
        articles = [
            article_item(e, score=s)
            for e, s in zip(results.episodes, _scores(results.episode_reranker_scores, results.episodes))
        ]
        return {"themes": themes[:limit], "articles": articles}

    # -------------------------------------------------------- themes

    async def list_themes(
        self, source: str | None = None, sort_field: str = "count_association", limit: int = DEFAULT_MAX
    ) -> list[dict]:
        if source == CUSTOM:
            records = await self._query(CURATED_THEMES, gid=self.group_id)
            kind = CUSTOM
        else:
            records = await self._query(COMMUNITY_THEMES, gid=self.group_id)
            kind = COMMUNITY
            if not records:  # no communities built yet: the most mentioned entities stand in
                records = await self._query(ENTITY_THEMES, gid=self.group_id, limit=limit)
                kind = ENTITY
        themes = []
        for r in records:
            item = theme_item(
                id=r["uuid"],
                title=r["name"],
                summary=r["summary"],
                created_at=r["created_at"],
                updated_at=r["last_read"],
                source=kind,
                article_count=r["articles"],
            )
            item["last_read"] = iso(r["last_read"])
            themes.append(item)
        themes = sort_themes(themes, sort_field)[:limit]
        for item in themes:
            item.pop("last_read", None)
        return themes

    async def find_theme(self, title: str) -> EntityNode | CommunityNode | None:
        records = await self._query(FIND_THEME, gid=self.group_id, name=title)
        if not records:
            return None
        uuid, kind = records[0]["uuid"], records[0]["kind"]
        if kind == COMMUNITY:
            return await self.graphiti.nodes.community.get_by_uuid(uuid, self.group_id)
        return await self.graphiti.nodes.entity.get_by_uuid(uuid, self.group_id)

    async def _theme_entities(self, theme: EntityNode | CommunityNode, limit: int) -> list[str]:
        """Entity uuids that make up a theme."""
        if isinstance(theme, CommunityNode):
            records = await self._query(COMMUNITY_MEMBERS, uuid=theme.uuid, limit=limit)
            return [r["uuid"] for r in records]
        if THEME_LABEL in theme.labels:
            results = await self._search(theme.name, limit)
            return [n.uuid for n in results.nodes if n.uuid != theme.uuid]
        records = await self._query(ENTITY_NEIGHBOURS, uuid=theme.uuid, limit=limit - 1)
        return [theme.uuid, *(r["uuid"] for r in records)]

    async def get_theme(self, title: str, limit: int = DEFAULT_MAX) -> dict | None:
        theme = await self.find_theme(title)
        if theme is None:
            return None
        if isinstance(theme, EntityNode) and THEME_LABEL in theme.labels:
            results = await self._search(theme.name, limit)
            related = results.episodes
        else:
            entities = await self._theme_entities(theme, GRAPH_MAX_ENTITIES)
            records = await self._query(EPISODES_MENTIONING, uuids=entities, limit=limit)
            related = await self._episodes([r["uuid"] for r in records])
        detail = node_theme(theme, article_count=len(related))
        detail.update(related=[article_item(e) for e in related], recurrent=[], sporadic=[])
        return detail

    async def theme_graph(self, title: str) -> dict | None:
        """The theme's entities, the facts between them and the pages that mention them,
        as React Flow nodes and edges."""
        theme = await self.find_theme(title)
        if theme is None:
            return None
        entity_uuids = await self._theme_entities(theme, GRAPH_MAX_ENTITIES)
        if not entity_uuids:
            return {"nodes": [], "edges": []}
        entities = await self.graphiti.nodes.entity.get_by_uuids(entity_uuids, self.group_id)
        facts = await self._query(FACTS_BETWEEN, uuids=entity_uuids)
        mentions = await self._query(EPISODES_MENTIONING, uuids=entity_uuids, limit=GRAPH_MAX_ARTICLES)
        episodes = await self._episodes([r["uuid"] for r in mentions])
        return graph_payload(entities, facts, episodes, mentions)

    async def create_theme(self, title: str) -> dict:
        existing = await self.find_theme(title)
        if isinstance(existing, EntityNode) and THEME_LABEL in existing.labels:
            return node_theme(existing)
        node = EntityNode(
            name=title,
            group_id=self.group_id,
            labels=["Entity", THEME_LABEL],
            attributes={"curated": True},
        )
        await self.graphiti.nodes.entity.save(node)
        return node_theme(node)

    async def delete_theme(self, title: str) -> bool:
        """Delete a curated theme. Learned themes can't be deleted: they come from the pages."""
        theme = await self.find_theme(title)
        if not (isinstance(theme, EntityNode) and THEME_LABEL in theme.labels):
            return False
        await self.graphiti.nodes.entity.delete(theme)
        return True

    # -------------------------------------------------------- articles

    async def recent_articles(self, limit: int = DEFAULT_MAX) -> list[dict]:
        records = await self._query(RECENT_EPISODES, gid=self.group_id, limit=limit)
        return [article_item(e) for e in await self._episodes([r["uuid"] for r in records])]


def _scores(scores: list[float], items: list) -> list[float | None]:
    return scores if len(scores) == len(items) else [None] * len(items)


def graph_payload(entities: list[EntityNode], facts, episodes: list[EpisodicNode], mentions) -> dict:
    nodes = [
        {
            "id": e.uuid,
            "type": "entity",
            "position": {"x": 0, "y": 0},
            "data": {
                "~labels": [label for label in e.labels if label != "Entity"] or ["Entity"],
                "~properties": {"name": e.name, "summary": e.summary},
            },
        }
        for e in entities
    ]
    present = {e.uuid for e in entities}
    edges = [
        {
            "id": f["uuid"],
            "source": f["source"],
            "target": f["target"],
            "type": "related",
            "data": {"name": f["name"], "fact": f["fact"]},
        }
        for f in facts
        if f["source"] in present and f["target"] in present
    ]
    mentioned = {r["uuid"]: r["mentioned"] for r in mentions}
    for ep in episodes:
        nodes.append(
            {
                "id": ep.uuid,
                "type": "article",
                "position": {"x": 0, "y": 0},
                "data": {
                    "~labels": ["Article"],
                    "~properties": {
                        "title": ep.name,
                        "url": episode_url(ep.source_description),
                        "created_at": iso(ep.valid_at),
                    },
                },
            }
        )
        for entity_uuid in mentioned.get(ep.uuid, []):
            if entity_uuid in present:
                edges.append(
                    {
                        "id": f"{ep.uuid}-{entity_uuid}",
                        "source": ep.uuid,
                        "target": entity_uuid,
                        "type": "source",
                    }
                )
    return {"nodes": nodes, "edges": edges}
