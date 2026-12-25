"""OpenAI Platform requests, kept separate from ChatGPT OAuth credentials."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
import json
from typing import Any

import aiohttp

from .const import CONF_API_KEY, OAUTH_REQUEST_TIMEOUT, OPENAI_API_URL
from .exceptions import (
    AuthenticationError,
    BackendUnavailableError,
    ChatGPTOAuthError,
    RateLimitError,
    RequestTimeoutError,
    RequestValidationError,
    read_error_detail,
)


def api_key(data: Mapping[str, Any]) -> str:
    """Reject missing or invalid header values without quoting the key."""
    key = data.get(CONF_API_KEY)
    if (
        not isinstance(key, str)
        or not (key := key.strip())
        or not all(33 <= ord(char) <= 126 for char in key)
    ):
        raise AuthenticationError("Enter a valid OpenAI API key in Reconfigure.")
    return key


def _api_error(
    response: aiohttp.ClientResponse, *, checking_key: bool = False
) -> ChatGPTOAuthError:
    """Never relay API error bodies, which can echo key fragments and input."""
    status = response.status
    request_id = response.headers.get("x-request-id")
    error: type[ChatGPTOAuthError]
    if status == 401 or (checking_key and status == 403):
        error = AuthenticationError
        detail = "Check your key and its permissions in Reconfigure."
    elif status == 429:
        error = RateLimitError
        detail = "Check your API project quota and rate limits."
    elif status in {403, 404}:
        error = RequestValidationError
        detail = (
            "Check the selected model and the API project's access to this endpoint."
        )
    elif status in {408, 425} or status >= 500 or 300 <= status < 400:
        error = BackendUnavailableError
        detail = "The service is unavailable. Try again later."
    else:
        error = RequestValidationError
        detail = "Check the model, available tools and request parameters."
    return error(
        f"OpenAI API request failed ({status}). {detail}",
        status_code=status,
        request_id=request_id,
    )


async def async_validate_key(session: aiohttp.ClientSession, key: str) -> None:
    """Check Models read access without generating output or storing the list."""
    try:
        response = await session.get(
            f"{OPENAI_API_URL}/models",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=OAUTH_REQUEST_TIMEOUT),
            allow_redirects=False,
        )
    except (aiohttp.ClientError, TimeoutError) as err:
        raise BackendUnavailableError("Unable to reach the OpenAI API.") from err
    try:
        if response.status != 200:
            raise _api_error(response, checking_key=True)
    finally:
        response.release()


async def _response_error(response: aiohttp.ClientResponse) -> ChatGPTOAuthError:
    """Allow existing schema negotiation without disclosing rejected input."""
    if response.status == 400:
        try:
            body = json.loads(await read_error_detail(response))
        except (ValueError, RecursionError, aiohttp.ClientError, TimeoutError):
            return _api_error(response)
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            param = error.get("param")
            if error.get("code") == "invalid_json_schema" or (
                isinstance(param, str)
                and (param == "text.format" or param.startswith("text.format."))
            ):
                return RequestValidationError(
                    "OpenAI API rejected the structured output schema.",
                    status_code=400,
                    request_id=response.headers.get("x-request-id"),
                )
    return _api_error(response)


@asynccontextmanager
async def async_api_response(
    session: aiohttp.ClientSession,
    key: str,
    body: bytes,
    *,
    image: bool,
    edit: bool,
    timeout_seconds: int,
) -> AsyncIterator[aiohttp.ClientResponse]:
    """Send one request to a fixed Platform endpoint with no OAuth fallback."""
    endpoint = "responses"
    if image:
        endpoint = "images/edits" if edit else "images/generations"
    try:
        response = await session.post(
            f"{OPENAI_API_URL}/{endpoint}",
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json" if image else "text/event-stream",
            },
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            allow_redirects=False,
        )
    except TimeoutError as err:
        raise RequestTimeoutError(
            f"OpenAI API request timed out after {timeout_seconds} seconds"
        ) from err
    except aiohttp.ClientError as err:
        raise BackendUnavailableError("Unable to reach the OpenAI API.") from err

    try:
        if not 200 <= response.status < 300:
            if image:
                raise _api_error(response)
            raise await _response_error(response)
        yield response
    finally:
        response.release()
