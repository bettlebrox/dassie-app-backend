from datetime import UTC, datetime, timedelta

import pytest
from report import project_capacity, summarise_metrics

from dassie.navlogs import (
    MIN_TEXT_CHARS,
    build_sessions,
    captured_at,
    episode_body,
    is_noise_url,
    search_terms,
    to_page,
)

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
LONG = "x" * MIN_TEXT_CHARS


def navlog(url="https://example.com/a", tab="1", minutes=0, text=LONG, title="A page", kind="content", **extra):
    ts = (T0 + timedelta(minutes=minutes)).timestamp() * 1000
    return {"id": f"{tab}-{url}-{minutes}", "type": kind, "url": url, "tabId": tab,
            "timestamp": str(int(ts)), "title": title, "body_text": text, **extra}


def test_captured_at_prefers_extension_timestamp():
    assert captured_at(navlog(minutes=5)) == T0 + timedelta(minutes=5)


def test_captured_at_falls_back_to_naive_created_at_as_utc():
    assert captured_at({"created_at": "2026-12-01T09:00:00.123456"}) == T0.replace(microsecond=123456)


def test_captured_at_none_when_missing_or_bad():
    assert captured_at({}) is None
    assert captured_at({"timestamp": "abc", "created_at": "nope"}) is None


def test_search_terms():
    assert search_terms("graph databases - Google Search") == "graph databases"
    assert search_terms("Graph databases") is None
    assert search_terms(" - Google Search") is None


@pytest.mark.parametrize("url", [
    "https://accounts.google.com/x", "http://localhost:5174/", "chrome-extension://abc/p.html",
    "https://example.com/login?next=/", "about:blank",
])
def test_noise_urls(url):
    assert is_noise_url(url)


def test_ordinary_url_is_not_noise():
    assert not is_noise_url("https://neo4j.com/docs/aura/")


def test_to_page_filters():
    assert to_page(navlog()) is not None
    assert to_page(navlog(kind="navigation")) is None
    assert to_page(navlog(text="short")) is None
    assert to_page(navlog(url="https://mail.google.com/")) is None
    assert to_page(navlog(url="")) is None


def test_search_page_has_lower_text_floor():
    page = to_page(navlog(title="sourdough starter - Google Search", text="y" * 150))
    assert page is not None and page.search_terms == "sourdough starter"


def test_text_is_truncated():
    assert len(to_page(navlog(text="z" * 9000)).text) == 5000


def test_sessions_split_by_tab_and_gap_and_ordered():
    logs = [
        navlog("https://b.com/1", tab="2", minutes=10),
        navlog("https://a.com/1", tab="1", minutes=0),
        navlog("https://a.com/2", tab="1", minutes=20),
        navlog("https://a.com/3", tab="1", minutes=20 + 31),  # gap > 30 min: new session
    ]
    sessions = build_sessions(logs)
    assert [(s.tab_id, [p.url for p in s.pages]) for s in sessions] == [
        ("1", ["https://a.com/1", "https://a.com/2"]),
        ("2", ["https://b.com/1"]),
        ("1", ["https://a.com/3"]),
    ]
    assert sessions[0].name == "tab-1-20261201T0900"


def test_repeat_url_in_session_keeps_first_position_and_longest_text():
    logs = [
        navlog("https://a.com/1", minutes=0, text=LONG),
        navlog("https://a.com/2", minutes=1),
        navlog("https://a.com/1", minutes=2, text=LONG + "more"),
    ]
    (session,) = build_sessions(logs)
    assert [p.url for p in session.pages] == ["https://a.com/1", "https://a.com/2"]
    assert session.pages[0].text.endswith("more")
    assert session.pages[0].captured_at == T0


def test_episode_body_mentions_search_terms():
    page = to_page(navlog(title="knowledge graphs - Google Search", text="y" * 200))
    body = episode_body(page)
    assert "URL: https://example.com/a" in body
    assert "Searched the web for: knowledge graphs" in body


def test_summarise_metrics_and_cost():
    rows = [
        {"captured_at": T0.isoformat(), "input_tokens": "1000", "output_tokens": "200", "seconds": "10", "error": ""},
        {"captured_at": (T0 + timedelta(days=2)).isoformat(), "input_tokens": "3000", "output_tokens": "600",
         "seconds": "20", "error": ""},
        {"captured_at": T0.isoformat(), "input_tokens": "0", "output_tokens": "0", "seconds": "1", "error": "boom"},
    ]
    s = summarise_metrics(rows, input_price=1.0, output_price=10.0)
    assert s["pages_ingested"] == 2 and s["pages_failed"] == 1
    assert s["browsing_days_covered"] == 2.0 and s["pages_per_day"] == 1.0
    assert s["llm_cost"] == pytest.approx(4000 / 1e6 + 800 / 1e6 * 10)
    assert s["llm_cost_per_30_days"] == pytest.approx(round(s["llm_cost"] / 2 * 30, 2))


