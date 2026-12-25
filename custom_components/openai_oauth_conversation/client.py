"""Async client for ChatGPT OAuth and the optional OpenAI Platform API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import cached_property
import json
import time
from typing import Any
from uuid import uuid4

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.json import json_dumps
import voluptuous as vol

from .auth import ConfigEntryLike, OAuthTokenManager, extract_account_id
from .codex_images import build_image_payload, parse_image_body, read_image_body
from .const import (
    CODEX_CLIENT_VERSION,
    CODEX_IMAGE_EDITS_URL,
    CODEX_IMAGE_GENERATIONS_URL,
    CODEX_RESPONSES_URL,
    CODEX_USER_AGENT,
    CONF_ACCOUNT_ID,
    CONF_API_IMAGE_MODEL,
    CONF_CONNECTION_MODE,
    CONF_IMAGE_MODEL,
    CONF_MODEL,
    CONF_PROMPT,
    CONF_REASONING_EFFORT,
    CONF_WEB_SEARCH_CONTEXT_SIZE,
    CONF_WEB_SEARCH_INCLUDE_SOURCES,
    CONF_WEB_SEARCH_LIVE_ACCESS,
    CONF_WEB_SEARCH_MODE,
    CONF_WEB_SEARCH_USE_HASS_LOCATION,
    CONF_WEB_SEARCH_USE_HASS_PRECISE_LOCATION,
    CONNECTION_API,
    CONNECTION_MODES,
    CONNECTION_OAUTH,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_MAX_TOOL_CALLS,
    DEFAULT_MAX_TOOL_TIME,
    DEFAULT_MODEL,
    DEFAULT_PROMPT,
    DEFAULT_WEB_SEARCH_CONTEXT_SIZE,
    DEFAULT_WEB_SEARCH_INCLUDE_SOURCES,
    DEFAULT_WEB_SEARCH_LIVE_ACCESS,
    DEFAULT_WEB_SEARCH_MODE,
    DEFAULT_WEB_SEARCH_USE_HASS_LOCATION,
    DEFAULT_WEB_SEARCH_USE_HASS_PRECISE_LOCATION,
    IMAGE_REQUEST_TIMEOUT,
    LEGACY_OUTPUT_LIMIT_KEY,
    LOGGER,
    MAX_IMAGE_ATTACHMENTS,
    MAX_TOOL_ITERATIONS,
    MAX_WEB_SEARCH_ACTIONS,
    ORIGINATOR,
    TEXT_REQUEST_TIMEOUT,
)
from .content import text_part
from .exceptions import (
    AuthenticationError,
    BackendUnavailableError,
    ChatGPTOAuthError,
    RateLimitError,
    RequestTimeoutError,
    RequestValidationError,
    ResponseParseError,
    exception_from_http_response,
    read_error_detail,
    sanitize_backend_message,
)
from .image_models import (
    CODEX_IMAGE_MODELS,
    DEFAULT_API_IMAGE_MODEL,
    migrate_legacy_image_model,
    paid_image_generation_enabled,
    validate_api_image_model,
    validate_image_model,
)
from .models import (
    get_model_profile,
    normalize_model,
    normalize_reasoning_effort,
    reasoning_effort_for_request,
    validate_reasoning_effort,
)
from .openai_api import api_key, async_api_response, async_validate_key
from .openapi_compat import convert_tool_parameters
from .responses import (
    ChatGPTDataResponse,
    ChatGPTImageResponse,
    ChatGPTTextResponse,
    ChatGPTTurn,
    decode_image_item,
    dedupe_citations,
    dedupe_searches,
    image_items_from_event,
    render_text_with_web_citations,
    response_error_message,
)
from .schema import (
    fallback_json_instructions,
    is_structured_output_error,
    parse_and_validate_structured_text,
    structured_output_format,
)
from .sse import iter_sse_json
from .tool_safety import ToolSafetyStop, ToolSafetyTracker
from .web_search import (
    WEB_SEARCH_TOOL_TYPES,
    WebSearchOptions,
    build_web_search_tool,
    combine_instructions,
    normalize_allowed_domains,
    normalize_web_search_context_size,
    normalize_web_search_mode,
    web_search_instructions,
)


def serialize_request_payload(payload: dict[str, Any]) -> bytes:
    """Serialize a request as guaranteed ASCII JSON bytes.

    Home Assistant customizes aiohttp's ``json=`` serializer. Multimegabyte
    base64 attachments are therefore serialized explicitly and sent through
    ``data=`` so no raw binary can enter the shared serializer.
    """
    if _contains_key(payload, LEGACY_OUTPUT_LIMIT_KEY):
        raise RequestValidationError(
            "Refusing to send an obsolete output-token limit to ChatGPT"
        )
    try:
        body = json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeEncodeError) as err:
        raise RequestValidationError(
            f"Could not serialize the ChatGPT request: {err}"
        ) from err
    if not body.isascii():  # pragma: no cover - ensure_ascii invariant
        raise RequestValidationError(
            "ChatGPT request serialization unexpectedly produced binary data"
        )
    return body


def _contains_key(value: Any, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_contains_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_contains_key(item, key) for item in value)
    return False


def build_request_headers(
    token: str,
    entry: ConfigEntryLike,
    *,
    responses_lite: bool = False,
) -> dict[str, str]:
    """Build authenticated headers for the hosted backend."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "originator": ORIGINATOR,
        "version": CODEX_CLIENT_VERSION,
        "User-Agent": CODEX_USER_AGENT,
    }
    if responses_lite:
        headers["X-OpenAI-Internal-Codex-Responses-Lite"] = "true"

    account_id = entry.data.get(CONF_ACCOUNT_ID) or extract_account_id(token)
    if isinstance(account_id, str) and account_id:
        headers["ChatGPT-Account-ID"] = account_id
    return headers


