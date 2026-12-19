"""Amazon Bedrock pieces for Graphiti: an embedder and a reranker stand-in.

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
import json
from collections.abc import Iterable

import boto3
from graphiti_core.cross_encoder.client import CrossEncoderClient
from graphiti_core.embedder.client import EmbedderClient, EmbedderConfig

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
