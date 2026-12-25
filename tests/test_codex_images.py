"""Exercise standalone Images through the signed-in Codex client."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

from homeassistant.components import ai_task, conversation
import pytest

from custom_components.openai_oauth_conversation import codex_images
from custom_components.openai_oauth_conversation.ai_task import ChatGPTOAuthTaskEntity
from custom_components.openai_oauth_conversation.client import ChatGPTOAuthClient
from custom_components.openai_oauth_conversation.const import (
    CONF_ACCOUNT_ID,
    CONF_IMAGE_MODEL,
    CONF_MODEL,
    DOMAIN,
)
from custom_components.openai_oauth_conversation.exceptions import (
    AuthenticationError,
    RateLimitError,
    RequestValidationError,
    ResponseParseError,
)
from custom_components.openai_oauth_conversation.image_models import CODEX_IMAGE_MODELS

from . import MockConfigEntry

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
)
B64 = base64.b64encode(PNG).decode("ascii")
IMAGE = {"data": [{"b64_json": B64, "revised_prompt": "Revised"}]}
PROMPT = {"type": "input_text", "text": "Draw a café 🏠"}


def _response(data=IMAGE, status=200):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()

    async def iter_chunked(_size):
        yield body[:1]
        yield body[1:]

    return SimpleNamespace(
        status=status,
        headers={"x-request-id": "id-123"},
        content=SimpleNamespace(iter_chunked=iter_chunked),
        release=Mock(),
    )


def _client(hass, *responses, image_model="gpt-image-2.6-flare"):
    entry = SimpleNamespace(
        data={
            CONF_ACCOUNT_ID: "test-account",
            CONF_MODEL: "gpt-6.3-astra",
            CONF_IMAGE_MODEL: image_model,
        }
    )
    client = ChatGPTOAuthClient(
        hass, entry, session=SimpleNamespace(post=AsyncMock(side_effect=responses))
    )
    client.token_manager = SimpleNamespace(
        async_get_access_token=AsyncMock(side_effect=["first", "new"]),
        async_start_reauth=AsyncMock(),
    )
    return client


@pytest.mark.parametrize("model", CODEX_IMAGE_MODELS)
@pytest.mark.parametrize("count", [0, 10])
async def test_images_wire_payload_and_result(hass, model, count):
    response = _response()
    client = _client(hass, response, image_model=model)
    urls = [f"data:image/png;base64,{B64}" for _ in range(count)]
    result = await client.async_create_image_response(
        model=client.model,
        content=[PROMPT, *({"type": "input_image", "image_url": url} for url in urls)],
    )
    assert (result.image_data, result.width, result.height) == (PNG, 1, 1)
    assert result.revised_prompt == "Revised"
    assert result.mime_type == "image/png"
    client.session.post.assert_awaited_once()
    call = client.session.post.await_args
    path = "edits" if count else "generations"
    assert call.args == (f"https://chatgpt.com/backend-api/codex/images/{path}",)
    assert call.kwargs["allow_redirects"] is False
    headers = call.kwargs["headers"]
    assert headers["Authorization"] == "Bearer first"
    assert headers["ChatGPT-Account-ID"] == "test-account"
    assert headers["Accept"] == "application/json"
    assert "X-OpenAI-Internal-Codex-Responses-Lite" not in headers
    assert UUID(headers["x-codex-image-turn-id"]).version == 4
    assert call.kwargs["data"].isascii()
    payload = json.loads(call.kwargs["data"])
    expected = {
        "model": model,
        "prompt": PROMPT["text"],
        "n": 1,
        "quality": "auto",
        "size": "auto",
        "output_format": "png",
    }
    if count:
        expected["images"] = [{"image_url": url} for url in urls]
    assert payload == expected
    response.release.assert_called_once()


async def test_refresh_preserves_turn_and_image_model(hass):
    expired = _response(status=401)
    client = _client(hass, expired, _response({**IMAGE, "model": "reported"}))
    result = await client.async_create_image_response(
        model=client.model, content=[PROMPT], image_model="gpt-image-2.6-sunburst"
    )
    assert result.model == "reported"
    first, second = client.session.post.await_args_list
    assert first.kwargs["data"] == second.kwargs["data"]
    assert json.loads(second.kwargs["data"])["model"] == "gpt-image-2.6-sunburst"
    assert client.image_model == "gpt-image-2.6-flare"
    header = "x-codex-image-turn-id"
    assert first.kwargs["headers"][header] == second.kwargs["headers"][header]
    assert second.kwargs["headers"]["Authorization"] == "Bearer new"
    expired.release.assert_called_once()
    client.token_manager.async_start_reauth.assert_not_awaited()


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, RequestValidationError),
        (403, RequestValidationError),
        (404, RequestValidationError),
        (429, RateLimitError),
        (401, AuthenticationError),
    ],
)
async def test_image_access_does_not_change_model_or_account(hass, status, error):
    response = _response({"error": {"message": "private prompt"}}, status)
    client = _client(hass, response, response)
    with pytest.raises(error) as caught:
        await client.async_create_image_response(model=client.model, content=[PROMPT])
    assert "private prompt" not in str(caught.value)
    assert caught.value.request_id == "id-123"
    assert client.session.post.await_count == (2 if status == 401 else 1)
    assert client.token_manager.async_start_reauth.await_count == int(status == 401)


@pytest.mark.parametrize(
    "body",
    [
        b"not JSON",
        {**IMAGE, "status": "failed"},
        {},
        {"data": []},
        {"data": [{"b64_json": "not-base64"}]},
        {"data": [{"b64_json": "Zm9v"}]},
        {"data": [{"b64_json": B64, "status": "failed"}]},
    ],
)
async def test_malformed_images_fail_closed(hass, body):
    client = _client(hass, _response(body))
    with pytest.raises(ResponseParseError):
        await client.async_create_image_response(model=client.model, content=[PROMPT])


async def test_image_body_bound_and_inputs(hass, monkeypatch):
    response = _response()
    client = _client(hass, response)
    for content in (
        [],
        [PROMPT, {"type": "input_image"}],
        [PROMPT] + [{"type": "input_image", "image_url": "data:img"}] * 11,
    ):
        with pytest.raises(RequestValidationError):
            await client.async_create_image_response(
                model=client.model, content=content
            )
    client.session.post.assert_not_awaited()
    monkeypatch.setattr(codex_images, "MAX_IMAGE_RESPONSE_BYTES", 12)
    with pytest.raises(ResponseParseError, match="exceeded"):
        await client.async_create_image_response(model=client.model, content=[PROMPT])
    response.release.assert_called_once()


async def test_native_image_edit_from_attachment_to_task_result(hass, tmp_path):
    """Keep HA attachment handling and the model metadata intact across the edit."""
    path = tmp_path / "reference.png"
    await hass.async_add_executor_job(path.write_bytes, PNG)
    attachment = conversation.Attachment(
        media_content_id="media-source://example/reference.png",
        mime_type="image/png",
        path=path,
    )
    task = ai_task.GenImageTask(
        name="edit", instructions="Keep this square.", attachments=[attachment]
    )
    client = _client(hass, _response(), image_model="gpt-image-2.6-sunburst")
    entry = MockConfigEntry(domain=DOMAIN, data=client.entry.data)
    entry.runtime_data = client
    entity = ChatGPTOAuthTaskEntity(entry)
    entity.hass = hass
    result = await entity._async_generate_image(
        task, conversation.ChatLog(hass, "editing", content=[])
    )
    assert isinstance(result, ai_task.GenImageTaskResult)
    assert result.image_data == PNG
    assert result.model == "gpt-image-2.6-sunburst"
    assert result.conversation_id == "editing"
    call = client.session.post.await_args
    assert call.args[0].endswith("/images/edits")
    assert json.loads(call.kwargs["data"])["images"] == [
        {"image_url": f"data:image/png;base64,{B64}"}
    ]
