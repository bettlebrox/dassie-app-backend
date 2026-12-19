"""Capture, the DynamoDB buffer, saga continuity and the ingest loop. No network:
DynamoDB is moto, and Graphiti is a fake that records add_episode calls."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

from dassie import handlers
from dassie.ingest import MAX_ATTEMPTS, run_ingest
from dassie.navlogs import Session, build_sessions
from dassie.sagas import SagaTracker
from dassie.store import NavlogStore, navlog_item

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def payload(tab=1, minutes=0, url="https://example.com/a", text="x" * 1500, type_="content", **extra):
    body = {
        "title": f"Page {url}",
        "type": type_,
        "tabId": tab,
        "timestamp": int((T0 + timedelta(minutes=minutes)).timestamp() * 1000),
        "documentId": "doc",
        "url": url,
        "body_text": text,
        "image": "data:image/jpeg;base64,AAAA",
        "body_inner_html": "<p>x</p>",
    }
    body.update(extra)
    return body


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="eu-west-1")
        t = ddb.create_table(
            TableName="navlogs",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "id", "AttributeType": "S"},
                {"AttributeName": "type", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "type-index",
                    "KeySchema": [{"AttributeName": "type", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setenv("NAVLOG_TABLE", "navlogs")
        yield t


def api_event(body=None, path=None, query=None):
    return {
        "body": body if body is None or isinstance(body, str) else json.dumps(body),
        "pathParameters": path,
        "queryStringParameters": query,
    }


# ---------------------------------------------------------------- capture


def test_add_navlog_stores_content_only(table):
    response = handlers.add_navlog(api_event(payload()), None)
    assert response["statusCode"] == 201
    stored = NavlogStore(table).content_navlogs()
    assert len(stored) == 1
    assert "image" not in stored[0] and "body_inner_html" not in stored[0]
    assert stored[0]["tabId"] == 1 and isinstance(stored[0]["timestamp"], int)

    nav = handlers.add_navlog(api_event(payload(type_="navigation", body_text=None)), None)
    assert nav["statusCode"] == 202
    assert len(NavlogStore(table).content_navlogs()) == 1


@pytest.mark.parametrize(
    "body, message",
    [("not json", "JSON object"), ("[1]", "JSON object"), ({"type": "content"}, "Missing required fields")],
)
def test_add_navlog_rejects_bad_bodies(table, body, message):
    response = handlers.add_navlog(api_event(body), None)
    assert response["statusCode"] == 400
    assert message in json.loads(response["body"])["message"]


def test_handler_errors_become_500(monkeypatch):
    monkeypatch.delenv("NAVLOG_TABLE", raising=False)
    response = handlers.add_navlog(api_event(payload()), None)
    assert response["statusCode"] == 500
    assert response["headers"]["Access-Control-Allow-Origin"] == "*"


def test_path_and_limit_params():
    event = api_event(path={"title": "graph+databases"}, query={"max": "500"})
    assert handlers.path_param(event, "title") == "graph databases"
    assert handlers.limit_param(event) == handlers.MAX_LIMIT
    assert handlers.limit_param(api_event(query={"max": "abc"})) == 25


# ---------------------------------------------------------------- sagas


def session(tab, minutes):
    return build_sessions([navlog_item(payload(tab=tab, minutes=minutes))])[0]


def test_saga_continues_within_gap_across_runs():
    tracker = SagaTracker()
    first = session(1, 0)
    saga, previous = tracker.start(first)
    assert (saga, previous) == (first.name, None)
    tracker.record("1", saga, first.pages[-1].captured_at, "ep-1")

    later = session(1, 20)
    assert tracker.start(later) == (first.name, "ep-1")
    much_later = session(1, 120)
    assert tracker.start(much_later) == (much_later.name, None)
    other_tab = session(2, 20)
    assert tracker.start(other_tab) == (other_tab.name, None)


def test_tab_state_round_trips(table):
    store = NavlogStore(table)
    tracker = SagaTracker()
    tracker.record("7", "tab-7-x", T0, "ep-9")
    store.save_tabs(tracker)
    assert tracker.changed == set()
    loaded = store.load_tabs()
    assert loaded.tabs["7"].saga == "tab-7-x"
    assert loaded.tabs["7"].last_read_at == T0
    assert loaded.tabs["7"].last_episode_uuid == "ep-9"
    assert store.content_navlogs() == []  # tab state isn't mistaken for navlogs


# ---------------------------------------------------------------- ingest


class FakeGraphiti:
    def __init__(self, fail_urls=()):
        self.calls = []
        self.fail_urls = set(fail_urls)
        self.token_tracker = SimpleNamespace(
            get_total_usage=lambda: SimpleNamespace(input_tokens=10 * len(self.calls), output_tokens=len(self.calls))
        )

    async def add_episode(self, **kwargs):
        url = kwargs["source_description"].split(": ", 1)[1]
        self.calls.append(kwargs)
        if url in self.fail_urls:
            raise RuntimeError("model said no")
        return SimpleNamespace(episode=SimpleNamespace(uuid=f"ep-{len(self.calls)}"))


def fill(table, payloads):
    store = NavlogStore(table)
    for p in payloads:
        store.put_navlog(navlog_item(p))
    return store


def ingest(graphiti, store, time_left=lambda: 900.0):
    return asyncio.run(run_ingest(graphiti, store, "dassie", time_left))


def test_ingest_adds_pages_in_order_and_empties_buffer(table):
    store = fill(
        table,
        [
            payload(minutes=0, url="https://example.com/a"),
            payload(minutes=2, url="https://example.com/b"),
            payload(minutes=3, url="https://example.com/a", text="y" * 2000),  # repeat visit
            payload(minutes=4, url="https://example.com/short", text="tiny"),  # too short
            payload(minutes=5, url="https://accounts.google.com/x"),  # noise
        ],
    )
    graphiti = FakeGraphiti()
    summary = ingest(graphiti, store)
    assert (summary.pages_added, summary.navlogs_skipped, summary.pages_left) == (2, 2, 0)
    assert [c["source_description"].rsplit("/", 1)[1] for c in graphiti.calls] == ["a", "b"]
    assert "y" * 100 in graphiti.calls[0]["episode_body"]  # longest text of the repeat visits
    assert graphiti.calls[0]["saga_previous_episode_uuid"] is None
    assert graphiti.calls[1]["saga_previous_episode_uuid"] == "ep-1"
    assert graphiti.calls[0]["saga"] == graphiti.calls[1]["saga"]
    assert store.content_navlogs() == []
    assert summary.input_tokens == 20


def test_ingest_continues_saga_on_next_run(table):
    store = fill(table, [payload(minutes=0, url="https://example.com/a")])
    first = FakeGraphiti()
    ingest(first, store)
    fill(table, [payload(minutes=20, url="https://example.com/b")])
    second = FakeGraphiti()
    ingest(second, store)
    assert second.calls[0]["saga"] == first.calls[0]["saga"]
    assert second.calls[0]["saga_previous_episode_uuid"] == "ep-1"


def test_ingest_stops_when_time_runs_out(table):
    store = fill(table, [payload(minutes=m, url=f"https://example.com/{m}") for m in range(3)])
    budget = iter([900, 900, 10])
    summary = ingest(FakeGraphiti(), store, time_left=lambda: next(budget))
    assert (summary.pages_added, summary.pages_left) == (2, 1)
    assert len(store.content_navlogs()) == 1


def test_failing_page_is_retried_then_dropped(table):
    store = fill(
        table,
        [payload(minutes=0, url="https://example.com/bad"), payload(minutes=1, url="https://example.com/good")],
    )
    for attempt in range(1, MAX_ATTEMPTS + 1):
        graphiti = FakeGraphiti(fail_urls={"https://example.com/bad"})
        summary = ingest(graphiti, store)
        assert summary.pages_failed == 1
        assert summary.pages_dropped == (1 if attempt == MAX_ATTEMPTS else 0)
    assert store.content_navlogs() == []


def test_session_name_is_stable():
    assert isinstance(session(3, 0), Session)
    assert session(3, 0).name == "tab-3-20261201T0900"
