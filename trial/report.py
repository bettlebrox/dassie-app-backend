"""Summarise the trial: cost per page, graph size and growth, and sample searches.

    python report.py                                    metrics and projection only
    python report.py --graph                            also count nodes and edges in Neo4j
    python report.py --graph --communities              also build communities (candidate themes)
    python report.py --graph --search "graph databases" --search "sourdough"
    python report.py --input-price 0.25 --output-price 2.0   price per 1M tokens, for cost
    python report.py --run nova --graph                 a named run from ingest.py --run

Prices are not built in: pass the current per-million-token prices of the model you used.
Embedding calls are not counted in the token totals.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the shared dassie package

import argparse
import asyncio
import csv
import logging
import os
from datetime import datetime

from dotenv import load_dotenv

AURA_FREE_NODES = 200_000
AURA_FREE_RELATIONSHIPS = 400_000


def summarise_metrics(rows: list[dict], input_price: float | None, output_price: float | None) -> dict:
    ok = [r for r in rows if not r.get("error")]
    failed = len(rows) - len(ok)
    tokens_in = sum(int(r["input_tokens"] or 0) for r in rows)
    tokens_out = sum(int(r["output_tokens"] or 0) for r in rows)
    seconds = [float(r["seconds"] or 0) for r in ok]
    times = sorted(datetime.fromisoformat(r["captured_at"]) for r in ok)
    days = max((times[-1] - times[0]).total_seconds() / 86400, 1.0) if len(times) > 1 else 1.0
    summary = {
        "pages_ingested": len(ok),
        "pages_failed": failed,
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "avg_input_tokens_per_page": round(tokens_in / len(rows)) if rows else 0,
        "avg_output_tokens_per_page": round(tokens_out / len(rows)) if rows else 0,
        "avg_seconds_per_page": round(sum(seconds) / len(seconds), 1) if seconds else 0,
        "browsing_days_covered": round(days, 1),
        "pages_per_day": round(len(ok) / days, 1),
    }
    if input_price is not None and output_price is not None:
        cost = tokens_in / 1e6 * input_price + tokens_out / 1e6 * output_price
        summary["llm_cost"] = round(cost, 4)
        summary["llm_cost_per_page"] = round(cost / len(rows), 5) if rows else 0
        summary["llm_cost_per_30_days"] = round(cost / days * 30, 2)
    return summary


def project_capacity(nodes: int, relationships: int, days: float) -> dict:
    """Days until AuraDB Free is full, at the growth rate seen so far."""
    per_day_nodes = nodes / days if days else 0
    per_day_rels = relationships / days if days else 0
    left = []
    if per_day_nodes:
        left.append((AURA_FREE_NODES - nodes) / per_day_nodes)
    if per_day_rels:
        left.append((AURA_FREE_RELATIONSHIPS - relationships) / per_day_rels)
    return {
        "nodes": nodes,
        "relationships": relationships,
        "nodes_per_day": round(per_day_nodes),
        "relationships_per_day": round(per_day_rels),
        "days_until_aura_free_full": round(min(left)) if left else None,
    }


async def graph_report(days: float, communities: bool, searches: list[str]) -> None:
    from dassie.graph import build_graphiti, group_id

    graphiti = build_graphiti()
    gid = group_id()
    try:
        records, _, _ = await graphiti.driver.execute_query(
            "MATCH (n) WHERE n.group_id = $gid RETURN labels(n) AS labels, count(*) AS c",
            params={"gid": gid},
        )
        print("\nNodes by label:")
        nodes = 0
        for r in records:
            nodes += r["c"]
            print(f"  {':'.join(r['labels']):<40} {r['c']}")
        records, _, _ = await graphiti.driver.execute_query(
            "MATCH ()-[e]->() WHERE e.group_id = $gid RETURN type(e) AS t, count(*) AS c",
            params={"gid": gid},
        )
        print("Relationships by type (with group_id):")
        for r in records:
            print(f"  {r['t']:<40} {r['c']}")
        records, _, _ = await graphiti.driver.execute_query("MATCH ()-[e]->() RETURN count(e) AS c")
        relationships = records[0]["c"]
        print("\nAuraDB Free capacity:")
        for key, value in project_capacity(nodes, relationships, days).items():
            print(f"  {key:<30} {value}")

        records, _, _ = await graphiti.driver.execute_query(
            "MATCH (n:Entity) WHERE n.group_id = $gid "
            "OPTIONAL MATCH (n)-[e:RELATES_TO]-() "
            "RETURN n.name AS name, labels(n) AS labels, count(e) AS degree "
            "ORDER BY degree DESC LIMIT 25",
            params={"gid": gid},
        )
        print("\nMost connected entities:")
        for r in records:
            kinds = [label for label in r["labels"] if label != "Entity"]
            print(f"  {r['degree']:>4}  {r['name']}  {kinds or ''}")

        if communities:
            nodes_built, _ = await graphiti.build_communities(group_ids=[gid])
            print(f"\nCommunities (candidate learned themes): {len(nodes_built)}")
            for c in nodes_built:
                print(f"  - {c.name}: {(c.summary or '')[:150]}")

        for query in searches:
            results = await graphiti.search(query, group_ids=[gid])
            print(f"\nSearch: {query!r}")
            for edge in results.edges[:10] if hasattr(results, "edges") else results[:10]:
                valid = f" (valid from {edge.valid_at:%Y-%m-%d})" if getattr(edge, "valid_at", None) else ""
                ended = " [superseded]" if getattr(edge, "invalid_at", None) else ""
                print(f"  - {edge.fact}{valid}{ended}")
    finally:
        await graphiti.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--metrics", default="metrics.csv")
    parser.add_argument("--input-price", type=float, help="price per 1M input tokens")
    parser.add_argument("--output-price", type=float, help="price per 1M output tokens")
    parser.add_argument("--graph", action="store_true", help="query Neo4j for graph size")
    parser.add_argument("--communities", action="store_true", help="build communities (uses the LLM)")
    parser.add_argument("--search", action="append", default=[], help="run a search; repeatable")
    parser.add_argument("--run", help="report on a named run from ingest.py --run")
    args = parser.parse_args()
    load_dotenv()
    logging.getLogger("neo4j").setLevel(logging.ERROR)  # schema notices, not problems
    if args.run:
        os.environ["GROUP_ID"] = f"dassie-trial-{args.run}"
        if args.metrics == "metrics.csv":
            args.metrics = f"metrics-{args.run}.csv"

    rows: list[dict] = []
    if Path(args.metrics).exists():
        with open(args.metrics, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    summary = summarise_metrics(rows, args.input_price, args.output_price)
    print("Ingestion:")
    for key, value in summary.items():
        print(f"  {key:<30} {value}")
    if args.graph or args.communities or args.search:
        asyncio.run(graph_report(summary["browsing_days_covered"], args.communities, args.search))


if __name__ == "__main__":
    main()
