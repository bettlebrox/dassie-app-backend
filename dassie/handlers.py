"""Lambda entry points. One container image; each function sets its handler.

Environment:
    NAVLOG_TABLE        DynamoDB intake buffer
    NEO4J_SECRET_ARN    Secrets Manager secret: {"uri", "username", "password"}
    GROUP_ID            graph partition, "dassie"
    LLM_PROVIDER        bedrock (the default); see dassie.graph for the others
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from urllib.parse import unquote_plus

import boto3

from dassie import store as navlog_store
from dassie.memory import DEFAULT_MAX, Memory

log = logging.getLogger("dassie")
log.setLevel(logging.INFO)
# Neo4j logs a warning for every query that reads a property no node has yet.
logging.getLogger("neo4j").setLevel(logging.ERROR)

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "*",
    "Content-Type": "application/json",
}
MAX_LIMIT = 100

# The Neo4j driver belongs to the event loop it was created on, so each container
# keeps one loop and one Graphiti for all its invocations.
_loop: asyncio.AbstractEventLoop | None = None
_graphiti = None


def _event_loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
    return _loop


def _load_neo4j_secret() -> None:
    if os.environ.get("NEO4J_PASSWORD"):
        return
    secret = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["NEO4J_SECRET_ARN"])
    values = json.loads(secret["SecretString"])
    os.environ["NEO4J_URI"] = values["uri"]
    os.environ["NEO4J_USER"] = values.get("username", "neo4j")
    os.environ["NEO4J_PASSWORD"] = values["password"]


def graphiti():
    global _graphiti
    if _graphiti is None:
        _load_neo4j_secret()
        from dassie.graph import build_graphiti

        _graphiti = build_graphiti()
    return _graphiti


def group_id() -> str:
    return os.environ.get("GROUP_ID", "dassie")


def run(coro_fn):
    """Run coro_fn(graphiti) on the container's event loop."""
    loop = _event_loop()
    return loop.run_until_complete(coro_fn(graphiti()))


def memory_call(method: str, *args, **kwargs):
    async def call(g):
        return await getattr(Memory(g, group_id()), method)(*args, **kwargs)

    return run(call)


def navlogs() -> navlog_store.NavlogStore:
    return navlog_store.NavlogStore(boto3.resource("dynamodb").Table(os.environ["NAVLOG_TABLE"]))


# ---------------------------------------------------------------- HTTP helpers


def respond(status: int, body) -> dict:
    return {"statusCode": status, "headers": CORS_HEADERS, "body": json.dumps(body, default=str)}


def path_param(event: dict, name: str) -> str:
    value = (event.get("pathParameters") or {}).get(name) or ""
    return unquote_plus(value).strip()


def query_param(event: dict, name: str, default: str | None = None) -> str | None:
    return (event.get("queryStringParameters") or {}).get(name, default)


def limit_param(event: dict) -> int:
    try:
        return max(1, min(MAX_LIMIT, int(query_param(event, "max", DEFAULT_MAX))))
    except (TypeError, ValueError):
        return DEFAULT_MAX


def json_body(event: dict) -> dict | None:
    try:
        body = json.loads(event.get("body") or "")
    except (TypeError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def api(handler):
    """Turn unexpected errors into a 500 with a JSON body, and log them."""

    def wrapped(event, context):
        try:
            return handler(event, context)
        except Exception:
            log.exception("%s failed", handler.__name__)
            return respond(500, {"message": "Internal error"})

    wrapped.__name__ = handler.__name__
    return wrapped


# ---------------------------------------------------------------- capture


@api
def add_navlog(event, context):
    payload = json_body(event)
    if payload is None:
        return respond(400, {"message": "Body must be a JSON object"})
    missing = navlog_store.missing_fields(payload)
    if missing:
        return respond(400, {"message": f"Missing required fields: {', '.join(missing)}"})
    if payload["type"] != navlog_store.CONTENT:
        # Navigation events don't become memories; accept them so the extension is happy.
        return respond(202, {"stored": False})
    item = navlog_store.navlog_item(payload)
    navlogs().put_navlog(item)
    return respond(201, {"stored": True, "id": item["id"]})


# ---------------------------------------------------------------- scheduled


def ingest(event, context):
    from dassie.ingest import run_ingest

    def time_left() -> float:
        return context.get_remaining_time_in_millis() / 1000

    summary = run(lambda g: run_ingest(g, navlogs(), group_id(), time_left))
    log.info("ingest summary: %s", summary)
    return summary.__dict__


def build_communities(event, context):
    async def rebuild(g):
        communities, _ = await g.build_communities(group_ids=[group_id()])
        return len(communities)

    count = run(rebuild)
    log.info("built %d communities", count)
    return {"communities": count}


# ---------------------------------------------------------------- read API


@api
def search(event, context):
    query = path_param(event, "query") or (query_param(event, "query") or "").strip()
    if not query:
        return respond(400, {"message": "Missing search query"})
    return respond(200, memory_call("search", query, limit=limit_param(event)))


@api
def get_themes(event, context):
    title = path_param(event, "title")
    if title:
        detail = memory_call("get_theme", title, limit=limit_param(event))
        return respond(200, detail) if detail else respond(404, {"message": "Theme not found"})
    themes = memory_call(
        "list_themes",
        source=query_param(event, "source"),
        sort_field=query_param(event, "sortField", "count_association"),
        limit=limit_param(event),
    )
    return respond(200, themes)


@api
def get_theme_graph(event, context):
    graph = memory_call("theme_graph", path_param(event, "title"))
    return respond(200, graph) if graph else respond(404, {"message": "Theme not found"})


@api
def add_theme(event, context):
    body = json_body(event)
    title = (body or {}).get("title")
    if not isinstance(title, str) or not title.strip():
        return respond(400, {"message": "Body must have a title"})
    return respond(201, memory_call("create_theme", title.strip()[:200]))


@api
def del_theme(event, context):
    deleted = memory_call("delete_theme", path_param(event, "title"))
    if not deleted:
        return respond(404, {"message": "No curated theme with that title"})
    return respond(200, {"deleted": True})


@api
def del_related(event, context):
    # Curated themes find their pages by search, so there's no stored link to remove yet.
    return respond(501, {"message": "Removing a page from a theme isn't supported yet"})


@api
def get_articles(event, context):
    return respond(200, memory_call("recent_articles", limit=limit_param(event)))
