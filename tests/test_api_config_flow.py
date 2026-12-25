"""Account setup, reconfiguration, and reauthentication for paid API access."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant import config_entries, data_entry_flow
from homeassistant.helpers import selector
import pytest
import voluptuous as vol

from custom_components.openai_oauth_conversation.auth import OAuthTokenData
from custom_components.openai_oauth_conversation.config_flow import (
    ChatGPTOAuthConfigFlow,
    _account_defaults,
    _profile_schema,
)
from custom_components.openai_oauth_conversation.const import (
    CONF_ACCESS_TOKEN,
    CONF_ACCOUNT_ID,
    CONF_API_IMAGE_MODEL,
    CONF_API_KEY,
    CONF_CONNECTION_MODE,
    CONF_IMAGE_MODEL,
    CONF_MODEL,
    CONF_REFRESH_TOKEN,
    CONNECTION_API,
    CONNECTION_OAUTH,
    CONNECTION_OAUTH_API_IMAGES,
    DOMAIN,
)
from custom_components.openai_oauth_conversation.exceptions import (
    AuthenticationError,
    BackendUnavailableError,
)
from custom_components.openai_oauth_conversation.image_models import (
    DEFAULT_API_IMAGE_MODEL,
)

from . import MockConfigEntry

MODULE = f"custom_components.{DOMAIN}.config_flow"
KEY = "sk-fake-for-flow-tests"
RENDERER = "gpt-image-2.5-sunburst"
TOKENS = OAuthTokenData("access", "refresh", 4_000_000_000_000, "test-account")


@pytest.fixture
def connections():
    """Exercise the Home Assistant flow manager without making network calls."""
    with (
        patch("homeassistant.config_entries.async_process_deps_reqs", AsyncMock()),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_setup",
            AsyncMock(return_value=True),
        ),
        patch("homeassistant.config_entries.ConfigEntries.async_schedule_reload"),
        patch(
            f"{MODULE}.ChatGPTOAuthClient.async_validate_api_key", autospec=True
        ) as validate,
        patch(
            f"{MODULE}.ChatGPTOAuthClient.async_test_connection", autospec=True
        ) as oauth,
        patch(
            f"{MODULE}.async_exchange_authorization_code", return_value=TOKENS
        ) as exchange,
    ):
        yield validate, oauth, exchange


def _entry(hass, mode, **data):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=ChatGPTOAuthConfigFlow.VERSION,
        title="Existing account",
        unique_id="stable-id",
        data={CONF_CONNECTION_MODE: mode, **data},
    )
    entry.add_to_hass(hass)
    return entry


async def _configure(hass, mode, entry=None):
    flow = hass.config_entries.flow
    context = (
        {"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        if entry
        else {"source": config_entries.SOURCE_USER}
    )
    result = await flow.async_init(DOMAIN, context=context)
    assert CONF_API_KEY not in result["data_schema"].schema
    result = await flow.async_configure(
        result["flow_id"], {CONF_CONNECTION_MODE: mode, CONF_MODEL: "gpt-6.2-sol"}
    )
    assert result["step_id"] == ("reconfigure_reasoning" if entry else "reasoning")
    return await flow.async_configure(result["flow_id"], {})


async def _reauth(hass, entry):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )


async def test_api_setup_without_oauth_and_duplicate_rejected(hass, connections):
    """Only key validation is needed and credentials stay out of assistant profiles."""
    validate, oauth, exchange = connections
    result = await _configure(hass, CONNECTION_API)
    assert result["step_id"] == "api_settings"
    schema = result["data_schema"]
    assert (
        schema.schema[CONF_API_KEY].config["type"] == selector.TextSelectorType.PASSWORD
    )
    with pytest.raises(vol.Invalid):
        schema({})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: f" {KEY} ", CONF_API_IMAGE_MODEL: RENDERER}
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.data[CONF_API_KEY] == KEY
    assert entry.data[CONF_API_IMAGE_MODEL] == RENDERER
    assert entry.data[CONF_CONNECTION_MODE] == CONNECTION_API
    assert entry.unique_id and KEY not in entry.unique_id
    assert CONF_ACCESS_TOKEN not in entry.data
    assert CONF_REFRESH_TOKEN not in entry.data
    assert validate.await_args.args[0].entry.data[CONF_API_KEY] == KEY
    oauth.assert_not_awaited()
    exchange.assert_not_awaited()

    defaults = _account_defaults(entry.data)
    assert CONF_API_KEY not in defaults
    profile = _profile_schema(defaults, name_default="Assistant")
    assert not {
        CONF_API_KEY,
        CONF_CONNECTION_MODE,
        CONF_API_IMAGE_MODEL,
        CONF_IMAGE_MODEL,
    }.intersection(profile.schema)
    result = await _configure(hass, CONNECTION_API)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: KEY}
    )
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("failure", "errors"),
    [
        (AuthenticationError(KEY), {CONF_API_KEY: "invalid_api_key"}),
        (BackendUnavailableError(KEY), {"base": "cannot_connect"}),
    ],
)
async def test_validation_error_never_prefills_or_displays_key(
    hass, connections, failure, errors
):
    validate, oauth, _ = connections
    validate.side_effect = failure
    result = await _configure(hass, CONNECTION_OAUTH_API_IMAGES)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: KEY}
    )
    assert result["step_id"] == "api_settings"
    assert result["errors"] == errors
    assert KEY not in str(result["data_schema"])
    assert KEY not in str(result.get("description_placeholders"))
    assert not hass.config_entries.async_entries(DOMAIN)
    oauth.assert_not_awaited()


async def test_mixed_setup_and_oauth_reauth_preserve_api_settings(hass, connections):
    validate, oauth, exchange = connections
    flow = hass.config_entries.flow
    result = await _configure(hass, CONNECTION_OAUTH_API_IMAGES)
    result = await flow.async_configure(result["flow_id"], {CONF_API_KEY: KEY})
    assert result["step_id"] == "auth_manual"
    assert KEY not in str(result["description_placeholders"])
    assert not hass.config_entries.async_entries(DOMAIN)
    result = await flow.async_configure(result["flow_id"], {"callback_url": "code"})
    entry = result["result"]
    assert entry.unique_id == TOKENS.account_id
    assert entry.data[CONF_ACCESS_TOKEN] == TOKENS.access_token
    assert entry.data[CONF_API_IMAGE_MODEL] == DEFAULT_API_IMAGE_MODEL
    assert entry.data[CONF_CONNECTION_MODE] == CONNECTION_OAUTH_API_IMAGES
    assert entry.data[CONF_API_KEY] == KEY

    exchange.return_value = OAuthTokenData(
        "new", "new-refresh", 4_000_000_000_000, TOKENS.account_id
    )
    result = await _reauth(hass, entry)
    assert result["step_id"] == "auth_manual"
    result = await flow.async_configure(
        result["flow_id"], {"callback_url": "another-code"}
    )
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == KEY
    assert entry.data[CONF_REFRESH_TOKEN] == "new-refresh"
    assert entry.data[CONF_API_IMAGE_MODEL] == DEFAULT_API_IMAGE_MODEL
    validate.assert_awaited_once()
    assert oauth.await_count == 2


async def test_switch_modes_keep_key_on_blank_and_remove_it_for_oauth(
    hass, connections
):
    validate, oauth, exchange = connections
    flow = hass.config_entries.flow
    entry = _entry(hass, CONNECTION_OAUTH, **TOKENS.as_config_data())
    result = await _configure(hass, CONNECTION_API, entry)
    assert result["step_id"] == "api_settings"
    assert entry.data[CONF_CONNECTION_MODE] == CONNECTION_OAUTH
    await flow.async_configure(result["flow_id"], {CONF_API_KEY: KEY})
    assert entry.data[CONF_CONNECTION_MODE] == CONNECTION_API

    result = await _configure(hass, CONNECTION_OAUTH_API_IMAGES, entry)
    assert result["step_id"] == "api_settings"
    assert CONF_API_KEY not in result["data_schema"]({})
    assert KEY not in str(result["data_schema"])
    result = await flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "", CONF_API_IMAGE_MODEL: RENDERER}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_API_KEY] == KEY
    assert entry.data[CONF_API_IMAGE_MODEL] == RENDERER
    assert entry.data[CONF_REFRESH_TOKEN] == TOKENS.refresh_token
    assert entry.data[CONF_CONNECTION_MODE] == CONNECTION_OAUTH_API_IMAGES
    assert validate.await_count == 2

    result = await _configure(hass, CONNECTION_OAUTH, entry)
    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == "stable-id"
    assert CONF_API_KEY not in entry.data
    assert CONF_API_IMAGE_MODEL not in entry.data
    assert entry.data[CONF_ACCESS_TOKEN] == TOKENS.access_token
    oauth.assert_not_awaited()
    exchange.assert_not_awaited()


async def test_api_key_reauth_and_first_oauth_login(hass, connections):
    validate, oauth, _ = connections
    flow = hass.config_entries.flow
    entry = _entry(hass, CONNECTION_API, api_key=KEY, api_image_model=RENDERER)
    result = await _reauth(hass, entry)
    assert result["step_id"] == "api_settings"
    with pytest.raises(vol.Invalid):
        result["data_schema"]({})
    result = await flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "replacement-key"}
    )
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == "replacement-key"
    assert entry.data[CONF_API_IMAGE_MODEL] == RENDERER
    assert entry.unique_id == "stable-id"
    validate.assert_awaited_once()
    oauth.assert_not_awaited()

    result = await _configure(hass, CONNECTION_OAUTH, entry)
    assert result["step_id"] == "auth_manual"
    assert entry.data[CONF_CONNECTION_MODE] == CONNECTION_API
    assert entry.data[CONF_API_KEY] == "replacement-key"
    result = await flow.async_configure(result["flow_id"], {"callback_url": "code"})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_ACCOUNT_ID] == TOKENS.account_id
    assert entry.unique_id == "stable-id"
    assert CONF_API_KEY not in entry.data


async def test_oauth_reauth_cannot_silently_change_account(hass, connections):
    _, oauth, _ = connections
    entry = _entry(
        hass, CONNECTION_OAUTH, account_id="different-account", refresh_token="old"
    )
    result = await _reauth(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback_url": "code"}
    )
    assert result["reason"] == "unique_id_mismatch"
    assert entry.data[CONF_REFRESH_TOKEN] == "old"
    oauth.assert_not_awaited()
