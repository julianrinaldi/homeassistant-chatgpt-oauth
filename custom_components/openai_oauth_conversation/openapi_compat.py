"""OpenAPI conversion compatibility for Home Assistant LLM tools and AI Tasks."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
import json
import sys
from typing import Any

from homeassistant.helpers import llm

from .exceptions import RequestValidationError

try:
    import probatio
except ImportError:  # Core before 2026.9
    probatio = None


def _resolve_converter() -> tuple[Callable[..., dict[str, Any]], Any]:
    """Pair Core's OpenAPI converter with its own unsupported sentinel."""
    converter = getattr(llm, "to_openapi", None) or getattr(llm, "convert", None)
    if callable(converter):
        return converter, getattr(llm, "UNSUPPORTED", None)

    # Core 2026.10+ uses probatio directly and no longer re-exports either
    # symbol from helpers.llm. Match Core's OpenAI integration's schema version.
    if probatio is not None:
        return (
            partial(probatio.to_openapi, openapi_version="3.1.0"),
            probatio.UNSUPPORTED,
        )
    raise RequestValidationError(
        "Home Assistant does not expose a compatible OpenAPI schema converter"
    )


def _known_unsupported_sentinels(
    active_unsupported: Any,
) -> tuple[Any, ...]:
    """Use already loaded serializers without importing packages on the event loop."""
    sentinels = [active_unsupported]
    for module_name in ("voluptuous_openapi", "probatio"):
        sentinel = getattr(sys.modules.get(module_name), "UNSUPPORTED", None)
        if sentinel is not None and all(sentinel is not known for known in sentinels):
            sentinels.append(sentinel)
    return tuple(sentinels)


def _normalize_custom_serializer(
    custom_serializer: Callable[[Any], Any] | None,
    active_unsupported: Any,
) -> Callable[[Any], Any] | None:
    """Translate foreign unsupported sentinels to Core's sentinel."""
    if custom_serializer is None:
        return None

    if active_unsupported is None:
        return custom_serializer
    unsupported_sentinels = _known_unsupported_sentinels(active_unsupported)

    def _serialize(value: Any) -> Any:
        result = custom_serializer(value)
        if any(result is sentinel for sentinel in unsupported_sentinels):
            return active_unsupported
        return result

    return _serialize


def convert_schema(
    schema: Any,
    *,
    custom_serializer: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Convert a tool or output schema using Core's matching converter."""
    converter, unsupported = _resolve_converter()
    converted = converter(
        schema,
        custom_serializer=_normalize_custom_serializer(custom_serializer, unsupported),
    )
    if not isinstance(converted, dict):
        raise TypeError("the Home Assistant converter did not return an object schema")
    json.dumps(converted, ensure_ascii=True, allow_nan=False)
    return converted


def convert_tool_parameters(
    parameters: Any,
    custom_serializer: Callable[[Any], Any] | None,
    *,
    tool_name: str,
) -> dict[str, Any]:
    """Convert and verify one Home Assistant tool parameter schema."""
    try:
        return convert_schema(parameters, custom_serializer=custom_serializer)
    except (TypeError, ValueError) as err:
        raise RequestValidationError(
            f"Could not convert Home Assistant tool schema for {tool_name}: {err}"
        ) from err
