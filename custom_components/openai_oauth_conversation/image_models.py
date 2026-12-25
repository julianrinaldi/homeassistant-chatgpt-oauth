"""Image-tool models, kept separate from conversation/reasoning models."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from .const import (
    CONF_PAID_IMAGE_GENERATION,
    CONNECTION_API,
    CONNECTION_OAUTH_API_IMAGES,
)

# The Codex Images endpoints take an image model directly. These choices are
# opt-in because ChatGPT account access may differ from the public Images API.
CODEX_IMAGE_MODELS: Final = {
    "gpt-image-2.6-flare": "GPT Image 2.6 Flare (experimental)",
    "gpt-image-2.6-sunburst": "GPT Image 2.6 Sunburst (experimental)",
}
RESPONSES_IMAGE_MODELS: Final = {
    "gpt-image-2": "GPT Image 2",
    "gpt-image-2.5": "GPT Image 2.5",
}
IMAGE_MODELS: Final = {**RESPONSES_IMAGE_MODELS, **CODEX_IMAGE_MODELS}
SUPPORTED_IMAGE_MODELS: Final = tuple(IMAGE_MODELS)


DEFAULT_API_IMAGE_MODEL: Final = "gpt-image-2.6-flare"
API_IMAGE_MODELS: Final = {
    "gpt-image-2.6-flare": "GPT Image 2.6 Flare",
    "gpt-image-2.6-sunburst": "GPT Image 2.6 Sunburst",
    "gpt-image-2.5-flare": "GPT Image 2.5 Flare",
    "gpt-image-2.5-sunburst": "GPT Image 2.5 Sunburst",
    "gpt-image-2": "GPT Image 2",
}


def paid_image_generation_enabled(mode: str, options: Mapping[str, object]) -> bool:
    """Preserve explicit API connections on upgrade. A key alone never opts in."""
    return (
        mode in (CONNECTION_API, CONNECTION_OAUTH_API_IMAGES)
        and options.get(CONF_PAID_IMAGE_GENERATION, True) is True
    )


def validate_api_image_model(value: object) -> str:
    """Accept only identifiers supported on the direct Images API."""
    return _validate_model(value, API_IMAGE_MODELS)


def validate_image_model(value: object) -> str:
    """Validate a ChatGPT OAuth renderer, including legacy Responses tools."""
    return _validate_model(value, IMAGE_MODELS)


def _validate_model(value: object, choices: dict[str, str]) -> str:
    """Return an explicit image-tool model, never a text model or fallback."""
    if not isinstance(value, str):
        raise ValueError("Image generation model must be a string")
    model = value.strip().lower()
    if model not in choices:
        raise ValueError(
            f"Unsupported image generation model {model!r}. Available models: "
            f"{', '.join(choices)}"
        )
    return model


# These two API-only choices were briefly offered by v1.10.0. Only persisted
# account settings are upgraded; explicit request overrides remain strict.
LEGACY_API_IMAGE_MODELS: Final = frozenset(
    {"gpt-image-2.5-flare", "gpt-image-2.5-sunburst"}
)


def migrate_legacy_image_model(value: object) -> object:
    """Upgrade the v1.10.0 account choices to the unified OAuth identifier."""
    if isinstance(value, str) and value.strip().lower() in LEGACY_API_IMAGE_MODELS:
        return "gpt-image-2.5"
    return value
