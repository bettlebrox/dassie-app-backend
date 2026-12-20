"""Amazon Bedrock pieces for Graphiti: a Converse LLM client, an embedder and a
reranker stand-in.

BedrockConverseClient runs Graphiti on any Bedrock model that supports forced tool
use through the Converse API, such as Amazon Nova.

Graphiti ships no Bedrock embedder, so BedrockTitanEmbedder calls Amazon Titan
Text Embeddings V2 through boto3. Credentials come from the usual AWS chain
(env vars, profile, or the Lambda role); no API key is involved.

PassthroughReranker replaces Graphiti's default reranker, which calls OpenAI.
Graphiti's default search (reciprocal rank fusion) never calls a reranker; this
one only matters for search recipes that ask for cross-encoder reranking, and
it keeps the order it is given.
"""

from __future__ import annotations

import asyncio
import copy
import json
import typing
from collections.abc import Iterable

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from graphiti_core.cross_encoder.client import CrossEncoderClient
from graphiti_core.embedder.client import EmbedderClient, EmbedderConfig
from graphiti_core.llm_client.anthropic_client import AnthropicClient
from graphiti_core.llm_client.config import LLMConfig, ModelSize
from graphiti_core.llm_client.errors import RateLimitError, RefusalError
from graphiti_core.prompts.models import Message
from pydantic import BaseModel

DEFAULT_EMBEDDING_MODEL = "amazon.titan-embed-text-v2:0"
# Titan V2 accepts 256, 512 or 1024 dimensions; Graphiti's EMBEDDING_DIM defaults to 1024.
TITAN_DIMENSIONS = (256, 512, 1024)
# Titan V2 takes one text per request, so batches run as parallel requests.
MAX_CONCURRENT_REQUESTS = 8


class BedrockTitanEmbedder(EmbedderClient):
    def __init__(
        self,
        region: str,
        model_id: str = DEFAULT_EMBEDDING_MODEL,
        config: EmbedderConfig | None = None,
        client=None,
    ) -> None:
        self.config = config or EmbedderConfig()
        if self.config.embedding_dim not in TITAN_DIMENSIONS:
            raise ValueError(
                f"EMBEDDING_DIM={self.config.embedding_dim}: Titan V2 supports {TITAN_DIMENSIONS}"
            )
        self.model_id = model_id
        self.client = client or boto3.client("bedrock-runtime", region_name=region)
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    def request_body(self, text: str) -> str:
        return json.dumps(
            {"inputText": text, "dimensions": self.config.embedding_dim, "normalize": True}
        )

    def _embed_sync(self, text: str) -> list[float]:
        response = self.client.invoke_model(
            modelId=self.model_id,
            body=self.request_body(text),
            contentType="application/json",
            accept="application/json",
        )
        return json.loads(response["body"].read())["embedding"]

    async def _embed(self, text: str) -> list[float]:
        async with self._semaphore:
            return await asyncio.to_thread(self._embed_sync, text)

    async def create(
        self, input_data: str | list[str] | Iterable[int] | Iterable[Iterable[int]]
    ) -> list[float]:
        if isinstance(input_data, str):
            text = input_data
        elif isinstance(input_data, list) and input_data and isinstance(input_data[0], str):
            text = input_data[0]
        else:
            raise TypeError("BedrockTitanEmbedder embeds text only, not token ids")
        return await self._embed(text)

    async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
        return list(await asyncio.gather(*(self._embed(text) for text in input_data_list)))


class PassthroughReranker(CrossEncoderClient):
    """Keeps the incoming order, with descending scores. No model call."""

    async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
        count = len(passages)
        return [(passage, (count - i) / count) for i, passage in enumerate(passages)]


# Output-token ceilings for models that accept less than Graphiti's default (16384).
MAX_OUTPUT_TOKENS = {
    "amazon.nova-micro-v1": 10_000,
    "amazon.nova-lite-v1": 10_000,
    "amazon.nova-pro-v1": 10_000,
}
GENERIC_TOOL = "generic_json_output"


