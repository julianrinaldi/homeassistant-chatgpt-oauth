"""Test the paid image setting through Home Assistant's switch services."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.const import Platform
from homeassistant.setup import async_setup_component
import pytest

from custom_components.openai_oauth_conversation import PLATFORMS
from custom_components.openai_oauth_conversation.auth import OAuthTokenManager
from custom_components.openai_oauth_conversation.const import (
    CONF_API_IMAGE_MODEL,
    CONF_API_KEY,
    CONF_CONNECTION_MODE,
    CONF_IMAGE_MODEL,
    CONF_PAID_IMAGE_GENERATION,
    CONNECTION_API,
    CONNECTION_OAUTH,
    CONNECTION_OAUTH_API_IMAGES,
    DOMAIN,
)
from custom_components.openai_oauth_conversation.diagnostics import (
    async_get_config_entry_diagnostics,
)

from . import MockConfigEntry

PAID_MODEL = "gpt-image-2.6-sunburst"
OAUTH_MODEL = "gpt-image-2"


@pytest.fixture
async def image_platforms(hass):
    """Load the real AI Task and switch services without unrelated platforms."""
    assert Platform.SWITCH in PLATFORMS
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "ai_task", {})
    assert await async_setup_component(hass, "switch", {})
    with (
        patch(
            f"custom_components.{DOMAIN}.PLATFORMS", (Platform.AI_TASK, Platform.SWITCH)
        ),
        patch("homeassistant.setup.async_process_deps_reqs", AsyncMock()),
        patch("homeassistant.config_entries.async_process_deps_reqs", AsyncMock()),
        patch.object(OAuthTokenManager, "async_get_access_token", return_value="token"),
    ):
        yield


@pytest.mark.parametrize("mode", [CONNECTION_OAUTH_API_IMAGES, CONNECTION_API])
async def test_billing_switch_survives_reload(hass, image_platforms, mode):
    """The switch updates the live account and preserves credentials and options."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=14,
        title="Studio",
        data={
            CONF_CONNECTION_MODE: mode,
            CONF_API_KEY: "synthetic-test-key",
            CONF_API_IMAGE_MODEL: PAID_MODEL,
            CONF_IMAGE_MODEL: OAUTH_MODEL,
        },
        options={"unrelated": "kept"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    switch_id = "switch.studio_paid_api_image_generation"
    task_id = "ai_task.studio_ai_task"
    client = entry.runtime_data
    saved = dict(entry.data)
    assert hass.states.is_state(switch_id, "on")
    assert not async_should_expose(hass, "conversation", switch_id)
    assert hass.states.get(task_id).attributes["configured_image_model"] == PAID_MODEL

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert entry.runtime_data is client
    assert not client.uses_api_for_images
    assert hass.states.is_state(switch_id, "off")
    task = hass.states.get(task_id).attributes
    assert not task["paid_image_generation"]
    assert task["configured_image_model"] == (
        PAID_MODEL if mode == CONNECTION_API else OAUTH_MODEL
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["image_generation"]["transport"] == (
        "disabled" if mode == CONNECTION_API else "responses"
    )
    assert saved[CONF_API_KEY] not in json.dumps(diagnostics)
    assert entry.options[CONF_PAID_IMAGE_GENERATION] is False
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.is_state(switch_id, "off")
    assert not entry.runtime_data.uses_api_for_images

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.is_state(switch_id, "on")
    assert entry.runtime_data.uses_api_for_images
    assert hass.states.get(task_id).attributes["configured_image_model"] == PAID_MODEL
    assert dict(entry.data) == saved
    assert entry.options["unrelated"] == "kept"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_oauth_only_account_cannot_be_switched_to_paid(hass, image_platforms):
    """Neither a leftover key nor a saved switch setting grants API access."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=14,
        title="Free",
        data={CONF_CONNECTION_MODE: CONNECTION_OAUTH, CONF_API_KEY: "unused"},
        options={CONF_PAID_IMAGE_GENERATION: True},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.states.async_entity_ids("switch")
    assert not entry.runtime_data.uses_api_for_images
    assert await hass.config_entries.async_unload(entry.entry_id)
