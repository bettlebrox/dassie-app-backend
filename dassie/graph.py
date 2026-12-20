"""Build a Graphiti instance from environment variables.

NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD  AuraDB Free connection (neo4j+s://...)
LLM_PROVIDER                           bedrock (default), anthropic or openai
LLM_MODEL, LLM_SMALL_MODEL             optional; provider defaults otherwise. With bedrock,
                                       a Claude id uses Graphiti's Claude client and any
                                       other (eu.amazon.nova-2-lite-v1:0) uses Converse
AWS_REGION                             bedrock: region for Claude and Titan embeddings
                                       (credentials from the normal AWS chain, no key)
ANTHROPIC_API_KEY                      when LLM_PROVIDER=anthropic
OPENAI_API_KEY                         when LLM_PROVIDER is anthropic or openai
                                       (embeddings and reranking use OpenAI then)
EMBEDDING_MODEL                        optional; provider default otherwise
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
DEFAULT_AWS_REGION = "eu-west-1"
# An EU cross-region inference profile on bedrock-runtime. Graphiti's Claude client
# forces tool use, which Opus 5.5 and Sonnet 5.5 reject; Haiku 4.5, Sonnet 4.6 and
# Opus 4.6 accept it (eu.anthropic.claude-sonnet-4-6 for better extraction).
# The 5.x models need AWS Marketplace, which this account can't use at present.
BEDROCK_DEFAULT_MODEL = "eu.anthropic.claude-haiku-4-5-20251001-v1:0"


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
    provider = os.environ.get("LLM_PROVIDER", "bedrock").lower()
    config = LLMConfig(
        model=os.environ.get("LLM_MODEL") or None,
        small_model=os.environ.get("LLM_SMALL_MODEL") or None,
    )
    extra: dict = {}
    if provider == "bedrock":
        from anthropic import AsyncAnthropicBedrock
        from graphiti_core.llm_client.anthropic_client import AnthropicClient

        from dassie.bedrock import (
            DEFAULT_EMBEDDING_MODEL,
            BedrockConverseClient,
            BedrockTitanEmbedder,
            PassthroughReranker,
        )

        region = os.environ.get("AWS_REGION") or DEFAULT_AWS_REGION
        config.model = config.model or BEDROCK_DEFAULT_MODEL
        if "anthropic.claude" in config.model:
            client = AnthropicClient(
                config=config, client=AsyncAnthropicBedrock(aws_region=region)
            )
        else:
            client = BedrockConverseClient(config, region)
        embedder = BedrockTitanEmbedder(
            region, os.environ.get("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL
        )
        extra["cross_encoder"] = PassthroughReranker()
    elif provider in ("anthropic", "openai"):
        if provider == "anthropic":
            from graphiti_core.llm_client.anthropic_client import AnthropicClient

            _require("ANTHROPIC_API_KEY")
            client = AnthropicClient(config=config)
        else:
            client = OpenAIClient(config=config)
        _require("OPENAI_API_KEY")
        embedder_config = OpenAIEmbedderConfig()
        if os.environ.get("EMBEDDING_MODEL"):
            embedder_config.embedding_model = os.environ["EMBEDDING_MODEL"]
        embedder = OpenAIEmbedder(config=embedder_config)
    else:
        raise SystemExit(
            f"Unknown LLM_PROVIDER {provider!r}: use bedrock, anthropic or openai"
        )

    model_name = client.model or OPENAI_DEFAULT_MODEL
    runtime = LLMRuntime(model=LLMTransport(client).model(model_name))
    return Graphiti(graph_driver=driver, llm_runtime=runtime, embedder=embedder, **extra)