def inline_refs(schema: dict) -> dict:
    """Pydantic puts nested models under $defs and points at them with $ref. Not every
    Bedrock model resolves those, so copy each definition in where it is used."""
    defs = schema.get("$defs", {})

    def resolve(node, seen: tuple[str, ...] = ()):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.removeprefix("#/$defs/")
                if name in seen:  # recursive model: leave it open
                    return {"type": "object"}
                merged = {**copy.deepcopy(defs[name]), **{k: v for k, v in node.items() if k != "$ref"}}
                return resolve(merged, seen + (name,))
            return {k: resolve(v, seen) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(v, seen) for v in node]
        return node

    return resolve(schema)


def converse_messages(messages: list[Message]) -> tuple[list[dict], list[dict]]:
    """Graphiti messages to Converse (system, messages). Converse wants turns to
    alternate, and Graphiti's retries append a second user message, so consecutive
    messages from one role are joined into one turn."""
    system = [{"text": messages[0].content}] if messages and messages[0].role == "system" else []
    turns: list[dict] = []
    for message in messages[1 if system else 0:]:
        role = "assistant" if message.role == "assistant" else "user"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].append({"text": message.content})
        else:
            turns.append({"role": role, "content": [{"text": message.content}]})
    return system, turns


def tool_for(response_model: type[BaseModel] | None) -> tuple[dict, str]:
    if response_model is None:
        name, description = GENERIC_TOOL, "Output data in JSON format"
        schema = {"type": "object", "additionalProperties": True}
    else:
        schema = inline_refs(response_model.model_json_schema())
        name = response_model.__name__
        description = schema.get("description") or f"Extract {name} information"
    return {"toolSpec": {"name": name, "description": description, "inputSchema": {"json": schema}}}, name


def output_ceiling(model_id: str) -> int | None:
    for prefix, ceiling in MAX_OUTPUT_TOKENS.items():
        if prefix in model_id:
            return ceiling
    return None


class BedrockConverseClient(AnthropicClient):
    """Graphiti LLM client for Bedrock's Converse API.

    It inherits Graphiti's Claude client for everything but the model call: the
    validation retries (an invalid answer is sent back with the error), token
    counting and tracing. The call itself forces the one tool whose input schema
    is the response model, as Graphiti does with Claude.
    """

    def __init__(self, config: LLMConfig, region: str, client=None) -> None:
        bedrock = client or boto3.client(
            "bedrock-runtime",
            region_name=region,
            # Graphiti runs up to 20 calls at once; adaptive retries ride out throttling.
            config=Config(max_pool_connections=32, retries={"mode": "adaptive", "max_attempts": 8}),
        )
        super().__init__(config=config, client=bedrock)

    def _converse_sync(self, request: dict) -> dict:
        return self.client.converse(**request)

    async def _generate_response(
        self,
        messages: list[Message],
        response_model: type[BaseModel] | None = None,
        max_tokens: int | None = None,
        model_size: ModelSize = ModelSize.medium,
        *,
        model: str | None = None,
    ) -> tuple[dict[str, typing.Any], int, int]:
        model_id = model or self.model
        max_tokens = max_tokens or self.max_tokens
        ceiling = output_ceiling(model_id)
        if ceiling:
            max_tokens = min(max_tokens, ceiling)
        system, turns = converse_messages(messages)
        tool, tool_name = tool_for(response_model)
        request = {
            "modelId": model_id,
            "messages": turns,
            "toolConfig": {"tools": [tool], "toolChoice": {"tool": {"name": tool_name}}},
            # Amazon recommends greedy decoding for Nova tool use.
            "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0},
        }
        if system:
            request["system"] = system
        try:
            result = await asyncio.to_thread(self._converse_sync, request)
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "")
            if code in ("ThrottlingException", "ServiceQuotaExceededException"):
                raise RateLimitError(str(error)) from error
            raise
        usage = result.get("usage", {})
        input_tokens, output_tokens = usage.get("inputTokens", 0), usage.get("outputTokens", 0)
        if result.get("stopReason") in ("guardrail_intervened", "content_filtered"):
            raise RefusalError(f"Bedrock stopped the response: {result['stopReason']}")
        content = result["output"]["message"]["content"]
        for block in content:
            if "toolUse" in block:
                return block["toolUse"]["input"], input_tokens, output_tokens
        for block in content:
            if "text" in block:
                return self._extract_json_from_text(block["text"]), input_tokens, output_tokens
        raise ValueError(f"No structured output in the model response: {content}")
