"""Shared generation and editing payloads for Codex and Platform Images."""

from __future__ import annotations

import json
from typing import Any

import aiohttp

from .exceptions import RequestValidationError, ResponseParseError
from .responses import ChatGPTImageResponse, decode_image_item

# Includes base64 and JSON overhead. Bound decompressed bytes even for chunked
# responses without a Content-Length, as on the streamed Responses path.
MAX_IMAGE_RESPONSE_BYTES = 100 * 1024 * 1024


def build_image_payload(
    image_model: str, content: list[dict[str, Any]]
) -> dict[str, Any]:
    """Translate Home Assistant text and reference images to Images JSON."""
    instructions = []
    images = []
    for part in content:
        if part.get("type") == "input_text" and isinstance(part.get("text"), str):
            instructions.append(part["text"])
        elif (
            part.get("type") == "input_image"
            and isinstance(url := part.get("image_url"), str)
            and url
        ):
            images.append({"image_url": url})
        else:
            raise RequestValidationError(
                "Image generation expects text and valid reference images"
            )

    prompt = "\n".join(instructions).strip()
    if not prompt:
        raise RequestValidationError("Image generation requires a text prompt")
    payload: dict[str, Any] = {
        "model": image_model,
        "prompt": prompt,
        "quality": "auto",
        "size": "auto",
        "output_format": "png",
        "n": 1,
    }
    if images:
        payload["images"] = images
    return payload


async def read_image_body(response: aiohttp.ClientResponse) -> bytearray:
    """Read a bounded JSON response without blocking on individual lines."""
    body = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(body) + len(chunk) > MAX_IMAGE_RESPONSE_BYTES:
            raise ResponseParseError("ChatGPT image response exceeded 100 MB")
        body.extend(chunk)
    return body


def parse_image_body(body: bytearray) -> ChatGPTImageResponse:
    """Decode one Images result using the same validation as streamed images."""
    try:
        response = json.loads(body)
    except (ValueError, RecursionError) as err:
        raise ResponseParseError("ChatGPT returned invalid image JSON") from err
    if (
        not isinstance(response, dict)
        or response.get("error")
        or response.get("status", "completed") != "completed"
    ):
        raise ResponseParseError("ChatGPT returned an unsuccessful image response")
    data = response.get("data")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise ResponseParseError("ChatGPT returned no image data")
    item = data[0]
    image = decode_image_item(
        {
            "result": item.get("b64_json"),
            "status": item.get("status", "completed"),
            "output_format": item.get("output_format") or response.get("output_format"),
            "size": item.get("size") or response.get("size"),
            "model": item.get("model") or response.get("model"),
            "revised_prompt": item.get("revised_prompt"),
        }
    )
    if image is None:
        raise ResponseParseError("ChatGPT returned no completed base64 image")
    return image
