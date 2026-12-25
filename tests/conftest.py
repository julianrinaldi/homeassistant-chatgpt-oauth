"""Shared fixtures for ChatGPT OAuth tests."""

from __future__ import annotations

from homeassistant.helpers import llm
import pytest


@pytest.fixture
def tool_data():
    """Check Core's result contract and expose successful tool data."""

    def unwrap(result):
        if hasattr(llm, "ToolResult"):
            assert isinstance(result, llm.ToolResult)
            assert result.error is False
            return result.data
        return result

    return unwrap


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load this repository as a custom integration."""
    yield
