"""Helpers for composing registered and request-scoped Home Assistant LLM APIs."""

from __future__ import annotations

from abc import ABC, abstractmethod

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util.json import JsonObjectType

from .const import DOMAIN

type LLMAPISelection = str | list[str] | llm.API | None


class IntegrationTool(llm.Tool, ABC):
    """Identify our tools and return results in the format Core expects."""

    integration = DOMAIN

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult | JsonObjectType:
        """Wrap tool data on Core 2026.10 and later."""
        data = await self._async_call(hass, tool_input, llm_context)
        if hasattr(llm, "ToolResult"):
            return llm.ToolResult(data=data)
        return data

    @abstractmethod
    async def _async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        """Execute this tool and return its JSON data."""


async def async_resolve_llm_api(
    hass: HomeAssistant,
    selection: LLMAPISelection,
    llm_context: llm.LLMContext,
) -> llm.APIInstance | None:
    """Resolve a registered API identifier or an unregistered wrapper API."""
    if selection is None:
        return None
    if isinstance(selection, llm.API):
        return await selection.async_get_api_instance(llm_context)
    return await llm.async_get_api(hass, selection, llm_context)