def test_project_capacity_uses_tighter_limit():
    p = project_capacity(nodes=1000, relationships=4000, days=10)
    # nodes: 199,000 left at 100/day = 1990 days; relationships: 396,000 at 400/day = 990 days
    assert p["days_until_aura_free_full"] == 990


class FakeBody:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        import json

        return json.dumps(self.payload).encode()


class FakeBedrockRuntime:
    def __init__(self):
        self.calls = []

    def invoke_model(self, **kwargs):
        import json

        self.calls.append(kwargs)
        text = json.loads(kwargs["body"])["inputText"]
        return {"body": FakeBody({"embedding": [float(len(text))]})}


def test_titan_embedder_request_and_batch_order():
    import asyncio
    import json

    from dassie.bedrock import BedrockTitanEmbedder

    fake = FakeBedrockRuntime()
    embedder = BedrockTitanEmbedder("eu-west-1", client=fake)
    assert asyncio.run(embedder.create("abc")) == [3.0]
    assert asyncio.run(embedder.create(["abcd"])) == [4.0]
    assert asyncio.run(embedder.create_batch(["a", "bb", "ccc"])) == [[1.0], [2.0], [3.0]]
    body = json.loads(fake.calls[0]["body"])
    assert body == {"inputText": "abc", "dimensions": 1024, "normalize": True}
    assert fake.calls[0]["modelId"] == "amazon.titan-embed-text-v2:0"


def test_passthrough_reranker_keeps_order():
    import asyncio

    from dassie.bedrock import PassthroughReranker

    ranked = asyncio.run(PassthroughReranker().rank("q", ["a", "b"]))
    assert [p for p, _ in ranked] == ["a", "b"]
    assert ranked[0][1] > ranked[1][1]


def test_build_graphiti_bedrock_needs_no_api_keys(monkeypatch):
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "LLM_PROVIDER", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEO4J_URI", "neo4j://localhost:7687")
    monkeypatch.setenv("NEO4J_PASSWORD", "x")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "dummy")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "dummy")

    from dassie.bedrock import BedrockTitanEmbedder, PassthroughReranker
    from dassie.graph import build_graphiti

    graphiti = build_graphiti()
    assert isinstance(graphiti.embedder, BedrockTitanEmbedder)
    assert isinstance(graphiti.cross_encoder, PassthroughReranker)
    assert graphiti.llm_client.model == "eu.anthropic.claude-haiku-4-5-20251001-v1:0"
    assert type(graphiti.llm_client.client).__name__ == "AsyncAnthropicBedrock"


def test_compare_finds_exact_and_near_duplicates():
    from compare import (
        exact_duplicates,
        near_duplicates,
        normalise,
        parse_prices,
        repeated_facts,
    )

    assert normalise("The Neo4j.") == "neo4j"
    assert exact_duplicates(["Neo4j", "neo4j", "The Neo4j", "Zep"]) == [["Neo4j", "neo4j", "The Neo4j"]]
    pairs = near_duplicates([("Graphiti", [1.0, 0.0]), ("Graphiti framework", [0.99, 0.05]),
                             ("Zep", [0.0, 1.0]), ("graphiti", [1.0, 0.0])])
    assert {(a, b) for a, b, _ in pairs} == {("Graphiti", "Graphiti framework"), ("Graphiti framework", "graphiti")}
    count, examples = repeated_facts([("A likes B", [1.0, 0.0]), ("A is fond of B", [0.99, 0.02]),
                                      ("C uses D", [0.0, 1.0])])
    assert count == 2 and examples[0][:2] == ("A likes B", "A is fond of B")
    assert parse_prices(["nova=0.3,2.5"]) == {"nova": (0.3, 2.5)}
    with pytest.raises(SystemExit):
        parse_prices(["nova=0.3"])


def test_named_run_gets_its_own_group_state_and_metrics(monkeypatch):
    from ingest import apply_run

    monkeypatch.delenv("GROUP_ID", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert apply_run(None, None, "state.json", "metrics.csv") == ("state.json", "metrics.csv")
    assert apply_run("nova", "eu.amazon.nova-2-lite-v1:0", "state.json", "metrics.csv") == \
        ("state-nova.json", "metrics-nova.csv")
    import os
    assert os.environ["GROUP_ID"] == "dassie-trial-nova"
    assert os.environ["LLM_MODEL"] == "eu.amazon.nova-2-lite-v1:0"
