"""Exercise Responses event handling with local, chunked SSE streams."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.openai_oauth_conversation.client import ChatGPTOAuthClient
from custom_components.openai_oauth_conversation.const import LOGGER
from custom_components.openai_oauth_conversation.exceptions import ResponseParseError
from custom_components.openai_oauth_conversation.sse import iter_sse_json


def _client(*turns):
    """Replace only HTTP, leaving the real SSE parser and tool loop in place."""
    client = object.__new__(ChatGPTOAuthClient)
    client.entry = SimpleNamespace(data={})
    streams = iter(turns)

    @asynccontextmanager
    async def response(*args, **kwargs):
        async def chunks():
            for event in next(streams):
                wire = b"data: " + json.dumps(event).encode() + b"\n\n"
                yield wire[:11]
                yield wire[11:]

        yield SimpleNamespace(content=SimpleNamespace(iter_any=chunks))

    client._async_response = response
    return client


def _message(text, phase):
    return {
        "type": "message",
        "phase": phase,
        "content": [{"type": "output_text", "text": text}],
    }


def _call(name):
    return {"type": "function_call", "name": name, "call_id": name, "arguments": "{}"}


def _completed(*items):
    return {"type": "response.completed", "response": {"output": list(items)}}


@pytest.mark.parametrize("with_deltas", [False, True])
async def test_final_answer_excludes_commentary_and_its_sources(with_deltas):
    progress = _message("Working…", "commentary")
    progress["content"][0]["annotations"] = [
        {"type": "url_citation", "url": "https://example.org/progress"}
    ]
    answer = _message('{"count":1}', "final_answer")
    events = []
    for index, item in enumerate([progress, answer]):
        if with_deltas:
            events.append(
                {
                    "type": "response.output_text.delta",
                    "output_index": index,
                    "delta": item["content"][0]["text"][:3],
                }
            )
        events.append(
            {"type": "response.output_item.done", "output_index": index, "item": item}
        )
    events.append(_completed(progress, answer))
    result = await _client(events)._async_collect_turn({}, responses_lite=False)
    assert json.loads(result.text) == {"count": 1}
    assert not result.citations


async def test_only_final_answer_streamed_citations_are_attached():
    annotations = [
        {
            "type": "response.output_text.annotation.added",
            "output_index": index,
            "annotation": {
                "type": "url_citation",
                "url": f"https://example.org/{index}",
            },
        }
        for index in (0, 1)
    ]
    client = _client(
        [
            *annotations,
            _completed(
                _message("Checking…", "commentary"), _message("Here.", "final_answer")
            ),
        ]
    )
    result = await client._async_collect_turn({}, responses_lite=False)
    assert [citation.url for citation in result.citations] == ["https://example.org/1"]


async def test_progress_before_second_call_does_not_finish_assist():
    first = _call("ReadState")
    api = SimpleNamespace(
        tools=[], async_call_tool=AsyncMock(return_value={"success": True})
    )
    client = _client(
        [{"type": "response.output_item.done", "item": first}, _completed(first)],
        [_completed(_message("Checking…", "commentary"), _call("ReadEnergy"))],
        [_completed(_message("Finished.", "final_answer"))],
    )
    answer = await client.async_create_tool_response(
        model="gpt-6-sol", instructions="Help.", user_text="Check both", llm_api=api
    )
    assert answer.text == "Finished."
    assert [call.args[0].tool_name for call in api.async_call_tool.await_args_list] == [
        "ReadState",
        "ReadEnergy",
    ]


@pytest.mark.parametrize(
    "tail",
    [
        [],
        [{"type": "response.cancelled", "message": "Cancelled"}],
        [_completed(dict(_call("ReadState"), status="incomplete"))],
        [{"type": "response.completed", "response": {"status": "failed"}}],
    ],
)
async def test_unconfirmed_tool_calls_are_never_run(tail):
    api = SimpleNamespace(tools=[], async_call_tool=AsyncMock())
    client = _client(
        [{"type": "response.output_item.done", "item": _call("ReadState")}, *tail]
    )
    with pytest.raises(ResponseParseError):
        await client.async_create_tool_response(
            model="gpt-6-sol",
            instructions="Help.",
            user_text="Check state",
            llm_api=api,
        )
    api.async_call_tool.assert_not_awaited()


async def test_legacy_stream_preserves_distinct_parts_without_duplicate_deltas():
    client = _client(
        [
            {"type": "response.output_text.delta", "content_index": 0, "delta": "One"},
            {"type": "response.output_text.done", "content_index": 0, "text": "One "},
            {"type": "response.output_text.done", "content_index": 1, "text": "two"},
        ]
    )
    result = await client._async_collect_turn({}, responses_lite=True)
    assert result.text == "One two"


async def test_commentary_item_does_not_hide_a_delta_only_answer():
    client = _client(
        [
            {
                "type": "response.output_text.delta",
                "output_index": 0,
                "delta": "Working…",
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": _message("Working…", "commentary"),
            },
            {"type": "response.output_text.delta", "output_index": 1, "delta": "Done."},
            {"type": "response.completed"},
        ]
    )
    result = await client._async_collect_turn({}, responses_lite=False)
    assert result.text == "Done."


async def test_failure_without_message_never_quotes_the_response():
    client = _client(
        [{"type": "response.failed", "response": {"instructions": "private prompt"}}]
    )
    with pytest.raises(ResponseParseError) as exc:
        await client._async_collect_turn({}, responses_lite=False)
    assert "private prompt" not in str(exc.value)
    assert "instructions" not in str(exc.value)


async def test_invalid_stream_event_does_not_log_private_contents(caplog):
    async def chunks():
        yield b'data: {"delta":"private answer"\n\ndata: [DONE]\n\n'

    response = SimpleNamespace(content=SimpleNamespace(iter_any=chunks))
    with caplog.at_level(logging.DEBUG, logger=LOGGER.name):
        assert [event async for event in iter_sse_json(response)] == []
    assert "private answer" not in caplog.text
    assert caplog.text.count("non-JSON SSE payload") == 1


async def test_in_progress_image_cannot_mask_generation_failure(hass):
    client = _client(
        [
            {
                "type": "response.output_item.added",
                "item": {
                    "type": "image_generation_call",
                    "status": "in_progress",
                    "result": "iVBORw0KGgo=",
                },
            },
            {
                "type": "response.failed",
                "response": {"error": {"message": "Image failed"}},
            },
        ]
    )
    client.hass = hass
    with pytest.raises(ResponseParseError, match="Image failed"):
        await client.async_create_image_response(
            model="gpt-6-sol",
            image_model="gpt-image-2.5",
            content=[{"type": "input_text", "text": "Draw a cat"}],
        )
