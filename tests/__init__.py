"""Home Assistant test helpers across the supported Core versions."""

try:
    from pytest_homeassistant.common import MockConfigEntry, MockUser
except ModuleNotFoundError as err:
    if err.name != "pytest_homeassistant":
        raise
    from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

__all__ = ["MockConfigEntry", "MockUser"]
