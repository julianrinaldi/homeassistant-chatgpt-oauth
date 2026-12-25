"""Account-level billing control for image generation and editing."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    CONF_CONNECTION_MODE,
    CONF_PAID_IMAGE_GENERATION,
    CONNECTION_API,
    CONNECTION_OAUTH_API_IMAGES,
    SIGNAL_IMAGE_BILLING_CHANGED,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Only accounts explicitly configured for API use get a billing switch."""
    if entry.data.get(CONF_CONNECTION_MODE) in (
        CONNECTION_API,
        CONNECTION_OAUTH_API_IMAGES,
    ):
        async_add_entities([PaidImageGenerationSwitch(entry)])


class PaidImageGenerationSwitch(SwitchEntity):
    """Choose paid images without reconfiguring the account or losing its key."""

    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:image"

    def __init__(self, entry: ConfigEntry) -> None:
        """Keep the switch tied to the account across renames and restarts."""
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_paid_image_generation"
        self._attr_name = f"{entry.title} Paid API image generation"

    @property
    def is_on(self) -> bool:
        """Read the same live setting used by outgoing requests."""
        return self._entry.runtime_data.uses_api_for_images

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Use the account's saved OpenAI API image model."""
        self._set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Use OAuth on mixed accounts and stop images on API-only accounts."""
        self._set_enabled(False)

    @callback
    def _set_enabled(self, enabled: bool) -> None:
        """Keep billing separate from credential updates and profile reloads."""
        if enabled == self.is_on:
            return
        self.hass.config_entries.async_update_entry(
            self._entry,
            options={**self._entry.options, CONF_PAID_IMAGE_GENERATION: enabled},
        )
        self.async_write_ha_state()
        async_dispatcher_send(
            self.hass, SIGNAL_IMAGE_BILLING_CHANGED.format(self._entry.entry_id)
        )
