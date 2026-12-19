"""The DynamoDB intake buffer: content navlogs waiting to be ingested, and per-tab saga state.

Table: partition key `id`, global secondary index `type-index` on `type`.
Navlog items have type `content`. Saga state items have id `tab#<tabId>` and type `tab_state`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from dassie.sagas import SagaTracker, TabState

CONTENT = "content"
TAB_STATE = "tab_state"
TYPE_INDEX = "type-index"
# Navlogs are deleted once ingested. TTL only clears ones that keep failing.
NAVLOG_TTL = timedelta(days=30)
# Kept so the extension's payload is understood; anything else it sends is dropped.
NAVLOG_FIELDS = ("title", "type", "tabId", "timestamp", "documentId", "url", "body_text")
REQUIRED_FIELDS = ("title", "type", "tabId", "timestamp", "documentId", "url")


def plain(value):
    """DynamoDB values as plain Python: Decimals become int or float."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


def dynamo_value(value):
    """Python values DynamoDB accepts: floats become Decimals."""
    if isinstance(value, float):
        return Decimal(str(value))
    return value


def missing_fields(payload: dict) -> list[str]:
    return [name for name in REQUIRED_FIELDS if payload.get(name) in (None, "")]


def navlog_item(payload: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    item = {k: dynamo_value(payload[k]) for k in NAVLOG_FIELDS if payload.get(k) not in (None, "")}
    item["id"] = uuid.uuid4().hex
    item["created_at"] = now.isoformat()
    item["ttl"] = int((now + NAVLOG_TTL).timestamp())
    return item


class NavlogStore:
    def __init__(self, table):
        self.table = table

    def put_navlog(self, item: dict) -> None:
        self.table.put_item(Item=item)

    def _query_type(self, type_: str) -> list[dict]:
        items: list[dict] = []
        kwargs = {
            "IndexName": TYPE_INDEX,
            "KeyConditionExpression": "#t = :t",
            "ExpressionAttributeNames": {"#t": "type"},
            "ExpressionAttributeValues": {":t": type_},
        }
        while True:
            page = self.table.query(**kwargs)
            items.extend(plain(item) for item in page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def content_navlogs(self) -> list[dict]:
        return self._query_type(CONTENT)

    def delete(self, ids: list[str]) -> None:
        with self.table.batch_writer() as batch:
            for id_ in ids:
                batch.delete_item(Key={"id": id_})

    def record_failure(self, id_: str) -> int:
        """Count a failed ingest attempt for a navlog. Returns the attempts so far."""
        response = self.table.update_item(
            Key={"id": id_},
            UpdateExpression="ADD attempts :one",
            ConditionExpression="attribute_exists(id)",
            ExpressionAttributeValues={":one": 1},
            ReturnValues="UPDATED_NEW",
        )
        return int(response["Attributes"]["attempts"])

    def load_tabs(self) -> SagaTracker:
        tabs = {}
        for item in self._query_type(TAB_STATE):
            tabs[item["tab_id"]] = TabState(
                saga=item["saga"],
                last_read_at=datetime.fromisoformat(item["last_read_at"]),
                last_episode_uuid=item.get("last_episode_uuid"),
            )
        return SagaTracker(tabs)

    def save_tabs(self, tracker: SagaTracker) -> None:
        with self.table.batch_writer() as batch:
            for tab_id in tracker.changed:
                state = tracker.tabs[tab_id]
                batch.put_item(
                    Item={
                        "id": f"tab#{tab_id}",
                        "type": TAB_STATE,
                        "tab_id": tab_id,
                        "saga": state.saga,
                        "last_read_at": state.last_read_at.isoformat(),
                        "last_episode_uuid": state.last_episode_uuid,
                        # A session gap is 30 minutes, so week-old tab state is never used.
                        "ttl": int((state.last_read_at + timedelta(days=7)).timestamp()),
                    }
                )
        tracker.changed.clear()
