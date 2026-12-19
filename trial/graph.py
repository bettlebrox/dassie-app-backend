"""Build a Graphiti instance from environment variables.

NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD  AuraDB Free connection (neo4j+s://...)
LLM_PROVIDER                           openai (default) or anthropic
LLM_MODEL, LLM_SMALL_MODEL             optional; Graphiti's defaults otherwise
OPENAI_API_KEY                         embeddings and reranking always use OpenAI
ANTHROPIC_API_KEY                      when LLM_PROVIDER=anthropic
EMBEDDING_MODEL                        optional; Graphiti's default otherwise
GROUP_ID                               graph partition, default dassie-trial
GRAPHITI_TELEMETRY_ENABLED             default false here (Graphiti itself defaults to true)
"""

from __future__ import annotations

import os

# Graphiti sends anonymous setup telemetry (versions, provider names) to PostHog
# unless this is false. Off by default for Dassie; set it to true to opt back in.
os.environ.setdefault("GRAPHITI_TELEMETRY_ENABLED", "false")

from graphiti_core import Graphiti  # noqa: E402
from graphiti_core.driver.neo4j_driver import Neo4jDriver  # noqa: E402
from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig  # noqa: E402
from graphiti_core.llm_client import LLMConfig, LLMRuntime, LLMTransport, OpenAIClient  # noqa: E402
from graphiti_core.llm_client.openai_base_client import DEFAULT_MODEL as OPENAI_DEFAULT_MODEL  # noqa: E402

DEFAULT_GROUP_ID = "dassie-trial"


def group_id() -> str:
    return os.environ.get("GROUP_ID", DEFAULT_GROUP_ID)


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"Set {name} (see trial/README.md)")
    return value


def build_graphiti() -> Graphiti:
    driver = Neo4jDriver(
        _require("NEO4J_URI"),
        os.environ.get("NEO4J_USER", "neo4j"),
        _require("NEO4J_PASSWORD"),
    )
    provider = os.environ.get("LLM_PROVIDER", "openai").lower()
    config = LLMConfig(
        model=os.environ.get("LLM_MODEL") or None,
        small_model=os.environ.get("LLM_SMALL_MODEL") or None,
    )
    if provider == "anthropic":
        from graphiti_core.llm_client.anthropic_client import AnthropicClient

        _require("ANTHROPIC_API_KEY")
        client = AnthropicClient(config=config)
    elif provider == "openai":
        client = OpenAIClient(config=config)
    else:
        raise SystemExit(f"Unknown LLM_PROVIDER {provider!r}: use openai or anthropic")
    _require("OPENAI_API_KEY")

    embedder_config = OpenAIEmbedderConfig()
    if os.environ.get("EMBEDDING_MODEL"):
        embedder_config.embedding_model = os.environ["EMBEDDING_MODEL"]

    model_name = client.model or OPENAI_DEFAULT_MODEL
    runtime = LLMRuntime(model=LLMTransport(client).model(model_name))
    return Graphiti(
        graph_driver=driver,
        llm_runtime=runtime,
        embedder=OpenAIEmbedder(config=embedder_config),
    )