def _message_item_for_lite(item: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(item)
    if "role" in normalized and "content" in normalized:
        normalized.setdefault("type", "message")
    return normalized


def build_turn_payload(
    *,
    model: str,
    instructions: str | None,
    input_items: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    parallel_tool_calls: bool | None = None,
    text_format: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    include: list[str] | None = None,
    openai_api: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Build a full Responses or Responses Lite request.

    Native hosted tools such as OpenAI web search require the full Responses
    transport. Function-only turns retain Responses Lite for compatible models.
    """
    profile = get_model_profile(model)
    configured_effort = normalize_reasoning_effort(
        profile.slug,
        reasoning_effort,
    )
    request_effort = reasoning_effort_for_request(
        profile.slug,
        configured_effort,
    )
    active_tools = list(tools or [])
    has_web_search = any(
        tool.get("type") in WEB_SEARCH_TOOL_TYPES for tool in active_tools
    )
    use_responses_lite = (
        profile.responses_lite and not has_web_search and not openai_api
    )
    if openai_api and any(tool.get("type") == "function" for tool in active_tools):
        # Stateless Platform tool loops need the model's opaque reasoning items.
        include = [*(include or []), "reasoning.encrypted_content"]

    if use_responses_lite:
        lite_input: list[dict[str, Any]] = []
        if active_tools:
            lite_input.append(
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": active_tools,
                }
            )
        if instructions:
            lite_input.append(
                {
                    "type": "message",
                    "role": "developer",
                    "content": [text_part(instructions)],
                }
            )
        lite_input.extend(_message_item_for_lite(item) for item in input_items)

        payload: dict[str, Any] = {
            "model": profile.slug,
            "input": lite_input,
            "tool_choice": tool_choice or "auto",
            "parallel_tool_calls": False,
            "reasoning": {
                "effort": request_effort,
                "context": "all_turns",
            },
            "include": ["reasoning.encrypted_content"],
            "text": {"verbosity": "low"},
            "stream": True,
            "store": False,
        }
        if include:
            payload["include"] = list(dict.fromkeys([*payload["include"], *include]))
        if text_format is not None:
            payload["text"]["format"] = text_format
        return payload, True

    payload = {
        "model": profile.slug,
        "input": input_items,
        "reasoning": {"effort": request_effort},
        "stream": True,
        "store": False,
    }
    if instructions:
        payload["instructions"] = instructions
    if text_format is not None:
        payload["text"] = {"format": text_format}
    if active_tools:
        payload["tools"] = active_tools
        payload["tool_choice"] = tool_choice or "auto"
        if parallel_tool_calls is not None:
            payload["parallel_tool_calls"] = parallel_tool_calls
    if include:
        payload["include"] = list(dict.fromkeys(include))
    return payload, False


def _format_tool(
    tool: llm.Tool,
    custom_serializer: Callable[[Any], Any] | None,
) -> dict[str, Any]:
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": convert_tool_parameters(
            tool.parameters,
            custom_serializer,
            tool_name=tool.name,
        ),
        "strict": False,
    }


def _event_exception(event: dict[str, Any], *, operation: str) -> ChatGPTOAuthError:
    detail = sanitize_backend_message(response_error_message(event))
    lowered = detail.lower()
    message = f"ChatGPT {operation} failed: {detail}"
    if "rate limit" in lowered or "usage limit" in lowered:
        return RateLimitError(message)
    if "unauthorized" in lowered or "authentication" in lowered:
        return AuthenticationError(message)
    return ResponseParseError(message)


def _validate_required_web_search(
    options: WebSearchOptions | None,
    *,
    citations: list[Any],
    searches: list[Any],
) -> None:
    """Reject a required-search response that contains no search evidence."""
    if options is not None and options.required and not (citations or searches):
        raise ResponseParseError(
            "ChatGPT did not perform the required OpenAI web search"
        )


def _render_response_text(
    text: str,
    citations: list[Any],
    searches: list[Any],
    web_search: WebSearchOptions | None,
) -> str:
    """Return clean voice text or a fully cited display response."""
    if web_search is None or not web_search.include_sources:
        return text.strip()
    return render_text_with_web_citations(text, citations, searches)


def _tool_safety_response(
    stop: ToolSafetyStop,
    *,
    raw_events: list[dict[str, Any]],
    citations: list[Any],
    searches: list[Any],
    tracker: ToolSafetyTracker,
) -> ChatGPTTextResponse:
    """Return a clear spoken result when a tool loop is stopped safely."""
    return ChatGPTTextResponse(
        text=stop.message,
        raw_text=stop.message,
        raw_events=raw_events,
        citations=citations,
        searches=searches,
        tool_names=tracker.tool_names,
        tool_call_count=tracker.call_count,
        tool_error_type=stop.error_type,
        generated_images=tracker.generated_images,
    )


class ChatGPTOAuthClient:
    """Per-config-entry client and runtime state."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntryLike,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.session = session or async_get_clientsession(hass)
        self.token_manager = OAuthTokenManager(
            hass,
            entry,
            session=self.session,
        )

    @cached_property
    def connection_mode(self) -> str:
        """An API key alone never opts an existing account into API billing."""
        mode = self.entry.data.get(CONF_CONNECTION_MODE, CONNECTION_OAUTH)
        if not isinstance(mode, str) or mode not in CONNECTION_MODES:
            raise RequestValidationError(
                "Select a valid connection mode in Reconfigure."
            )
        return mode

    @property
    def uses_api_for_text(self) -> bool:
        """Whether Assist, text, analysis and search use the Platform API."""
        return self.connection_mode == CONNECTION_API

    @property
    def uses_api_for_images(self) -> bool:
        """Whether image creation and edits use the Platform API."""
        return paid_image_generation_enabled(
            self.connection_mode, getattr(self.entry, "options", {})
        )

    async def async_validate_api_key(self) -> None:
        """Check credentials without making a generation request."""
        await async_validate_key(self.session, api_key(self.entry.data))

    @property
    def model(self) -> str:
        """Return the configured canonical model."""
        return normalize_model(self.entry.data.get(CONF_MODEL, DEFAULT_MODEL))

    @property
    def image_model(self) -> str:
        """Return the account's image-tool model without changing its text model."""
        return self.resolve_image_model()

    def resolve_image_model(self, value: object | None = None) -> str:
        """Resolve a request-local override or the account's image model."""
        try:
            # An API-only account keeps its model visible even while blocked.
            if self.uses_api_for_text or self.uses_api_for_images:
                return validate_api_image_model(
                    self.entry.data.get(CONF_API_IMAGE_MODEL, DEFAULT_API_IMAGE_MODEL)
                    if value is None
                    else value
                )
            return validate_image_model(
                migrate_legacy_image_model(
                    self.entry.data.get(CONF_IMAGE_MODEL, DEFAULT_IMAGE_MODEL)
                )
                if value is None
                else value
            )
        except ValueError as err:
            raise RequestValidationError(str(err)) from err

    @property
    def reasoning_effort(self) -> str:
        """Return the configured model-compatible thinking level."""
        return normalize_reasoning_effort(
            self.model,
            self.entry.data.get(CONF_REASONING_EFFORT),
        )

    @property
    def system_prompt(self) -> str:
        """Return the configured system prompt."""
        value = self.entry.data.get(CONF_PROMPT, DEFAULT_PROMPT)
        return value if isinstance(value, str) and value.strip() else DEFAULT_PROMPT

    @property
    def web_search_options(self) -> WebSearchOptions:
        """Return the configured OpenAI web-search behavior."""
        return self.resolve_web_search_options()

    def resolve_model(self, value: object | None = None) -> str:
        """Resolve and validate a configured or per-request model."""
        return get_model_profile(value if value is not None else self.model).slug

    def resolve_reasoning_effort(
        self,
        model: str,
        value: object | None = None,
    ) -> str:
        """Resolve and validate a configured or per-request thinking level."""
        if value is None:
            return normalize_reasoning_effort(model, self.reasoning_effort)
        return validate_reasoning_effort(model, value)

    def resolve_web_search_options(
        self,
        *,
        mode: object | None = None,
        context_size: object | None = None,
        include_sources: object | None = None,
        live_access: object | None = None,
        use_home_assistant_location: object | None = None,
        use_home_assistant_precise_location: object | None = None,
        allowed_domains: object | None = None,
    ) -> WebSearchOptions:
        """Resolve configured and per-request OpenAI web-search options."""
        configured_mode = normalize_web_search_mode(
            self.entry.data.get(CONF_WEB_SEARCH_MODE),
            default=DEFAULT_WEB_SEARCH_MODE,
        )
        resolved_mode = normalize_web_search_mode(
            mode,
            default=configured_mode,
        )
        configured_context_size = normalize_web_search_context_size(
            self.entry.data.get(CONF_WEB_SEARCH_CONTEXT_SIZE),
            default=DEFAULT_WEB_SEARCH_CONTEXT_SIZE,
        )
        resolved_context_size = normalize_web_search_context_size(
            context_size,
            default=configured_context_size,
        )
        resolved_include_sources = (
            bool(
                self.entry.data.get(
                    CONF_WEB_SEARCH_INCLUDE_SOURCES,
                    DEFAULT_WEB_SEARCH_INCLUDE_SOURCES,
                )
            )
            if include_sources is None
            else bool(include_sources)
        )
        resolved_live_access = (
            bool(
                self.entry.data.get(
                    CONF_WEB_SEARCH_LIVE_ACCESS,
                    DEFAULT_WEB_SEARCH_LIVE_ACCESS,
                )
            )
            if live_access is None
            else bool(live_access)
        )
        resolved_location = (
            bool(
                self.entry.data.get(
                    CONF_WEB_SEARCH_USE_HASS_LOCATION,
                    DEFAULT_WEB_SEARCH_USE_HASS_LOCATION,
                )
            )
            if use_home_assistant_location is None
            else bool(use_home_assistant_location)
        )
        resolved_precise_location = (
            bool(
                self.entry.data.get(
                    CONF_WEB_SEARCH_USE_HASS_PRECISE_LOCATION,
                    DEFAULT_WEB_SEARCH_USE_HASS_PRECISE_LOCATION,
                )
            )
            if use_home_assistant_precise_location is None
            else bool(use_home_assistant_precise_location)
        )
        return WebSearchOptions(
            mode=resolved_mode,
            context_size=resolved_context_size,
            include_sources=resolved_include_sources,
            live_access=resolved_live_access,
            use_home_assistant_location=resolved_location,
            use_home_assistant_precise_location=resolved_precise_location,
            allowed_domains=normalize_allowed_domains(allowed_domains),
        )

    @asynccontextmanager
    async def _async_response(
        self,
        payload: dict[str, Any],
        *,
        responses_lite: bool,
        timeout_seconds: int,
        operation: str,
        standalone_images: bool = False,
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        """Keep the connection stable throughout tool loops and OAuth retries."""
        use_api = (
            self.uses_api_for_images if standalone_images else self.uses_api_for_text
        )
        body = await self.hass.async_add_executor_job(
            serialize_request_payload,
            payload,
        )
        # A large edit may still be encoding when the user switches billing off.
        # Never reroute a prepared payload or submit it under a changed setting.
        if (
            self.entry.data.get(CONF_CONNECTION_MODE, CONNECTION_OAUTH)
            != self.connection_mode
        ):
            raise RequestValidationError(
                "The connection changed. Retry after Home Assistant reloads this account."
            )
        if standalone_images and use_api != self.uses_api_for_images:
            raise RequestValidationError(
                "Paid API image generation changed. Retry with the current setting."
            )
        if use_api:
            key = api_key(self.entry.data)
            try:
                async with async_api_response(
                    self.session,
                    key,
                    body,
                    image=standalone_images,
                    edit="images" in payload,
                    timeout_seconds=timeout_seconds,
                ) as response:
                    yield response
            except AuthenticationError as err:
                if (
                    err.status_code == 401
                    and self.uses_api_for_text
                    and isinstance(self.entry, ConfigEntry)
                ):
                    self.entry.async_start_reauth(self.hass)
                raise
            return

        invalid_token: str | None = None
        url = CODEX_RESPONSES_URL
        image_turn_id = str(uuid4()) if standalone_images else None
        if standalone_images:
            url = (
                CODEX_IMAGE_EDITS_URL
                if "images" in payload
                else CODEX_IMAGE_GENERATIONS_URL
            )

        for attempt in range(2):
            token = await self.token_manager.async_get_access_token(
                force_refresh=attempt > 0,
                invalid_access_token=invalid_token,
            )
            headers = build_request_headers(
                token, self.entry, responses_lite=responses_lite
            )
            if image_turn_id is not None:
                headers["Accept"] = "application/json"
                headers["x-codex-image-turn-id"] = image_turn_id
            try:
                response = await self.session.post(
                    url,
                    data=body,
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout_seconds),
                )
            except TimeoutError as err:
                raise RequestTimeoutError(
                    f"ChatGPT {operation} timed out after {timeout_seconds} seconds"
                ) from err
            except aiohttp.ClientError as err:
                raise BackendUnavailableError(
                    f"Could not connect to ChatGPT for {operation}: {err}"
                ) from err

            try:
                if response.status == 401 and attempt == 0:
                    invalid_token = token
                    continue

                if not 200 <= response.status < 300:
                    request_id = response.headers.get(
                        "x-request-id"
                    ) or response.headers.get("request-id")
                    # Model or route access can be denied on a valid account.
                    # Do not start an OAuth reauth flow or send a second image.
                    if standalone_images and response.status in {403, 404}:
                        raise RequestValidationError(
                            f"ChatGPT denied access to {payload['model']} over OAuth "
                            f"({response.status}). Choose another image model in Reconfigure.",
                            status_code=response.status,
                            request_id=request_id,
                        )
                    if 300 <= response.status < 400:
                        raise BackendUnavailableError(
                            f"ChatGPT unexpectedly redirected the {operation} request"
                        )
                    # Bound error responses. Never include an image request's
                    # prompt or base64 input echoed in an upstream error.
                    if standalone_images:
                        text = f"ChatGPT rejected the {payload['model']} request"
                        if response.status == 400:
                            text += ". Check the prompt, reference images and model availability."
                    else:
                        text = await read_error_detail(response)
                    error = exception_from_http_response(
                        response.status,
                        text,
                        request_id=request_id,
                        operation=operation,
                    )
                    if isinstance(error, AuthenticationError):
                        await self.token_manager.async_start_reauth()
                    raise error

                yield response
            finally:
                response.release()
            return

    async def async_test_connection(self) -> None:
        """Validate API credentials without billable inference, or test OAuth."""
        if self.uses_api_for_text:
            await self.async_validate_api_key()
            return
        result = await self.async_create_response(
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            instructions="Reply with exactly: ok",
            content=[text_part("ok")],
        )
        if result.text.strip().lower() != "ok":
            LOGGER.debug("Connection test returned an unexpected response")

    async def _async_create_turn(
        self,
        *,
        model: str,
        instructions: str | None,
        input_items: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        text_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        web_search: WebSearchOptions | None = None,
    ) -> ChatGPTTurn:
        """Run one streamed Responses turn with optional native web search."""
        model = self.resolve_model(model)
        profile = get_model_profile(model)
        reasoning_effort = self.resolve_reasoning_effort(model, reasoning_effort)
        search_options = web_search or WebSearchOptions()
        active_tools = list(tools or [])
        include: list[str] = []
        active_instructions = instructions

        if search_options.enabled:
            if not profile.supports_web_search:
                raise RequestValidationError(
                    f"OpenAI web search is not available for {model}"
                )
            active_tools.append(build_web_search_tool(search_options, self.hass))
            active_instructions = combine_instructions(
                instructions,
                web_search_instructions(search_options, self.hass),
            )
            include.append("web_search_call.action.sources")
            if search_options.required:
                tool_choice = "required"
            elif tool_choice is None:
                tool_choice = "auto"

        payload, responses_lite = build_turn_payload(
            model=model,
            instructions=active_instructions,
            input_items=input_items,
            tools=active_tools or None,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            text_format=text_format,
            reasoning_effort=reasoning_effort,
            include=include or None,
            openai_api=self.uses_api_for_text,
        )

        retried_without_parallel = False
        retried_without_sources = False
        retried_preview = False
        removed_search_fields: set[str] = set()
        while True:
            LOGGER.debug(
                "Submitting %s request for %s at thinking level %s with fields %s",
                "Responses Lite" if responses_lite else "Responses",
                model,
                reasoning_effort,
                sorted(payload),
            )
            try:
                return await self._async_collect_turn(
                    payload,
                    responses_lite=responses_lite,
                )
            except RequestValidationError as err:
                message = str(err).lower()
                unsupported = any(
                    marker in message
                    for marker in (
                        "unsupported",
                        "unknown parameter",
                        "unrecognized",
                        "not supported",
                        "invalid value",
                    )
                )

                if (
                    not responses_lite
                    and not retried_without_parallel
                    and "parallel_tool_calls" in payload
                    and "parallel_tool_calls" in message
                    and unsupported
                ):
                    payload.pop("parallel_tool_calls", None)
                    retried_without_parallel = True
                    continue

                if (
                    not retried_without_sources
                    and "web_search_call.action.sources" in payload.get("include", [])
                    and unsupported
                    and (
                        "web_search_call.action.sources" in message
                        or "include" in message
                    )
                ):
                    payload["include"] = [
                        item
                        for item in payload["include"]
                        if item != "web_search_call.action.sources"
                    ]
                    if not payload["include"]:
                        payload.pop("include", None)
                    retried_without_sources = True
                    continue

                tools_payload = payload.get("tools")
                web_tools = (
                    [
                        tool
                        for tool in tools_payload
                        if isinstance(tool, dict)
                        and tool.get("type") in WEB_SEARCH_TOOL_TYPES
                    ]
                    if isinstance(tools_payload, list)
                    else []
                )
                optional_fields = (
                    "external_web_access",
                    "filters",
                    "user_location",
                    "search_context_size",
                )
                removed_field = False
                for field_name in optional_fields:
                    if (
                        field_name not in removed_search_fields
                        and field_name in message
                        and unsupported
                        and any(field_name in tool for tool in web_tools)
                    ):
                        if (
                            field_name == "external_web_access"
                            and not search_options.live_access
                        ):
                            raise RequestValidationError(
                                "The hosted backend rejected cache/index-only "
                                "web search; refusing to enable live access"
                            ) from err
                        if field_name == "filters" and search_options.allowed_domains:
                            raise RequestValidationError(
                                "The hosted backend rejected the web-search "
                                "domain allowlist; refusing an unrestricted search"
                            ) from err
                        for tool in web_tools:
                            tool.pop(field_name, None)
                        removed_search_fields.add(field_name)
                        removed_field = True
                        break
                if removed_field:
                    continue

                current_tools = [
                    tool
                    for tool in web_tools
                    if tool.get("type") != "web_search_preview"
                ]
                if (
                    current_tools
                    and not retried_preview
                    and unsupported
                    and (
                        "web_search" in message
                        or "hosted tool" in message
                        or "tools" in message
                    )
                ):
                    if not search_options.live_access:
                        raise RequestValidationError(
                            "The hosted backend does not support the current "
                            "cache/index-only web-search request, and the legacy "
                            "preview tool would enable live access"
                        ) from err
                    if search_options.allowed_domains:
                        raise RequestValidationError(
                            "The hosted backend does not support the current "
                            "domain-filtered web-search request, and the legacy "
                            "preview tool does not enforce domain allowlists"
                        ) from err
                    for tool in current_tools:
                        tool["type"] = "web_search_preview"
                        tool.pop("external_web_access", None)
                        tool.pop("filters", None)
                    retried_preview = True
                    continue
                raise

    async def _async_collect_turn(
        self,
        payload: dict[str, Any],
        *,
        responses_lite: bool,
    ) -> ChatGPTTurn:
        events: list[dict[str, Any]] = []

        try:
            async with self._async_response(
                payload,
                responses_lite=responses_lite,
                timeout_seconds=TEXT_REQUEST_TIMEOUT,
                operation="response request",
            ) as response:
                async for event_name, data in iter_sse_json(response):
                    event_type = data.get("type") or event_name
                    if not isinstance(event_type, str):
                        continue
                    if event_type in {
                        "response.failed",
                        "response.incomplete",
                        "response.cancelled",
                        "error",
                    }:
                        raise _event_exception(data, operation="response")
                    data["type"] = event_type
                    events.append(data)
                    if event_type == "response.completed":
                        break
        except TimeoutError as err:
            raise RequestTimeoutError(
                "ChatGPT response stream timed out after "
                f"{TEXT_REQUEST_TIMEOUT} seconds"
            ) from err
        except aiohttp.ClientError as err:
            raise BackendUnavailableError(
                f"ChatGPT response stream ended unexpectedly: {err}"
            ) from err

        return ChatGPTTurn.from_events(events)

    async def async_create_response(
        self,
        *,
        model: str,
        instructions: str | None,
        content: list[dict[str, Any]] | None = None,
        input_items: list[dict[str, Any]] | None = None,
        text_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        web_search: WebSearchOptions | None = None,
    ) -> ChatGPTTextResponse:
        """Create a text response without Home Assistant tools."""
        if input_items is None:
            if content is None:
                raise RequestValidationError("Missing user content for a response")
            input_items = [{"type": "message", "role": "user", "content": content}]
        else:
            input_items = [dict(item) for item in input_items]

        turn = await self._async_create_turn(
            model=model,
            instructions=instructions,
            input_items=input_items,
            text_format=text_format,
            reasoning_effort=reasoning_effort,
            web_search=web_search,
        )
        if not turn.text:
            raise ResponseParseError("ChatGPT returned an empty text response")
        _validate_required_web_search(
            web_search,
            citations=turn.citations,
            searches=turn.searches,
        )
        rendered_text = _render_response_text(
            turn.text,
            turn.citations,
            turn.searches,
            web_search,
        )
        return ChatGPTTextResponse(
            text=rendered_text,
            raw_text=turn.text,
            raw_events=turn.raw_events,
            citations=turn.citations,
            searches=turn.searches,
        )

    async def async_create_image_response(
        self,
        *,
        model: str,
        content: list[dict[str, Any]],
        reasoning_effort: str | None = None,
        image_model: str | None = None,
    ) -> ChatGPTImageResponse:
        """Generate or edit one image with the explicitly selected image tool."""
        if self.uses_api_for_text and not self.uses_api_for_images:
            # Never send the hosted image tool over a paid Responses connection.
            raise RequestValidationError(
                "Paid API image generation is off. Enable it or configure "
                "ChatGPT OAuth to generate and edit images."
            )
        image_model = self.resolve_image_model(image_model)
        if (
            sum(part.get("type") == "input_image" for part in content)
            > MAX_IMAGE_ATTACHMENTS
        ):
            raise RequestValidationError(
                f"Image generation supports at most {MAX_IMAGE_ATTACHMENTS} attachments"
            )
        model = self.resolve_model(model)
        reasoning_effort = self.resolve_reasoning_effort(model, reasoning_effort)
        if self.uses_api_for_images or image_model in CODEX_IMAGE_MODELS:
            return await self._async_create_standalone_image(image_model, content)
        request_effort = reasoning_effort_for_request(model, reasoning_effort)
        is_edit = any(part.get("type") == "input_image" for part in content)
        instructions = (
            "Use the image generation tool to generate exactly one PNG image for "
            "the user's request. Do not use any other tool."
        )
        if is_edit:
            instructions += (
                " Treat the input images as edit or reference images and preserve "
                "details the user asks to retain."
            )

        # Image generation uses the full Responses request shape, including for
        # models whose text path uses Responses Lite, because the hosted image
        # tool expects the full transport. The outer model reasons about the
        # request; tools[].model selects the image renderer. Never remove an
        # explicit image model or retry with another renderer after rejection.
        payload: dict[str, Any] = {
            "model": model,
            "instructions": instructions,
            "input": [{"type": "message", "role": "user", "content": content}],
            "reasoning": {"effort": request_effort},
            "tools": [
                {
                    "type": "image_generation",
                    "model": image_model,
                    "output_format": "png",
                    "size": "auto",
                    "quality": "auto",
                    "background": "auto",
                    "partial_images": 0,
                }
            ],
            "tool_choice": {"type": "image_generation"},
            "parallel_tool_calls": False,
            "stream": True,
            "store": False,
        }
        last_status: str | None = None
        try:
            async with self._async_response(
                payload,
                responses_lite=False,
                timeout_seconds=IMAGE_REQUEST_TIMEOUT,
                operation="image generation",
            ) as response:
                async for event_name, data in iter_sse_json(response):
                    event_type = data.get("type") or event_name
                    if event_type in {
                        "response.cancelled",
                        "response.failed",
                        "response.incomplete",
                        "error",
                    }:
                        raise _event_exception(data, operation="image generation")
                    for item in image_items_from_event(data):
                        status = item.get("status")
                        if isinstance(status, str):
                            last_status = status
                        image = await self.hass.async_add_executor_job(
                            decode_image_item, item
                        )
                        if image is not None:
                            return image
        except TimeoutError as err:
            raise RequestTimeoutError(
                f"ChatGPT image stream timed out after {IMAGE_REQUEST_TIMEOUT} seconds"
            ) from err
        except aiohttp.ClientError as err:
            raise BackendUnavailableError(
                f"ChatGPT image stream ended unexpectedly: {err}"
            ) from err

        if last_status:
            raise ResponseParseError(
                "ChatGPT response ended without an image result; "
                f"last image status was {last_status}"
            )
        raise ResponseParseError(
            "ChatGPT response ended without an image generation result"
        )

    async def _async_create_standalone_image(
        self, image_model: str, content: list[dict[str, Any]]
    ) -> ChatGPTImageResponse:
        """Use the chosen provider's standalone Images endpoints."""
        payload = build_image_payload(image_model, content)
        operation = "image edit" if "images" in payload else "image generation"
        try:
            async with self._async_response(
                payload,
                responses_lite=False,
                timeout_seconds=IMAGE_REQUEST_TIMEOUT,
                operation=operation,
                standalone_images=True,
            ) as response:
                body = await read_image_body(response)
        except TimeoutError as err:
            raise RequestTimeoutError(
                f"ChatGPT {operation} timed out after {IMAGE_REQUEST_TIMEOUT} seconds"
            ) from err
        except aiohttp.ClientError as err:
            raise BackendUnavailableError(
                f"ChatGPT {operation} ended unexpectedly"
            ) from err
        return await self.hass.async_add_executor_job(parse_image_body, body)

    async def async_create_data_response(
        self,
        *,
        model: str,
        instructions: str,
        content: list[dict[str, Any]],
        structure_name: str,
        structure: vol.Schema | None,
        llm_api: llm.APIInstance | None = None,
        reasoning_effort: str | None = None,
        web_search: WebSearchOptions | None = None,
    ) -> ChatGPTDataResponse:
        """Generate plain text or schema-validated data for an AI Task."""
        tools = (
            [_format_tool(tool, llm_api.custom_serializer) for tool in llm_api.tools]
            if llm_api and llm_api.tools
            else []
        )
        input_items: list[dict[str, Any]] = [
            {"type": "message", "role": "user", "content": content}
        ]
        all_events: list[dict[str, Any]] = []
        all_citations = []
        all_searches = []
        text_format = (
            structured_output_format(structure_name, structure, llm_api)
            if structure is not None
            else None
        )
        active_instructions = instructions
        fallback_used = False

        for _iteration in range(MAX_TOOL_ITERATIONS):
            try:
                turn = await self._async_create_turn(
                    model=model,
                    instructions=active_instructions,
                    input_items=input_items,
                    tools=tools,
                    tool_choice="auto" if tools else None,
                    parallel_tool_calls=False if tools else None,
                    text_format=text_format,
                    reasoning_effort=reasoning_effort,
                    web_search=web_search,
                )
            except ChatGPTOAuthError as err:
                if (
                    structure is not None
                    and text_format is not None
                    and not fallback_used
                    and is_structured_output_error(err)
                ):
                    active_instructions = fallback_json_instructions(
                        instructions,
                        text_format,
                    )
                    text_format = None
                    fallback_used = True
                    continue
                raise

            all_events.extend(turn.raw_events)
            all_citations.extend(turn.citations)
            all_searches.extend(turn.searches)
            if turn.function_calls:
                if llm_api is None:
                    raise ResponseParseError(
                        "ChatGPT requested a Home Assistant tool, but no "
                        "LLM API was configured"
                    )
                await self._async_append_tool_results(
                    input_items,
                    turn.function_calls,
                    llm_api,
                    api_history=turn.api_tool_history()
                    if self.uses_api_for_text
                    else None,
                )
                continue

            if not turn.text:
                raise ResponseParseError(
                    "ChatGPT returned an empty AI Task data response"
                )

            if structure is None:
                citations = dedupe_citations(all_citations)
                searches = dedupe_searches(all_searches)
                _validate_required_web_search(
                    web_search,
                    citations=citations,
                    searches=searches,
                )
                rendered_text = _render_response_text(
                    turn.text,
                    citations,
                    searches,
                    web_search,
                )
                return ChatGPTDataResponse(
                    data=rendered_text,
                    text=turn.text,
                    raw_events=all_events,
                    citations=citations,
                    searches=searches,
                )

            try:
                data = parse_and_validate_structured_text(turn.text, structure)
            except ChatGPTOAuthError:
                if text_format is not None and not fallback_used:
                    active_instructions = fallback_json_instructions(
                        instructions,
                        text_format,
                    )
                    text_format = None
                    fallback_used = True
                    continue
                raise

            citations = dedupe_citations(all_citations)
            searches = dedupe_searches(all_searches)
            _validate_required_web_search(
                web_search,
                citations=citations,
                searches=searches,
            )
            return ChatGPTDataResponse(
                data=data,
                text=turn.text,
                raw_events=all_events,
                citations=citations,
                searches=searches,
            )

        raise ResponseParseError(
            "ChatGPT exceeded the maximum number of Home Assistant tool iterations"
        )

    async def async_create_tool_response(
        self,
        *,
        model: str,
        instructions: str,
        llm_api: llm.APIInstance,
        user_text: str | None = None,
        content: list[dict[str, Any]] | None = None,
        input_items: list[dict[str, Any]] | None = None,
        text_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        web_search: WebSearchOptions | None = None,
        max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
        max_tool_time: float = DEFAULT_MAX_TOOL_TIME,
    ) -> ChatGPTTextResponse:
        """Create a conversation response with Home Assistant tools enabled."""
        tools = [
            _format_tool(tool, llm_api.custom_serializer) for tool in llm_api.tools
        ]
        if input_items is None:
            if content is None:
                if user_text is None:
                    raise RequestValidationError(
                        "Missing user content for a tool-enabled response"
                    )
                content = [text_part(user_text)]
            input_items = [{"type": "message", "role": "user", "content": content}]
        else:
            input_items = [dict(item) for item in input_items]

        all_events: list[dict[str, Any]] = []
        all_citations = []
        all_searches = []
        tracker = ToolSafetyTracker(
            max_calls=max_tool_calls,
            max_time=max_tool_time,
        )

        for _iteration in range(max_tool_calls + 2):
            turn = await self._async_create_turn(
                model=model,
                instructions=instructions,
                input_items=input_items,
                tools=tools,
                tool_choice="auto",
                parallel_tool_calls=False,
                text_format=text_format,
                reasoning_effort=reasoning_effort,
                web_search=web_search,
            )
            all_events.extend(turn.raw_events)
            all_citations.extend(turn.citations)
            all_searches.extend(turn.searches)
            citations = dedupe_citations(all_citations)
            searches = dedupe_searches(all_searches)
            if len(searches) > MAX_WEB_SEARCH_ACTIONS:
                return _tool_safety_response(
                    ToolSafetyStop(
                        "excessive_web_searches",
                        "I could not complete that because too many web searches "
                        "were attempted without reaching an answer.",
                    ),
                    raw_events=all_events,
                    citations=citations,
                    searches=searches,
                    tracker=tracker,
                )
            if not turn.function_calls:
                if not turn.text:
                    raise ResponseParseError("ChatGPT returned an empty response")
                _validate_required_web_search(
                    web_search,
                    citations=citations,
                    searches=searches,
                )
                return ChatGPTTextResponse(
                    text=_render_response_text(
                        turn.text,
                        citations,
                        searches,
                        web_search,
                    ),
                    raw_text=turn.text,
                    raw_events=all_events,
                    citations=citations,
                    searches=searches,
                    tool_names=tracker.tool_names,
                    tool_call_count=tracker.call_count,
                    generated_images=tracker.generated_images,
                )
            if turn.text and tracker.successful_call_count:
                _validate_required_web_search(
                    web_search,
                    citations=citations,
                    searches=searches,
                )
                return ChatGPTTextResponse(
                    text=_render_response_text(
                        turn.text,
                        citations,
                        searches,
                        web_search,
                    ),
                    raw_text=turn.text,
                    raw_events=all_events,
                    citations=citations,
                    searches=searches,
                    tool_names=tracker.tool_names,
                    tool_call_count=tracker.call_count,
                    generated_images=tracker.generated_images,
                )
            stop = await self._async_append_tool_results(
                input_items,
                turn.function_calls,
                llm_api,
                tracker=tracker,
                api_history=turn.api_tool_history() if self.uses_api_for_text else None,
            )
            if stop is not None:
                return _tool_safety_response(
                    stop,
                    raw_events=all_events,
                    citations=citations,
                    searches=searches,
                    tracker=tracker,
                )

        return _tool_safety_response(
            ToolSafetyStop(
                "tool_call_limit",
                "I could not complete that because the configured Home Assistant "
                "tool-call limit was reached.",
            ),
            raw_events=all_events,
            citations=dedupe_citations(all_citations),
            searches=dedupe_searches(all_searches),
            tracker=tracker,
        )

    async def _async_append_tool_results(
        self,
        input_items: list[dict[str, Any]],
        calls: list[llm.ToolInput],
        llm_api: llm.APIInstance,
        *,
        tracker: ToolSafetyTracker | None = None,
        api_history: list[dict[str, Any]] | None = None,
    ) -> ToolSafetyStop | None:
        """Execute Home Assistant tools and append their results to input."""
        if api_history:
            input_items.extend(api_history)
        for call in calls:
            if tracker is not None and (stop := tracker.before_call(call)) is not None:
                return stop
            if not api_history:
                input_items.append(
                    {
                        "type": "function_call",
                        "name": call.tool_name,
                        "arguments": json_dumps(call.tool_args),
                        "call_id": call.id,
                    }
                )
            started = time.monotonic()
            failed = False
            try:
                if tracker is None:
                    result = await llm_api.async_call_tool(call)
                else:
                    async with asyncio.timeout(tracker.remaining_time):
                        result = await llm_api.async_call_tool(call)
                # Core 2026.10+ wraps tool data and reports failures separately.
                if hasattr(llm, "ToolResult") and isinstance(result, llm.ToolResult):
                    failed = result.error
                    result = result.data
                    if failed and not result.get("error"):
                        result = {**result, "error": "ToolError"}
            except TimeoutError:
                result = {
                    "error": "ToolTimeLimit",
                    "error_text": "The configured total tool time limit was reached.",
                }
                failed = True
            except Exception as err:  # Tool failures are reported back to the model.
                result = {"error": type(err).__name__, "error_text": str(err)}
                failed = True
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": call.id,
                    "output": json_dumps(result),
                }
            )
            if tracker is None:
                continue
            stop = tracker.record(
                call,
                result,
                duration=time.monotonic() - started,
                failed=failed,
            )
            if isinstance(result, dict) and result.get("error") == "ToolTimeLimit":
                return tracker.time_limit_stop()
            if stop is not None:
                return stop
        return None
