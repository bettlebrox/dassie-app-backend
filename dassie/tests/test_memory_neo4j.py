"""The read API against a real Neo4j, seeded by hand (no model calls).

Runs when NEO4J_TEST_URI is set, for example with a local container:

    docker run -d -p 7687:7687 -e NEO4J_AUTH=neo4j/testpassword neo4j:5-community
    NEO4J_TEST_URI=neo4j://localhost:7687 NEO4J_TEST_PASSWORD=testpassword pytest dassie/tests
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("NEO4J_TEST_URI"), reason="NEO4J_TEST_URI not set")

GROUP = "dassie-test"
DIM = 1024


def fake_vector(text: str) -> list[float]:
    """Deterministic bag-of-words vector, so similar texts are near each other."""
    vector = [0.0] * DIM
    for word in text.lower().split():
        vector[int(hashlib.sha1(word.encode()).hexdigest(), 16) % DIM] += 1.0
    norm = sum(v * v for v in vector) ** 0.5 or 1.0
    return [v / norm for v in vector]


def make_graphiti():
    from graphiti_core import Graphiti
    from graphiti_core.driver.neo4j_driver import Neo4jDriver
    from graphiti_core.embedder.client import EmbedderClient
    from graphiti_core.llm_client import LLMConfig, LLMRuntime, LLMTransport
    from graphiti_core.llm_client.anthropic_client import AnthropicClient

    from dassie.bedrock import PassthroughReranker

    class FakeEmbedder(EmbedderClient):
        async def create(self, input_data):
            text = input_data if isinstance(input_data, str) else input_data[0]
            return fake_vector(text)

        async def create_batch(self, input_data_list):
            return [fake_vector(t) for t in input_data_list]

    client = AnthropicClient(config=LLMConfig(api_key="unused", model="unused"))
    return Graphiti(
        graph_driver=Neo4jDriver(
            os.environ["NEO4J_TEST_URI"], "neo4j", os.environ.get("NEO4J_TEST_PASSWORD", "testpassword")
        ),
        llm_runtime=LLMRuntime(model=LLMTransport(client).model("unused")),
        embedder=FakeEmbedder(),
        cross_encoder=PassthroughReranker(),
    )


async def seed(graphiti) -> dict:
    from graphiti_core.edges import CommunityEdge, EntityEdge, EpisodicEdge
    from graphiti_core.nodes import CommunityNode, EntityNode, EpisodeType, EpisodicNode

    await graphiti.build_indices_and_constraints()
    await graphiti.driver.execute_query("MATCH (n {group_id: $g}) DETACH DELETE n", params={"g": GROUP})
    now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    def episode(name, url, text, minutes):
        return EpisodicNode(
            name=name,
            group_id=GROUP,
            source=EpisodeType.text,
            source_description=f"web page read in the browser: {url}",
            content=f"Title: {name}\nURL: {url}\n\n{text}",
            valid_at=now + timedelta(minutes=minutes),
            created_at=now,
        )

    eps = [
        episode("Neo4j vector indexes", "https://neo4j.com/vector", "Neo4j adds vector indexes for graph search", 0),
        episode(
            "Graphiti temporal graphs",
            "https://example.com/graphiti",
            "Graphiti builds temporal knowledge graphs on Neo4j",
            5,
        ),
        episode("Sourdough starter", "https://example.com/bread", "Feeding a sourdough starter with rye flour", 60),
    ]
    for e in eps:
        await graphiti.nodes.episode.save(e)

    def entity(name, label, summary):
        return EntityNode(name=name, group_id=GROUP, labels=["Entity", label], summary=summary, created_at=now)

    neo4j = entity("Neo4j", "Product", "A graph database")
    graphiti_node = entity("Graphiti", "Product", "A temporal knowledge graph library")
    vectors = entity("vector search", "Concept", "Search by embedding similarity")
    sourdough = entity("sourdough", "Topic", "Bread leavened with a starter")
    for n in (neo4j, graphiti_node, vectors, sourdough):
        await graphiti.nodes.entity.save(n)

    for ep, ents in ((eps[0], [neo4j, vectors]), (eps[1], [graphiti_node, neo4j]), (eps[2], [sourdough])):
        for ent in ents:
            await graphiti.edges.episodic.save(
                EpisodicEdge(group_id=GROUP, source_node_uuid=ep.uuid, target_node_uuid=ent.uuid, created_at=now)
            )
    facts = [
        (graphiti_node, neo4j, "RUNS_ON", "Graphiti runs on Neo4j", [eps[1].uuid]),
        (neo4j, vectors, "SUPPORTS", "Neo4j supports vector search", [eps[0].uuid]),
    ]
    for a, b, name, fact, episodes in facts:
        await graphiti.edges.entity.save(
            EntityEdge(
                group_id=GROUP, source_node_uuid=a.uuid, target_node_uuid=b.uuid, name=name,
                fact=fact, episodes=episodes, created_at=now, valid_at=now,
            )
        )
    community = CommunityNode(name="graph databases", group_id=GROUP, summary="Graph stores and search", created_at=now)
    await graphiti.nodes.community.save(community)
    for member in (neo4j, graphiti_node, vectors):
        await graphiti.edges.community.save(
            CommunityEdge(group_id=GROUP, source_node_uuid=community.uuid, target_node_uuid=member.uuid, created_at=now)
        )
    return {"episodes": eps, "neo4j": neo4j, "community": community}


@pytest.fixture(scope="module")
def world():
    async def setup():
        graphiti = make_graphiti()
        data = await seed(graphiti)
        return graphiti, data

    loop = asyncio.new_event_loop()
    graphiti, data = loop.run_until_complete(setup())
    yield loop, graphiti, data
    loop.run_until_complete(graphiti.close())
    loop.close()


def run(world, coro_fn):
    loop, graphiti, data = world
    from dassie.memory import Memory

    return loop.run_until_complete(coro_fn(Memory(graphiti, GROUP), data))


def test_list_themes_from_communities(world):
    themes = run(world, lambda m, d: m.list_themes())
    assert [t["title"] for t in themes] == ["graph databases"]
    assert themes[0]["source"] == "community"
    assert themes[0]["article_count"] == 2


def test_theme_detail_lists_pages_newest_first(world):
    detail = run(world, lambda m, d: m.get_theme("Graph Databases"))
    assert [a["title"] for a in detail["related"]] == ["Graphiti temporal graphs", "Neo4j vector indexes"]
    first = detail["related"][0]
    assert first["url"] == "https://example.com/graphiti"
    assert first["text"] == "Graphiti builds temporal knowledge graphs on Neo4j"
    assert detail["recurrent"] == [] and detail["sporadic"] == []


def test_entity_theme_and_graph(world):
    graph = run(world, lambda m, d: m.theme_graph("graph databases"))
    kinds = sorted(n["type"] for n in graph["nodes"])
    assert kinds.count("entity") == 3 and kinds.count("article") == 2
    related = [e for e in graph["edges"] if e["type"] == "related"]
    assert sorted(e["data"]["fact"] for e in related) == ["Graphiti runs on Neo4j", "Neo4j supports vector search"]
    assert sum(1 for e in graph["edges"] if e["type"] == "source") == 4

    detail = run(world, lambda m, d: m.get_theme("neo4j"))
    assert detail["source"] == "entity"
    assert len(detail["related"]) == 2


def test_unknown_theme(world):
    assert run(world, lambda m, d: m.get_theme("nothing like this")) is None
    assert run(world, lambda m, d: m.theme_graph("nothing like this")) is None


def test_recent_articles(world):
    articles = run(world, lambda m, d: m.recent_articles(limit=2))
    assert [a["title"] for a in articles] == ["Sourdough starter", "Graphiti temporal graphs"]
    assert articles[0]["logged_at"].startswith("2026-12-01T10:00")


def test_search_finds_pages_and_themes(world):
    result = run(world, lambda m, d: m.search("sourdough starter"))
    assert result["articles"][0]["title"] == "Sourdough starter"
    assert "sourdough" in [t["title"] for t in result["themes"]]


def test_curated_theme_lifecycle(world):
    created = run(world, lambda m, d: m.create_theme("Vector search"))
    assert created["source"] == "custom"
    again = run(world, lambda m, d: m.create_theme("vector search"))
    assert again["id"] == created["id"]
    assert [t["title"] for t in run(world, lambda m, d: m.list_themes(source="custom"))] == ["Vector search"]
    detail = run(world, lambda m, d: m.get_theme("vector search"))
    assert detail["source"] == "custom"
    assert run(world, lambda m, d: m.delete_theme("neo4j")) is False  # learned: can't delete
    assert run(world, lambda m, d: m.delete_theme("Vector search")) is True
    assert run(world, lambda m, d: m.list_themes(source="custom")) == []


def test_http_handlers_end_to_end(world, monkeypatch):
    import json

    from dassie import handlers

    loop, graphiti, _ = world
    monkeypatch.setattr(handlers, "_graphiti", graphiti)
    monkeypatch.setattr(handlers, "_loop", loop)
    monkeypatch.setenv("GROUP_ID", GROUP)

    def call(handler, path=None, query=None, body=None):
        event = {"pathParameters": path, "queryStringParameters": query, "body": body}
        response = handler(event, None)
        return response["statusCode"], json.loads(response["body"])

    status, themes = call(handlers.get_themes, query={"max": "5"})
    assert status == 200 and themes[0]["title"] == "graph databases"
    status, detail = call(handlers.get_themes, path={"title": "graph%20databases"})
    assert status == 200 and len(detail["related"]) == 2
    assert call(handlers.get_themes, path={"title": "nope"})[0] == 404
    status, graph = call(handlers.get_theme_graph, path={"title": "graph+databases"})
    assert status == 200 and graph["nodes"]
    status, result = call(handlers.search, path={"query": "sourdough"})
    assert status == 200 and result["articles"]
    assert call(handlers.search, path={"query": ""})[0] == 400
    status, created = call(handlers.add_theme, body=json.dumps({"title": "Bread"}))
    assert status == 201 and created["title"] == "Bread"
    assert call(handlers.add_theme, body="{}")[0] == 400
    assert call(handlers.del_theme, path={"title": "Bread"})[0] == 200
    assert call(handlers.del_theme, path={"title": "Bread"})[0] == 404
    status, articles = call(handlers.get_articles, query={"max": "1"})
    assert status == 200 and len(articles) == 1
