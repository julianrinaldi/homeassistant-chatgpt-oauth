"""Exercise public API and mixed connections with Home Assistant's HTTP mock."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol

from custom_components.openai_oauth_conversation.client import ChatGPTOAuthClient
from custom_components.openai_oauth_conversation.const import (
    CONF_ACCOUNT_ID,
    CONF_API_IMAGE_MODEL,
    CONF_API_KEY,
    CONF_CONNECTION_MODE,
    CONF_IMAGE_MODEL,
    CONF_MODEL,
    CONNECTION_API,
    CONNECTION_OAUTH,
    CONNECTION_OAUTH_API_IMAGES,
)
from custom_components.openai_oauth_conversation.exceptions import (
    AuthenticationError,
    ChatGPTOAuthError,
)

API = "https://api.openai.com/v1"
CODEX = "https://chatgpt.com/backend-api/codex"
KEY = "sk-proj-only-a-synthetic-test-value"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
PROMPT = {"type": "input_text", "text": "Draw a lake"}
ANSWER = {
    "type": "message",
    "role": "assistant",
    "phase": "final_answer",
    "content": [{"type": "output_text", "text": "Ready"}],
}


def _client(hass, mode=CONNECTION_API):
    # Both credentials can exist when reconfiguring an existing OAuth account.
    entry = SimpleNamespace(
        data={
            CONF_ACCOUNT_ID: "oauth-account",
            CONF_CONNECTION_MODE: mode,
            CONF_API_KEY: KEY,
            CONF_MODEL: "gpt-6.3-astra",
            CONF_IMAGE_MODEL: "gpt-image-2.6-flare",
            CONF_API_IMAGE_MODEL: "gpt-image-2.6-sunburst",
        }
    )
    client = ChatGPTOAuthClient(hass, entry)
    client.token_manager.async_get_access_token = AsyncMock(return_value="oauth-token")
    return client


def _sse(*items):
    event = {"type": "response.completed", "response": {"output": list(items)}}
    return f"data: {json.dumps(event)}\n\n"


def _assert_api_call(call, path):
    _method, url, body, headers = call
    assert str(url) == f"{API}/{path}"
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert not {name.lower() for name in headers} & {
        "chatgpt-account-id",
        "version",
        "originator",
        "x-codex-image-turn-id",
        "x-openai-internal-codex-responses-lite",
    }
    assert "oauth-token" not in str(headers)
    assert KEY not in str(body)


@pytest.mark.parametrize("status", [200, 401, 403])
async def test_validate_key_only_lists_models(hass, aioclient_mock, status):
    client = _client(hass)
    aioclient_mock.get(
        f"{API}/models",
        status=status,
        json={"object": "list", "data": [{"id": client.model}]}
        if status == 200
        else {"error": {"message": f"Rejected key {KEY}"}},
    )
    if status == 200:
        await client.async_test_connection()
    else:
        with pytest.raises(AuthenticationError) as caught:
            await client.async_validate_api_key()
        assert KEY not in str(caught.value)
    assert aioclient_mock.call_count == 1
    assert aioclient_mock.mock_calls[0][0].upper() == "GET"
    _assert_api_call(aioclient_mock.mock_calls[0], "models")
    client.token_manager.async_get_access_token.assert_not_awaited()


async def test_api_text_without_oauth(hass, aioclient_mock):
    client = _client(hass)
    del client.entry.data[CONF_ACCOUNT_ID]
    aioclient_mock.post(f"{API}/responses", text=_sse(ANSWER))
    result = await client.async_create_response(
        model=client.model, instructions="Help.", content=[PROMPT]
    )
    assert result.text == "Ready"
    (call,) = aioclient_mock.mock_calls
    _assert_api_call(call, "responses")
    payload = json.loads(call[2])
    assert payload["model"] == "gpt-6.3-astra"
    assert payload["instructions"] == "Help."
    assert payload["store"] is False
    client.token_manager.async_get_access_token.assert_not_awaited()


@pytest.mark.parametrize("key", [None, "bad\r\nvalue"])
async def test_invalid_key_stops_before_request(hass, aioclient_mock, key):
    client = _client(hass)
    client.entry.data[CONF_API_KEY] = key
    with pytest.raises(AuthenticationError):
        await client.async_create_response(
            model=client.model, instructions="Help.", content=[PROMPT]
        )
    assert aioclient_mock.call_count == 0
    client.token_manager.async_get_access_token.assert_not_awaited()


@pytest.mark.parametrize("mode", [CONNECTION_API, CONNECTION_OAUTH_API_IMAGES])
@pytest.mark.parametrize("edit", [True, False])
async def test_api_renderer_and_reference_images(hass, aioclient_mock, mode, edit):
    client = _client(hass, mode)
    path = "images/edits" if edit else "images/generations"
    aioclient_mock.post(f"{API}/{path}", json={"data": [{"b64_json": PNG}]})
    content = [PROMPT]
    url = f"data:image/png;base64,{PNG}"
    if edit:
        content.append({"type": "input_image", "image_url": url})
    image = await client.async_create_image_response(
        model=client.model, content=content
    )
    assert (image.mime_type, image.width, image.height) == ("image/png", 1, 1)
    (call,) = aioclient_mock.mock_calls
    _assert_api_call(call, path)
    payload = json.loads(call[2])
    assert payload["model"] == "gpt-image-2.6-sunburst"
    assert payload["prompt"] == PROMPT["text"]
    assert payload.get("images") == ([{"image_url": url}] if edit else None)
    client.token_manager.async_get_access_token.assert_not_awaited()


@pytest.mark.parametrize("mode", [CONNECTION_API, CONNECTION_OAUTH_API_IMAGES])
async def test_assist_tool_roundtrip_uses_only_selected_provider(
    hass, aioclient_mock, mode
):
    client = _client(hass, mode)
    use_api = mode == CONNECTION_API
    url = f"{API if use_api else CODEX}/responses"
    reason = {
        "type": "reasoning",
        "id": "rs_example",
        "summary": [],
        "encrypted_content": "opaque",
    }
    call = {
        "type": "function_call",
        "name": "ReadState",
        "call_id": "one",
        "arguments": "{}",
    }
    first = aioclient_mock.request("post", url, text=_sse(reason, call))
    last = aioclient_mock.request("post", url, text=_sse(ANSWER))
    replies = iter([first, last])

    async def next_response(*_args):
        return next(replies)

    first.side_effect = next_response
    api = SimpleNamespace(
        tools=[
            SimpleNamespace(
                name="ReadState", description="Read", parameters=vol.Schema({})
            )
        ],
        custom_serializer=None,
        async_call_tool=AsyncMock(return_value={"light": "off"}),
    )
    result = await client.async_create_tool_response(
        model=client.model,
        instructions="Help.",
        user_text="Check",
        llm_api=api,
    )
    assert result.text == "Ready"
    api.async_call_tool.assert_awaited_once()
    assert aioclient_mock.call_count == 2
    for request in aioclient_mock.mock_calls:
        payload = json.loads(request[2])
        assert payload["store"] is False
        if use_api:
            _assert_api_call(request, "responses")
            assert payload["tools"][0]["name"] == "ReadState"
            assert payload["reasoning"] == {"effort": "low"}
        else:
            assert KEY not in str(request)
            assert request[3]["Authorization"] == "Bearer oauth-token"
            assert request[3]["ChatGPT-Account-ID"] == "oauth-account"
            assert payload["input"][0]["type"] == "additional_tools"
    history = json.loads(aioclient_mock.mock_calls[1][2])["input"]
    assert [
        item.get("call_id") for item in history if item["type"] == "function_call"
    ] == ["one"]
    assert history[-1]["type"] == "function_call_output"
    assert json.loads(history[-1]["output"]) == {"light": "off"}
    if use_api:
        assert history[-3]["encrypted_content"] == "opaque"
        client.token_manager.async_get_access_token.assert_not_awaited()


@pytest.mark.parametrize(
    ("mode", "status"),
    [
        (CONNECTION_API, 401),
        (CONNECTION_API, 403),
        (CONNECTION_OAUTH_API_IMAGES, 401),
        (CONNECTION_OAUTH_API_IMAGES, 403),
        (CONNECTION_OAUTH, 403),
    ],
)
async def test_rejection_never_changes_provider_or_exposes_credentials(
    hass, aioclient_mock, mode, status, caplog
):
    client = _client(hass, mode)
    use_api = mode != CONNECTION_OAUTH
    url = f"{API if use_api else CODEX}/images/generations"
    aioclient_mock.post(
        url, status=status, json={"error": {"message": f"Invalid key {KEY}"}}
    )
    with pytest.raises(ChatGPTOAuthError) as caught:
        await client.async_create_image_response(model=client.model, content=[PROMPT])
    assert aioclient_mock.call_count == 1
    assert KEY not in str(caught.value) + caplog.text
    if use_api:
        client.token_manager.async_get_access_token.assert_not_awaited()
    else:
        assert KEY not in str(aioclient_mock.mock_calls[0])


async def test_connection_switch_cannot_move_a_tool_followup_to_paid_api(
    hass, aioclient_mock
):
    """An in-flight OAuth tool loop must not send its history to a new provider."""
    client = _client(hass, CONNECTION_OAUTH)
    call = {
        "type": "function_call",
        "name": "ReadState",
        "call_id": "one",
        "arguments": "{}",
    }
    aioclient_mock.post(f"{CODEX}/responses", text=_sse(call))

    async def switch_connection(_tool):
        client.entry.data[CONF_CONNECTION_MODE] = CONNECTION_API
        return {"light": "off"}

    api = SimpleNamespace(
        tools=[
            SimpleNamespace(
                name="ReadState", description="Read", parameters=vol.Schema({})
            )
        ],
        custom_serializer=None,
        async_call_tool=switch_connection,
    )
    with pytest.raises(ChatGPTOAuthError, match="connection changed"):
        await client.async_create_tool_response(
            model=client.model, instructions="Help.", user_text="Check", llm_api=api
        )
    assert aioclient_mock.call_count == 1


async def test_api_structured_rejection_preserves_local_validation(
    hass, aioclient_mock, caplog
):
    """A rejected strict schema falls back once, on the same API connection."""
    client = _client(hass)
    url = f"{API}/responses"
    first = aioclient_mock.request(
        "post",
        url,
        status=400,
        json={"error": {"param": "text.format.schema", "message": KEY}},
    )
    answer = {
        **ANSWER,
        "content": [{"type": "output_text", "text": '{"answer":"Ready"}'}],
    }
    last = aioclient_mock.request("post", url, text=_sse(answer))
    replies = iter([first, last])

    async def next_response(*_args):
        return next(replies)

    first.side_effect = next_response
    result = await client.async_create_data_response(
        model=client.model,
        instructions="Help.",
        content=[PROMPT],
        structure_name="Test",
        structure=vol.Schema({vol.Required("answer"): str}),
    )
    assert result.data == {"answer": "Ready"}
    assert KEY not in caplog.text
    first_request, retry = aioclient_mock.mock_calls
    assert json.loads(first_request[2])["text"]["format"]["type"] == "json_schema"
    assert "text" not in json.loads(retry[2])
    client.token_manager.async_get_access_token.assert_not_awaited()
