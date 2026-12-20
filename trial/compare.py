"""Compare two named runs of ingest.py side by side, to choose the extraction model.

    python ingest.py navlogs.jsonl --limit 50 --run haiku --model eu.anthropic.claude-haiku-4-5-20251001-v1:0
    python ingest.py navlogs.jsonl --limit 50 --run nova  --model eu.amazon.nova-2-lite-v1:0
    python compare.py haiku nova --price haiku=1,5 --price nova=0.3,2.5 --pages 5

For each run: cost and speed (from metrics-RUN.csv), then from the graph: entities and
facts per page, superseded facts, likely duplicate entities, and repeated facts (one fact
restated in several wordings, which small models sometimes do). Duplicates are what spoil
the graph over time. Then which entities only one run found, and a few pages side by side
with the entities and facts each run took from them, for you to judge.

--price RUN=IN,OUT gives the price per million input and output tokens; look them up on
the Bedrock pricing page. Without it, cost is left out. Reads trial/.env for Neo4j.
Only queries Neo4j: no model calls, so it costs nothing.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the shared dassie package

import argparse  # noqa: E402
import asyncio  # noqa: E402
import csv  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
from collections import defaultdict  # noqa: E402

import numpy as np  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from report import summarise_metrics  # noqa: E402

NEAR_DUPLICATE_SIMILARITY = 0.92
REPEATED_FACT_SIMILARITY = 0.95
EXAMPLES = 8
FACTS_SHOWN_PER_PAGE = 20


def group_of(run: str) -> str:
    return f"dassie-trial-{run}"


def normalise(name: str) -> str:
    """Lower case, no punctuation or leading 'the': "The Neo4j" and "neo4j." match."""
    name = re.sub(r"[^\w\s]", " ", name.lower())
    name = re.sub(r"^the\s+", "", name.strip())
    return re.sub(r"\s+", " ", name).strip()


def exact_duplicates(names: list[str]) -> list[list[str]]:
    """Groups of entity names that are the same once normalised."""
    groups: dict[str, list[str]] = defaultdict(list)
    for name in names:
        groups[normalise(name)].append(name)
    return sorted((g for g in groups.values() if len(g) > 1), key=len, reverse=True)


def similar_pairs(vectors: list[list[float]], threshold: float) -> list[tuple[int, int, float]]:
    """Index pairs (i < j) whose cosine similarity is at least threshold."""
    if len(vectors) < 2:
        return []
    m = np.asarray(vectors, dtype=np.float32)
    m /= np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-12)
    sims = np.triu(m @ m.T, k=1)
    return [(int(i), int(j), round(float(sims[i, j]), 3)) for i, j in zip(*np.nonzero(sims >= threshold))]


def near_duplicates(
    entities: list[tuple[str, list[float] | None]], threshold: float = NEAR_DUPLICATE_SIMILARITY
) -> list[tuple[str, str, float]]:
    """Pairs of differently named entities whose name embeddings are very close, such as
    "Graphiti" and "Graphiti framework". Exact duplicates are counted separately."""
    with_vectors = [(n, v) for n, v in entities if v]
    pairs = [
        (with_vectors[i][0], with_vectors[j][0], score)
        for i, j, score in similar_pairs([v for _, v in with_vectors], threshold)
        if normalise(with_vectors[i][0]) != normalise(with_vectors[j][0])
    ]
    return sorted(pairs, key=lambda p: p[2], reverse=True)


def repeated_facts(
    facts: list[tuple[str, list[float] | None]], threshold: float = REPEATED_FACT_SIMILARITY
) -> tuple[int, list[tuple[str, str, float]]]:
    """Facts that restate another fact: how many facts have a near-identical twin, and
    example pairs. Graphiti should have merged these."""
    with_vectors = [(f, v) for f, v in facts if v]
    pairs = similar_pairs([v for _, v in with_vectors], threshold)
    repeated = {i for i, _, _ in pairs} | {j for _, j, _ in pairs}
    examples = sorted(((with_vectors[i][0], with_vectors[j][0], s) for i, j, s in pairs),
                      key=lambda p: p[2], reverse=True)
    return len(repeated), examples


def parse_prices(values: list[str]) -> dict[str, tuple[float, float]]:
    prices = {}
    for value in values:
        run, _, pair = value.partition("=")
        tokens_in, _, tokens_out = pair.partition(",")
        if not (run and tokens_in and tokens_out):
            raise SystemExit(f"--price {value!r}: use RUN=IN,OUT, such as nova=0.3,2.5")
        prices[run] = (float(tokens_in), float(tokens_out))
    return prices


def read_metrics(run: str) -> list[dict]:
    path = Path(f"metrics-{run}.csv")
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def table(rows: list[tuple[str, ...]], header: tuple[str, ...]) -> None:
    widths = [max(len(str(r[i])) for r in [header, *rows]) for i in range(len(header))]
    for row in [header, tuple("-" * w for w in widths), *rows]:
        print("  " + "  ".join(str(c).ljust(w) if i == 0 else str(c).rjust(w)
                               for i, (c, w) in enumerate(zip(row, widths))))


async def graph_stats(driver, group: str) -> dict:
    async def query(cypher: str, **params):
        records, _, _ = await driver.execute_query(cypher, params={"gid": group, **params})
        return records

    entities = await query(
        "MATCH (n:Entity) WHERE n.group_id = $gid "
        "OPTIONAL MATCH (n)-[e:RELATES_TO]-() "
        "RETURN n.name AS name, n.name_embedding AS vector, count(e) AS degree"
    )
    facts = await query(
        "MATCH ()-[e:RELATES_TO]->() WHERE e.group_id = $gid "
        "RETURN e.fact AS fact, e.fact_embedding AS vector, e.invalid_at IS NOT NULL AS superseded"
    )
    episodes = await query(
        "MATCH (ep:Episodic) WHERE ep.group_id = $gid "
        "RETURN ep.uuid AS uuid, ep.name AS title, ep.source_description AS source, "
        "toString(ep.valid_at) AS at"
    )
    return {
        "entities": [(r["name"], r["vector"], r["degree"]) for r in entities],
        "facts": [(r["fact"], r["vector"]) for r in facts],
        "superseded": sum(1 for r in facts if r["superseded"]),
        "episodes": {(r["source"], r["at"]): (r["uuid"], r["title"]) for r in episodes},
    }


async def page_detail(driver, episode_uuid: str) -> tuple[list[str], list[str]]:
    records, _, _ = await driver.execute_query(
        "MATCH (ep:Episodic {uuid: $uuid})-[:MENTIONS]->(n:Entity) RETURN n.name AS name ORDER BY name",
        params={"uuid": episode_uuid},
    )
    entities = [r["name"] for r in records]
    records, _, _ = await driver.execute_query(
        "MATCH ()-[e:RELATES_TO]->() WHERE $uuid IN e.episodes RETURN e.fact AS fact ORDER BY fact",
        params={"uuid": episode_uuid},
    )
    return entities, [r["fact"] for r in records]


async def compare(runs: list[str], prices: dict, pages: int, threshold: float) -> None:
    from dassie.graph import build_graphiti

    graphiti = build_graphiti()
    try:
        stats = {run: await graph_stats(graphiti.driver, group_of(run)) for run in runs}
        metrics = {run: read_metrics(run) for run in runs}

        print("Cost and speed (from metrics files):")
        rows = []
        for run in runs:
            s = summarise_metrics(metrics[run], *prices.get(run, (None, None)))
            rows.append((
                run, s["pages_ingested"], s["pages_failed"], s["avg_input_tokens_per_page"],
                s["avg_output_tokens_per_page"], s["avg_seconds_per_page"],
                s.get("llm_cost_per_page", "-"), s.get("llm_cost_per_30_days", "-"),
            ))
        table(rows, ("run", "pages", "failed", "in tok/page", "out tok/page", "s/page", "$/page", "$/30 days"))

        print("\nGraph (fewer duplicates is better; more entities and facts is not by itself):")
        rows, duplicates = [], {}
        for run in runs:
            s = stats[run]
            names = [n for n, _, _ in s["entities"]]
            exact = exact_duplicates(names)
            near = near_duplicates([(n, v) for n, v, _ in s["entities"]], threshold)
            repeated, fact_pairs = repeated_facts(s["facts"])
            duplicates[run] = (exact, near, fact_pairs)
            count = max(len(s["episodes"]), 1)
            facts = len(s["facts"])
            rows.append((
                run, len(s["episodes"]), len(names), round(len(names) / count, 1), facts,
                round(facts / count, 1), s["superseded"],
                sum(len(g) - 1 for g in exact), len(near),
                f"{repeated} ({round(100 * repeated / facts) if facts else 0}%)",
            ))
        table(rows, ("run", "pages", "entities", "per page", "facts", "per page", "superseded",
                     "same-name dups", "similar-name dups", "repeated facts"))

        for run in runs:
            exact, near, fact_pairs = duplicates[run]
            if exact or near or fact_pairs:
                print(f"\nLikely duplicates in {run}:")
                for group in exact[:EXAMPLES]:
                    print(f"  same name:    {' | '.join(group)}")
                for a, b, score in near[:EXAMPLES]:
                    print(f"  similar {score}: {a} | {b}")
                for a, b, score in fact_pairs[:EXAMPLES]:
                    print(f"  repeated fact {score}: {a}\n                       {b}")

        if len(runs) == 2:
            a, b = runs
            by_name = {run: {normalise(n): (n, d) for n, _, d in stats[run]["entities"]} for run in runs}
            shared = by_name[a].keys() & by_name[b].keys()
            print(f"\nEntities: {len(shared)} found by both runs")
            for run, other in ((a, b), (b, a)):
                only = sorted((by_name[run][k] for k in by_name[run].keys() - by_name[other].keys()),
                              key=lambda nd: nd[1], reverse=True)
                print(f"  only {run} ({len(only)}), most connected first: "
                      + ", ".join(n for n, _ in only[:15]))

        common = set.intersection(*(set(stats[run]["episodes"]) for run in runs))
        print(f"\nPages ingested by every run: {len(common)}. Side by side, {min(pages, len(common))} of them:")
        for key in sorted(common, key=lambda k: k[1] or "")[:pages]:
            print(f"\n=== {stats[runs[0]]['episodes'][key][1]}\n    {key[0]}")
            for run in runs:
                entities, facts = await page_detail(graphiti.driver, stats[run]["episodes"][key][0])
                print(f"  [{run}] {len(entities)} entities: {', '.join(entities)}")
                print(f"  [{run}] {len(facts)} facts")
                for fact in facts[:FACTS_SHOWN_PER_PAGE]:
                    print(f"    - {fact}")
                if len(facts) > FACTS_SHOWN_PER_PAGE:
                    print(f"    ... and {len(facts) - FACTS_SHOWN_PER_PAGE} more")
    finally:
        await graphiti.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", help="run names given to ingest.py --run")
    parser.add_argument("--price", action="append", default=[], help="RUN=IN,OUT per 1M tokens; repeatable")
    parser.add_argument("--pages", type=int, default=5, help="pages to show side by side")
    parser.add_argument("--similarity", type=float, default=NEAR_DUPLICATE_SIMILARITY,
                        help="name-embedding similarity counted as a near duplicate")
    args = parser.parse_args()
    load_dotenv()
    logging.getLogger("neo4j").setLevel(logging.ERROR)  # schema notices, not problems
    os.environ.setdefault("GROUP_ID", group_of(args.runs[0]))  # build_graphiti needs one
    asyncio.run(compare(args.runs, parse_prices(args.price), args.pages, args.similarity))


if __name__ == "__main__":
    main()
