"""Check the trial's setup in seconds, before a long ingest: Neo4j, embeddings, and one
model call made the way Graphiti makes them (a forced tool call returning JSON).

    python check_setup.py

Costs a fraction of a cent. Reads trial/.env like the other scripts.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the shared dassie package

import asyncio  # noqa: E402

from dotenv import load_dotenv  # noqa: E402
from pydantic import BaseModel  # noqa: E402


class Answer(BaseModel):
    topic: str


async def check() -> bool:
    from graphiti_core.prompts.models import Message

    from dassie.graph import build_graphiti

    graphiti = build_graphiti()
    ok = True
    try:
        try:
            records, _, _ = await graphiti.driver.execute_query("RETURN 1 AS one")
            print(f"Neo4j: OK ({records[0]['one']})")
        except Exception as error:
            ok = False
            print(f"Neo4j: FAILED: {type(error).__name__}: {error}")

        try:
            vector = await graphiti.embedder.create("knowledge graphs")
            print(f"Embeddings: OK ({len(vector)} dimensions)")
        except Exception as error:
            ok = False
            print(f"Embeddings: FAILED: {type(error).__name__}: {error}")

        try:
            result = await graphiti.llm_client.generate_response(
                [
                    Message(role="system", content="Reply with the requested JSON only."),
                    Message(role="user", content="What is this page about? 'Neo4j adds vector indexes.'"),
                ],
                response_model=Answer,
                max_tokens=200,
            )
            print(f"Model ({graphiti.llm_client.model}): OK: {result}")
        except Exception as error:
            ok = False
            print(f"Model ({graphiti.llm_client.model}): FAILED: {type(error).__name__}: {error}")
    finally:
        await graphiti.close()
    return ok


def main() -> None:
    load_dotenv()
    ok = asyncio.run(check())
    print("\nAll good: run ingest.py." if ok else "\nFix the failures above before running ingest.py.")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
