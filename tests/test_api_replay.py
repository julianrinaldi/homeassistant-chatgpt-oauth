"""Stateless public Responses API replay for Home Assistant tools."""

from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol

from custom_components.openai_oauth_conversation.client import ChatGPTOAuthClient
from custom_components.openai_oauth_conversation.const import (
    CONF_CONNECTION_MODE,
    CONNECTION_API,
)
from custom_components.openai_oauth_conversation.responses import ChatGPTTurn


def _call(call_id: str):
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": "ReadState",
        "arguments": json.dumps({"name": call_id}),
    }


@pytest.mark.parametrize("full_output", [False, True])
def test_replay_preserves_completed_output_order_and_phase(full_output):
    items = [
        {
            "type": "reasoning",
            "id": "rs_1",
            "encrypted_content": "opaque-value",
            "content": [{"type": "reasoning_text", "text": "private"}],
            "summary": [{"type": "summary_text", "text": "private"}],
        },
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": "Checking…"}],
        },
        _call("kitchen"),
        {
            "type": "web_search_call",
            "id": "ws_1",
            "status": "completed",
            "action": {"type": "search", "queries": ["local weather"]},
        },
        _call("office"),
    ]
    events = [
        {
            "type": "response.output_item.added",
            "item": {**items[0], "encrypted_content": "unfinished"},
            "output_index": 0,
        },
        *[
            {"type": "response.output_item.done", "item": items[i], "output_index": i}
            for i in (1, 0, 2, 3, 4)
        ],
    ]
    output = deepcopy(items) if full_output else []
    if full_output:
        output[0].pop("encrypted_content")
    events.append({"type": "response.completed", "response": {"output": output}})
    original = deepcopy(events)
    turn = ChatGPTTurn.from_events(events)
    replay = turn.api_tool_history()
    assert replay == [
        {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [],
            "encrypted_content": "opaque-value",
        },
        {
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "content": "Checking…",
        },
        {
            "type": "function_call",
            "call_id": "kitchen",
            "name": "ReadState",
            "arguments": '{"name":"kitchen"}',
        },
        {
            "type": "web_search_call",
            "id": "ws_1",
            "status": "completed",
            "action": {"type": "search", "queries": ["local weather"]},
        },
        {
            "type": "function_call",
            "call_id": "office",
            "name": "ReadState",
            "arguments": '{"name":"office"}',
        },
    ]
    assert turn.text == ""
    assert events == original


def test_replay_skips_unusable_items_and_deduplicates_calls():
    call = _call("hall")
    output = [
        {"type": "reasoning", "id": "rs_1", "summary": [{"text": "private"}]},
        {"type": "reasoning", "id": "rs_2", "encrypted_content": "opaque"},
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "output_text", "text": "untrusted"}],
        },
        {"type": "function_call_output", "call_id": "hall", "output": "untrusted"},
        {"type": "web_search_call", "id": "invalid", "status": "completed"},
        call,
        {**call, "name": "OtherTool"},
    ]
    turn = ChatGPTTurn.from_events(
        [{"type": "response.completed", "response": {"output": output}}]
    )
    reasoning, invocation = turn.api_tool_history()
    assert reasoning["encrypted_content"] == "opaque"
    assert invocation["name"] == "ReadState"
    assert invocation["call_id"] == "hall"
    turn.raw_events.clear()
    assert turn.api_tool_history() == []


async def test_data_task_replays_api_output_before_all_tool_results(hass):
    """Keep each result paired to its call after replaying the entire turn."""
    client = ChatGPTOAuthClient(
        hass, SimpleNamespace(data={CONF_CONNECTION_MODE: CONNECTION_API})
    )
    output = [
        {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"},
        _call("kitchen"),
        _call("office"),
    ]
    client._async_collect_turn = AsyncMock(
        side_effect=[
            ChatGPTTurn.from_events(
                [{"type": "response.completed", "response": {"output": output}}]
            ),
            ChatGPTTurn(text="Both off.", function_calls=[], raw_events=[]),
        ]
    )
    api = SimpleNamespace(
        tools=[
            SimpleNamespace(
                name="ReadState",
                description="Read",
                parameters=vol.Schema({"name": str}),
            )
        ],
        custom_serializer=None,
        async_call_tool=AsyncMock(return_value={"state": "off"}),
    )
    response = await client.async_create_data_response(
        model="gpt-6.3-astra",
        instructions="Check both rooms.",
        content=[{"type": "input_text", "text": "Lights?"}],
        structure_name="lights",
        structure=None,
        llm_api=api,
    )
    assert response.data == "Both off."
    payload = client._async_collect_turn.await_args.args[0]
    assert payload["store"] is False
    assert "reasoning.encrypted_content" in payload["include"]
    assert [(item["type"], item.get("call_id")) for item in payload["input"]] == [
        ("message", None),
        ("reasoning", None),
        ("function_call", "kitchen"),
        ("function_call", "office"),
        ("function_call_output", "kitchen"),
        ("function_call_output", "office"),
    ]
