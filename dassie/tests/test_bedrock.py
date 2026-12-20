import asyncio

import pytest
from botocore.exceptions import ClientError
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.llm_client.errors import RateLimitError
from graphiti_core.prompts.extract_nodes import ExtractedEntities
from graphiti_core.prompts.models import Message
from pydantic import BaseModel

from dassie.bedrock import (
    BedrockConverseClient,
    converse_messages,
    inline_refs,
    output_ceiling,
    tool_for,
)


class Topic(BaseModel):
    topic: str


class StubBedrock:
    """Answers converse() with queued responses and records the requests."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def converse(self, **request):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def tool_reply(payload, tokens=(10, 5)):
    return {
        "output": {"message": {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t", "name": "x", "input": payload}}]}},
        "stopReason": "tool_use",
        "usage": {"inputTokens": tokens[0], "outputTokens": tokens[1]},
    }


def client(stub, model="eu.amazon.nova-2-lite-v1:0"):
    return BedrockConverseClient(LLMConfig(model=model), "eu-west-1", client=stub)


def ask(llm, response_model=Topic):
    return asyncio.run(llm.generate_response(
        [Message(role="system", content="Be brief."), Message(role="user", content="Neo4j adds vector indexes.")],
        response_model=response_model,
    ))


def has_ref(node):
    if isinstance(node, dict):
        return "$ref" in node or "$defs" in node or any(has_ref(v) for v in node.values())
    if isinstance(node, list):
        return any(has_ref(v) for v in node)
    return False


def test_inline_refs_removes_defs_from_graphiti_schemas():
    schema = ExtractedEntities.model_json_schema()
    assert has_ref(schema)
    inlined = inline_refs(schema)
    assert not has_ref(inlined)
    assert inlined["properties"]["extracted_entities"]["items"]["properties"]["name"]["type"] == "string"


def test_converse_messages_splits_system_and_joins_consecutive_turns():
    system, turns = converse_messages([
        Message(role="system", content="sys"),
        Message(role="user", content="one"),
        Message(role="user", content="retry: fix it"),
    ])
    assert system == [{"text": "sys"}]
    assert turns == [{"role": "user", "content": [{"text": "one"}, {"text": "retry: fix it"}]}]


def test_tool_for_without_model_is_generic():
    tool, name = tool_for(None)
    assert name == "generic_json_output"
    assert tool["toolSpec"]["inputSchema"]["json"]["type"] == "object"


def test_output_ceiling_only_for_short_output_models():
    assert output_ceiling("eu.amazon.nova-pro-v1:0") == 10_000
    assert output_ceiling("eu.amazon.nova-2-lite-v1:0") is None


def test_forces_the_response_tool_and_counts_tokens():
    stub = StubBedrock(tool_reply({"topic": "vector indexes"}))
    llm = client(stub, "eu.amazon.nova-pro-v1:0")
    assert ask(llm) == {"topic": "vector indexes"}
    request = stub.requests[0]
    assert request["modelId"] == "eu.amazon.nova-pro-v1:0"
    assert request["toolConfig"]["toolChoice"] == {"tool": {"name": "Topic"}}
    assert request["system"][0]["text"].startswith("Be brief.")
    assert request["inferenceConfig"] == {"maxTokens": 10_000, "temperature": 0}
    usage = llm.token_tracker.get_total_usage()
    assert (usage.input_tokens, usage.output_tokens) == (10, 5)


def test_invalid_answer_is_sent_back_with_the_error():
    stub = StubBedrock(tool_reply({"wrong": 1}), tool_reply({"topic": "ok"}))
    assert ask(client(stub)) == {"topic": "ok"}
    retry_turn = stub.requests[1]["messages"][-1]
    assert retry_turn["role"] == "user" and len(retry_turn["content"]) == 2
    assert "invalid" in retry_turn["content"][1]["text"]


def test_text_answer_with_json_is_accepted():
    reply = {"output": {"message": {"content": [{"text": 'Here: {"topic": "t"}'}]}}, "stopReason": "end_turn", "usage": {}}
    assert ask(client(StubBedrock(reply))) == {"topic": "t"}


def test_throttling_becomes_rate_limit_error():
    throttled = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Converse")
    with pytest.raises(RateLimitError):
        ask(client(StubBedrock(throttled)))


def test_build_graphiti_picks_converse_for_nova(monkeypatch):
    monkeypatch.setenv("NEO4J_URI", "neo4j://localhost:7687")
    monkeypatch.setenv("NEO4J_PASSWORD", "x")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "dummy")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "dummy")
    monkeypatch.setenv("LLM_PROVIDER", "bedrock")
    monkeypatch.setenv("LLM_MODEL", "eu.amazon.nova-2-lite-v1:0")
    from dassie.graph import build_graphiti

    assert isinstance(build_graphiti().llm_client, BedrockConverseClient)
