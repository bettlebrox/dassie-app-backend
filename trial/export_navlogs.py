"""Export content navlogs from the 2024 DynamoDB table to JSON lines, if it still has any.

    python export_navlogs.py <table-name> navlogs.jsonl

Uses your normal AWS credentials (eu-west-1 unless AWS_REGION is set). Navlogs expire
after 90 days, so this only finds anything if the extension has been posting recently.
"""

from __future__ import annotations

import json
import os
import sys
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key


def _plain(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    table_name, out_path = sys.argv[1], sys.argv[2]
    region = os.environ.get("AWS_REGION", "eu-west-1")
    table = boto3.resource("dynamodb", region_name=region).Table(table_name)
    kwargs = {"IndexName": "type-index", "KeyConditionExpression": Key("type").eq("content")}
    count = 0
    with open(out_path, "w", encoding="utf-8") as f:
        while True:
            response = table.query(**kwargs)
            for item in response["Items"]:
                item = _plain(item)
                item.pop("body_inner_html", None)
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
                count += 1
            if "LastEvaluatedKey" not in response:
                break
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
    print(f"Exported {count} content navlogs to {out_path}")


if __name__ == "__main__":
    main()
