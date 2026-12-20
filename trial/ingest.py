"""Ingest captured pages into the Graphiti memory graph, recording cost and growth.

    python ingest.py navlogs.jsonl              ingest everything not yet ingested
    python ingest.py navlogs.jsonl --limit 20   stop after 20 pages
    python ingest.py navlogs.jsonl --dry-run    show what would be ingested; no database or LLM
    python ingest.py navlogs.jsonl --limit 50 --run nova --model eu.amazon.nova-2-lite-v1:0
                                                a named run, to compare models (see compare.py)

Each browsing session becomes a Graphiti saga, and each page an episode in it. Progress
is kept in state.json, so a run can be stopped and resumed. One CSV row per page goes to
metrics.csv: tokens, seconds, and the entities and facts Graphiti returned.

A named run (--run NAME) keeps its own graph partition (group dassie-trial-NAME), state
file (state-NAME.json) and metrics (metrics-NAME.csv), so two models can each ingest the
same pages into one AuraDB instance without mixing.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the shared dassie package

import argparse
import asyncio
import csv
import json
import logging
import os
import time

from dotenv import load_dotenv

from dassie.navlogs import Session, build_sessions, load_jsonl

METRIC_FIELDS = [
    "page_id",
    "session",
    "captured_at",
    "url",
    "text_chars",
    "input_tokens",
    "output_tokens",
    "seconds",
    "nodes",
    "edges",
    "error",
]

log = logging.getLogger("ingest")


def apply_run(run: str | None, model: str | None, state: str, metrics: str) -> tuple[str, str]:
    """Point this process at a named run: its graph partition, state and metrics files.
    Returns the state and metrics paths to use."""
    if model:
        os.environ["LLM_MODEL"] = model
    if not run:
        return state, metrics
    os.environ["GROUP_ID"] = f"dassie-trial-{run}"
    return (
        state if state != "state.json" else f"state-{run}.json",
        metrics if metrics != "metrics.csv" else f"metrics-{run}.csv",
    )


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"done": [], "saga_last_episode": {}}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(path)


def print_plan(sessions: list[Session], done: set[str], limit: int | None) -> None:
    pending = [(s, p) for s in sessions for p in s.pages if p.id not in done]
    if limit is not None:
        pending = pending[:limit]
    print(f"{len(sessions)} sessions, {sum(len(s.pages) for s in sessions)} pages kept, "
          f"{len(pending)} to ingest")
    for session, page in pending:
        kind = "search" if page.is_search else "page"
        print(f"  {page.captured_at:%Y-%m-%d %H:%M}  {session.name:<28} {kind:<6} "
              f"{len(page.text):>5} chars  {page.title[:70]}")


async def ingest(
    sessions: list[Session], state: dict, state_path: Path, metrics_path: Path,
    limit: int | None,
) -> None:
    from dassie.episodes import add_page
    from dassie.graph import build_graphiti, group_id

    graphiti = build_graphiti()
    gid = group_id()
    done = set(state["done"])
    new_file = not metrics_path.exists()
    count = 0
    try:
        await graphiti.build_indices_and_constraints()
        with open(metrics_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=METRIC_FIELDS)
            if new_file:
                writer.writeheader()
            for session in sessions:
                for page in session.pages:
                    if page.id in done:
                        continue
                    if limit is not None and count >= limit:
                        return
                    count += 1
                    before = graphiti.token_tracker.get_total_usage()
                    started = time.monotonic()
                    row = {
                        "page_id": page.id,
                        "session": session.name,
                        "captured_at": page.captured_at.isoformat(),
                        "url": page.url,
                        "text_chars": len(page.text),
                        "error": "",
                    }
                    try:
                        result = await add_page(
                            graphiti,
                            page,
                            saga=session.name,
                            previous_episode_uuid=state["saga_last_episode"].get(session.name),
                            group_id=gid,
                        )
                        row["nodes"] = len(result.nodes)
                        row["edges"] = len(result.edges)
                        state["saga_last_episode"][session.name] = result.episode.uuid
                        state["done"].append(page.id)
                        done.add(page.id)
                    except Exception as error:  # keep going; the page is retried next run
                        log.exception("failed to ingest %s", page.url)
                        row["error"] = f"{type(error).__name__}: {error}"[:300]
                    after = graphiti.token_tracker.get_total_usage()
                    row["input_tokens"] = after.input_tokens - before.input_tokens
                    row["output_tokens"] = after.output_tokens - before.output_tokens
                    row["seconds"] = round(time.monotonic() - started, 1)
                    writer.writerow(row)
                    f.flush()
                    save_state(state_path, state)
                    print(f"[{count}] {row['seconds']:>5}s  in={row['input_tokens']:>6} "
                          f"out={row['output_tokens']:>5}  nodes={row.get('nodes', '-')} "
                          f"edges={row.get('edges', '-')}  {page.title[:60]}"
                          + (f"  ERROR {row['error']}" if row["error"] else ""))
    finally:
        await graphiti.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", help="navlogs as JSON lines (from capture_server.py or export_navlogs.py)")
    parser.add_argument("--limit", type=int, default=None, help="ingest at most this many pages")
    parser.add_argument("--dry-run", action="store_true", help="only show what would be ingested")
    parser.add_argument("--state", default="state.json")
    parser.add_argument("--metrics", default="metrics.csv")
    parser.add_argument("--run", help="name a run: its own graph partition, state and metrics")
    parser.add_argument("--model", help="the LLM model for this run (sets LLM_MODEL)")
    args = parser.parse_args()

    load_dotenv()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("neo4j").setLevel(logging.ERROR)  # schema notices, not problems
    args.state, args.metrics = apply_run(args.run, args.model, args.state, args.metrics)
    state_path = Path(args.state)
    state = load_state(state_path)
    sessions = build_sessions(load_jsonl(args.input))
    if args.dry_run:
        print_plan(sessions, set(state["done"]), args.limit)
        return
    asyncio.run(ingest(sessions, state, state_path, Path(args.metrics), args.limit))


if __name__ == "__main__":
    main()
