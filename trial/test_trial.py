from datetime import UTC, datetime, timedelta

import pytest

from navlogs import (
    MIN_TEXT_CHARS,
    build_sessions,
    captured_at,
    episode_body,
    is_noise_url,
    search_terms,
    to_page,
)
from report import project_capacity, summarise_metrics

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
