"""Tests for Meltem M-WRG support (meltem.py and the HVAC climate entity).

The expected payloads are the W 22F4 frames verified on a real
M-WRG-S M unit (32:150093, Nov 2026).
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate.const import (
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.ramses_cc.climate import (
    CLIMATE_DESCRIPTIONS,
    RamsesHvac,
)
from custom_components.ramses_cc.entity import (
    RamsesEntity,
    RamsesEntityDescription,
)
from custom_components.ramses_cc.meltem import (
    MELTEM_FAN_MODES,
    airflow_code,
    airflow_payload,
    fan_speed_airflow,
    hide_params_outside_meltem_set,
    is_meltem,
    meltem_fan_mode,
    meltem_hides_key,
    meltem_is_off,
    meltem_param_schema,
    rf_decodes_meltem,
)
from custom_components.ramses_cc.number import get_param_descriptions
from custom_components.ramses_cc.remote import (
    RamsesRemote,
    RamsesRemoteEntityDescription,
)
from custom_components.ramses_cc.schemas import SCH_SET_MELTEM_AIRFLOW
from ramses_rf.devices import HvacVentilator
from ramses_rf.strategies.base import HvacStrategyBase
from ramses_rf.strategies.orcon import OrconStrategy

FAN_ID = "32:150093"
REM_ID = "37:150093"


@pytest.mark.parametrize(
    ("fan_mode", "payload"),
    [
        ("off", "00200000000000000000200000"),
        ("low", "0060E400000000000000200000"),
        ("medium", "0060E500000000000000200000"),
        ("high", "0060E600000000000000200000"),
        ("boost", "000000000060E3000000200000"),
        ("supply_only", "0080CDC9000000000000200000"),  # Zuluft 50 / 10
        ("extract_only", "0080C9CD000000000000200000"),  # Abluft 10 / 50
    ],
)
def test_fan_mode_payloads_match_verified_frames(
    fan_mode: str, payload: str
) -> None:
    # Arrange / Act / Assert
    assert MELTEM_FAN_MODES[fan_mode] == payload


@pytest.mark.parametrize(
    ("supply", "extract", "payload"),
    [
        (10, 50, "0080C9CD000000000000200000"),  # extract-only (Abluft)
        (50, 10, "0080CDC9000000000000200000"),  # supply-only (Zuluft)
        (40, 40, "0060CC00000000000000200000"),  # free balanced level
        (40, None, "0060CC00000000000000200000"),  # extract defaults
        (0, 0, "00800000000000000000200000"),  # fans off, flaps open
    ],
)
def test_airflow_payload_matches_verified_frames(
    supply: int, extract: int | None, payload: str
) -> None:
    # Arrange / Act / Assert
    assert airflow_payload(supply, extract) == payload


@pytest.mark.parametrize("airflow", [-10, 5, 15, 110])
def test_airflow_code_rejects_invalid_values(airflow: int) -> None:
    # Arrange / Act / Assert
    with pytest.raises(ValueError, match="Airflow must be"):
        airflow_code(airflow)


def test_airflow_code_range() -> None:
    # Arrange / Act / Assert
    assert airflow_code(0) == 0
    assert airflow_code(10) == 0xC9
    assert airflow_code(100) == 0xD2


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("VMD-22RES22", True),
        ("vmd-22res22 ", True),
        ("VMD-15RMS86", False),
        (None, False),
        (MagicMock(), False),
    ],
)
def test_is_meltem(model: Any, expected: bool) -> None:
    # Arrange
    device = MagicMock()
    device.model = model

    # Act / Assert
    assert is_meltem(device) is expected


@pytest.mark.parametrize(
    ("fan_info", "expected"),
    [
        ("off", "off"),
        ("speed 10 temporary override", "boost"),
        ("speed 3, high", "speed 3"),  # level 3 = 30 m³/h, not "high"
        ("speed 6", "speed 6"),
        (None, None),
    ],
)
def test_meltem_fan_mode(fan_info: str | None, expected: str | None) -> None:
    # Arrange / Act / Assert
    assert meltem_fan_mode(fan_info) == expected


@pytest.mark.parametrize(
    ("supply", "exhaust", "expected"),
    [
        (0.5, 0.1, "supply_only"),  # 31DA supply 64 / exhaust 14 (÷ 200)
        (0.1, 0.5, "extract_only"),  # 31DA supply 14 / exhaust 64
        (0.1, 0.1, "speed 5"),  # balanced: not named
        (0.6, 0.2, "speed 5"),  # other unbalanced airflows: not named
        (None, 0.5, "speed 5"),
        (True, 0.5, "speed 5"),
    ],
)
def test_meltem_fan_mode_from_fan_speeds(
    supply: Any, exhaust: Any, expected: str
) -> None:
    # Arrange / Act / Assert
    assert meltem_fan_mode("speed 5, medium", supply, exhaust) == expected


def test_meltem_fan_mode_off_and_boost_ignore_fan_speeds() -> None:
    # Arrange / Act / Assert
    assert meltem_fan_mode("off", 0.5, 0.1) == "off"
    assert meltem_fan_mode("speed 10 temporary override", 0.5, 0.1) == "boost"


def test_fan_speed_airflow() -> None:
    # Arrange / Act / Assert
    assert fan_speed_airflow(0.5) == 50
    assert fan_speed_airflow(0.1) == 10
    assert fan_speed_airflow(1) == 100
    assert fan_speed_airflow(None) is None
    assert fan_speed_airflow("0.5") is None


def test_service_schema_validates_airflow() -> None:
    # Arrange
    entity = {"entity_id": "climate.meltem"}

    # Act
    data = SCH_SET_MELTEM_AIRFLOW({**entity, "supply": "10", "extract": 50})

    # Assert
    assert data["supply"] == 10
    assert data["extract"] == 50
    with pytest.raises(Exception):  # noqa: B017 - vol.Invalid subclass
        SCH_SET_MELTEM_AIRFLOW({**entity, "supply": 15})


def _meltem_hvac(
    model: str | None = "VMD-22RES22",
    bound_rem: str | None = REM_ID,
    rem_faked: bool = True,
) -> tuple[RamsesHvac, MagicMock, MagicMock]:
    """Return a RamsesHvac for a mock Meltem FAN plus its gateway."""
    device = MagicMock(spec=HvacVentilator)
    device.id = FAN_ID
    device.model = model
    device.get_bound_rem = MagicMock(return_value=bound_rem)
    device.get_configured_strategy = MagicMock(return_value=OrconStrategy())
    device.set_fan_mode = AsyncMock()
    device.hvac_state = MagicMock(
        supply_fan_speed=None, exhaust_fan_speed=None, fan_mode=None
    )
    gateway = MagicMock()
    gateway.async_send_raw_command = AsyncMock()
    device.gateway = gateway

    rem = MagicMock()
    rem.is_faked = rem_faked
    coordinator = MagicMock()
    coordinator.remotes = {}
    coordinator.get_device = MagicMock(return_value=rem if bound_rem else None)

    description = MagicMock()
    description.key = "hvac"
    hvac = RamsesHvac(coordinator, device, description)
    hvac.async_write_ha_state = MagicMock()
    return hvac, device, gateway


def _sent_packet(gateway: MagicMock) -> str:
    """Return the packet string of the single raw command sent."""
    gateway.async_send_raw_command.assert_awaited_once()
    return str(gateway.async_send_raw_command.await_args.args[0])


def test_fan_modes_meltem_replaces_strategy_modes() -> None:
    # Arrange
    hvac, _, _ = _meltem_hvac()

    # Act
    modes = hvac.fan_modes

    # Assert: W 22F4 modes only, no Orcon 22F1 modes such as "away"
    assert modes == [
        "off",
        "low",
        "medium",
        "high",
        "boost",
        "supply_only",
        "extract_only",
    ]


def test_fan_modes_non_meltem_unchanged() -> None:
    # Arrange
    hvac, _, _ = _meltem_hvac(model="VMD-15RMS86")
    hvac.hass = MagicMock()
    hvac.hass.config.language = "en"

    # Act
    modes = hvac.fan_modes

    # Assert
    assert modes is not None
    assert "away" in modes
    assert "auto" in modes


async def test_set_fan_mode_meltem_sends_w_22f4_from_bound_rem() -> None:
    # Arrange
    hvac, device, gateway = _meltem_hvac()

    # Act
    await hvac.async_set_fan_mode("high")

    # Assert
    packet = _sent_packet(gateway)
    assert " W " in f" {packet} "
    assert REM_ID in packet
    assert FAN_ID in packet
    assert "22F4" in packet
    assert "0060E600000000000000200000" in packet
    device.set_fan_mode.assert_not_called()
    hvac.async_write_ha_state.assert_not_called()


async def test_set_fan_mode_meltem_extract_only() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac()

    # Act
    await hvac.async_set_fan_mode("extract_only")

    # Assert: mode 4, supply 10 / extract 50 m³/h
    assert "0080C9CD000000000000200000" in _sent_packet(gateway)


async def test_set_fan_mode_meltem_without_bound_rem_raises() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac(bound_rem=None)

    # Act / Assert
    with pytest.raises(HomeAssistantError, match="bound, faked remote"):
        await hvac.async_set_fan_mode("low")
    gateway.async_send_raw_command.assert_not_called()


async def test_set_fan_mode_meltem_rem_not_faked_raises() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac(rem_faked=False)

    # Act / Assert
    with pytest.raises(HomeAssistantError, match="bound, faked remote"):
        await hvac.async_set_fan_mode("low")
    gateway.async_send_raw_command.assert_not_called()


async def test_set_fan_mode_meltem_user_command_takes_priority() -> None:
    # Arrange: a FAN _commands template overrides the built-in "low"
    hvac, _, gateway = _meltem_hvac()
    hvac.coordinator.remotes = {
        FAN_ID: {
            "low": {
                "verb": "W",
                "code": "22F4",
                "payload": "0060CC00000000000000200000",
            }
        }
    }

    # Act
    await hvac.async_set_fan_mode("low")

    # Assert
    assert "0060CC00000000000000200000" in _sent_packet(gateway)


async def test_set_hvac_mode_auto_meltem_sets_low() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac()

    # Act
    await hvac.async_set_hvac_mode(HVACMode.AUTO)

    # Assert
    assert "0060E400000000000000200000" in _sent_packet(gateway)


async def test_set_hvac_mode_off_meltem_sets_off() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac()

    # Act
    await hvac.async_set_hvac_mode(HVACMode.OFF)

    # Assert
    assert "00200000000000000000200000" in _sent_packet(gateway)


def test_hvac_supports_turn_on_and_off() -> None:
    # Arrange
    hvac, _, _ = _meltem_hvac()

    # Act
    features = hvac.supported_features

    # Assert: needed for climate.turn_on / turn_off (power button)
    assert features & ClimateEntityFeature.TURN_OFF
    assert features & ClimateEntityFeature.TURN_ON


async def test_turn_off_meltem_sends_off() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac()

    # Act
    await hvac.async_turn_off()

    # Assert
    assert "00200000000000000000200000" in _sent_packet(gateway)


async def test_turn_on_meltem_sends_low() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac()

    # Act
    await hvac.async_turn_on()

    # Assert
    assert "0060E400000000000000200000" in _sent_packet(gateway)


async def test_set_meltem_airflow_sends_unbalanced() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac()

    # Act
    await hvac.async_set_meltem_airflow(supply=10, extract=50)

    # Assert
    assert "0080C9CD000000000000200000" in _sent_packet(gateway)


async def test_set_meltem_airflow_rejects_non_meltem() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac(model="VMD-15RMS86")

    # Act / Assert
    with pytest.raises(ServiceValidationError, match="not a Meltem"):
        await hvac.async_set_meltem_airflow(supply=10)
    gateway.async_send_raw_command.assert_not_called()


async def test_set_meltem_airflow_rejects_invalid_airflow() -> None:
    # Arrange
    hvac, _, gateway = _meltem_hvac()

    # Act / Assert
    with pytest.raises(ServiceValidationError, match="Airflow must be"):
        await hvac.async_set_meltem_airflow(supply=15)
    gateway.async_send_raw_command.assert_not_called()


async def test_set_meltem_airflow_without_gateway_raises() -> None:
    # Arrange
    hvac, device, _ = _meltem_hvac()
    device.gateway = None

    # Act / Assert
    with pytest.raises(HomeAssistantError, match="Gateway unavailable"):
        await hvac.async_set_meltem_airflow(supply=10)


def test_fan_mode_meltem_uses_meltem_mapping() -> None:
    # Arrange
    hvac, _, _ = _meltem_hvac()
    hvac._get_effective_fan_info = MagicMock(  # type: ignore[method-assign]
        return_value="speed 3, high"
    )

    # Act / Assert: level 3 is not normalised to Orcon "high"
    assert hvac.fan_mode == "speed 3"


def test_fan_mode_meltem_extract_only_from_hvac_state() -> None:
    # Arrange: 31DA fan level 5, supply 10 / exhaust 50 m³/h
    hvac, device, _ = _meltem_hvac()
    hvac._get_effective_fan_info = MagicMock(  # type: ignore[method-assign]
        return_value="speed 5, medium"
    )
    device.hvac_state.supply_fan_speed = 0.1
    device.hvac_state.exhaust_fan_speed = 0.5

    # Act / Assert
    assert hvac.fan_mode == "extract_only"


def test_meltem_is_off() -> None:
    # Arrange / Act / Assert: 22F4 mode byte 0x20 decodes as "paused"
    assert meltem_is_off("paused") is True
    assert meltem_is_off("manual") is False
    assert meltem_is_off(None) is False


def test_meltem_off_from_22f4_overrides_stale_fan_info() -> None:
    # Arrange: ramses_rf kept "speed 1, low" after the unit's 31DA "off"
    hvac, device, _ = _meltem_hvac()
    hvac._get_cached_fan_info = MagicMock(  # type: ignore[method-assign]
        return_value="speed 1, low"
    )
    device.hvac_state.fan_mode = "paused"

    # Act / Assert
    assert hvac.fan_mode == "off"
    assert hvac.hvac_mode == HVACMode.OFF


def test_meltem_on_ignores_22f4_when_not_paused() -> None:
    # Arrange
    hvac, device, _ = _meltem_hvac()
    hvac._get_cached_fan_info = MagicMock(  # type: ignore[method-assign]
        return_value="speed 1, low"
    )
    device.hvac_state.fan_mode = "manual"

    # Act / Assert
    assert hvac.fan_mode == "speed 1"
    assert hvac.hvac_mode == HVACMode.AUTO


def _meltem_remote(
    model: str | None = "VMD-22RES22",
) -> tuple[RamsesRemote, MagicMock, MagicMock]:
    """Return the FAN's RamsesRemote for a mock Meltem FAN."""
    hvac, device, gateway = _meltem_hvac(model=model)
    remote = RamsesRemote(
        hvac.coordinator, device, RamsesRemoteEntityDescription(key="remote")
    )
    return remote, device, gateway


async def test_remote_turn_off_meltem_sends_off() -> None:
    # Arrange
    remote, _, gateway = _meltem_remote()

    # Act
    await remote.async_turn_off()

    # Assert: sent from the bound REM, like the climate entity
    packet = _sent_packet(gateway)
    assert REM_ID in packet
    assert "00200000000000000000200000" in packet


async def test_remote_turn_on_meltem_sends_low() -> None:
    # Arrange
    remote, _, gateway = _meltem_remote()

    # Act
    await remote.async_turn_on()

    # Assert
    assert "0060E400000000000000200000" in _sent_packet(gateway)


async def test_remote_turn_off_non_meltem_sends_nothing() -> None:
    # Arrange
    remote, _, gateway = _meltem_remote(model="VMD-15RMS86")

    # Act
    await remote.async_turn_off()
    await remote.async_turn_on()

    # Assert: unchanged no-op for other FANs
    gateway.async_send_raw_command.assert_not_called()


def test_remote_is_on_follows_meltem_state() -> None:
    # Arrange
    remote, device, _ = _meltem_remote()

    # Act / Assert
    device.hvac_state.fan_mode = "paused"
    assert remote.is_on is False
    device.hvac_state.fan_mode = "manual"
    assert remote.is_on is True


def test_remote_is_on_non_meltem_always_on() -> None:
    # Arrange
    remote, device, _ = _meltem_remote(model="VMD-15RMS86")
    device.hvac_state.fan_mode = "paused"

    # Act / Assert
    assert remote.is_on is True


# --- hide entities a Meltem unit never fills -------------------------------


def _meltem_entity(
    key: str, model: str | None = "VMD-22RES22"
) -> tuple[RamsesEntity, MagicMock]:
    """Return a RamsesEntity on a mock Meltem FAN, with a mock registry."""
    device = MagicMock(spec=HvacVentilator)
    device.id = FAN_ID
    device.model = model
    entity = RamsesEntity(
        MagicMock(), device, RamsesEntityDescription(key=key)
    )
    entity.hass = MagicMock()
    entity.entity_id = f"sensor.32_150093_{key.lower()}"
    registry = MagicMock()
    registry.async_get.return_value = MagicMock(hidden_by=None, options={})
    return entity, registry


def _hide(entity: RamsesEntity, registry: MagicMock) -> None:
    """Run the hide check with the mock registry."""
    with patch(
        "custom_components.ramses_cc.entity.er.async_get",
        return_value=registry,
    ):
        entity._hide_unused_meltem_entity()


def test_unused_meltem_entity_hidden_by_default() -> None:
    # Arrange
    unused, _ = _meltem_entity("indoor_humidity")
    used, _ = _meltem_entity("supply_fan_speed")
    other_fan, _ = _meltem_entity("indoor_humidity", model="VMD-15RMS86")

    # Act / Assert
    assert unused.entity_registry_visible_default is False
    assert used.entity_registry_visible_default is True
    assert other_fan.entity_registry_visible_default is True


def test_unused_meltem_entity_hidden_once_with_marker() -> None:
    # Arrange
    entity, registry = _meltem_entity("param_CF")

    # Act
    _hide(entity, registry)
    _hide(entity, registry)  # second call is a no-op

    # Assert
    registry.async_update_entity.assert_called_once_with(
        entity.entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION
    )
    registry.async_update_entity_options.assert_called_once_with(
        entity.entity_id, "ramses_cc", {"meltem_hidden": True}
    )


def test_unhidden_meltem_entity_stays_visible() -> None:
    # Arrange: hidden before, then unhidden by the user
    entity, registry = _meltem_entity("frost_cycle")
    registry.async_get.return_value = MagicMock(
        hidden_by=None, options={"ramses_cc": {"meltem_hidden": True}}
    )

    # Act
    _hide(entity, registry)

    # Assert
    registry.async_update_entity.assert_not_called()
    registry.async_update_entity_options.assert_not_called()


def test_user_hidden_meltem_entity_keeps_user_hider() -> None:
    # Arrange
    entity, registry = _meltem_entity("co2_level")
    registry.async_get.return_value = MagicMock(
        hidden_by=er.RegistryEntryHider.USER, options={}
    )

    # Act
    _hide(entity, registry)

    # Assert: only the marker is set
    registry.async_update_entity.assert_not_called()
    registry.async_update_entity_options.assert_called_once()


def test_meltem_hide_retried_until_model_known() -> None:
    # Arrange: 10E0 not received yet
    entity, registry = _meltem_entity("indoor_temp", model=None)

    # Act
    _hide(entity, registry)
    entity._device.model = "VMD-22RES22"
    _hide(entity, registry)

    # Assert
    registry.async_update_entity.assert_called_once()


def test_used_or_non_meltem_entity_never_hidden() -> None:
    # Arrange
    used, used_reg = _meltem_entity("exhaust_fan_speed")
    other, other_reg = _meltem_entity("indoor_temp", model="VMD-15RMS86")

    # Act
    _hide(used, used_reg)
    _hide(other, other_reg)

    # Assert
    used_reg.async_update_entity.assert_not_called()
    other_reg.async_update_entity.assert_not_called()


@pytest.mark.parametrize(
    ("key", "hidden"),
    [
        ("param_65", True),  # Kennzahl 101 under an Orcon name
        ("param_CF", True),
        ("fan_info", True),
        ("fan_mode", True),
        ("indoor_humidity", True),
        ("polling_interval", False),
        ("supply_fan_speed", False),
        ("exhaust_temp", False),
        ("remaining_mins", False),
        (None, False),
    ],
)
def test_meltem_hides_key(key: str | None, hidden: bool) -> None:
    # Arrange / Act / Assert
    assert meltem_hides_key(key) is hidden


def test_hvac_description_has_fan_mode_translation_key() -> None:
    # Arrange
    description = next(d for d in CLIMATE_DESCRIPTIONS if d.key == "hvac")

    # Act / Assert: translations name boost/supply_only/extract_only
    assert description.translation_key == "hvac"
    assert description.name is None  # still named after the device


# --- with ramses_rf's Meltem strategy (ramses_rf > 0.61.4) -------------------


class _RfMeltemStrategy(HvacStrategyBase):
    """Stand-in for ramses_rf's MeltemStrategy (not in ramses_rf 0.61.4)."""

    scheme = "meltem"

    @property
    def fan_params(self) -> dict[str, Any]:
        return {
            "0D": SimpleNamespace(
                description="LOW (level I) airflow (m³/h)",
                min_value=0,
                max_value=100,
                precision=10,
                data_type="00",
                data_unit="m³/h",
            )
        }


def _rf_meltem_device() -> MagicMock:
    device = MagicMock(spec=HvacVentilator)
    device.id = FAN_ID
    device.model = "VMD-22RES22"
    device.get_configured_strategy = MagicMock(
        return_value=_RfMeltemStrategy()
    )
    return device


def test_meltem_is_off_accepts_rf_meltem_name() -> None:
    # Arrange / Act / Assert: "paused" (generic decode), "off" (Meltem)
    assert meltem_is_off("off") is True
    assert meltem_is_off("paused") is True


def test_rf_decodes_meltem() -> None:
    # Arrange
    orcon = MagicMock(spec=HvacVentilator)
    orcon.get_configured_strategy = MagicMock(return_value=OrconStrategy())

    # Act / Assert
    assert rf_decodes_meltem(_rf_meltem_device()) is True
    assert rf_decodes_meltem(orcon) is False


def test_meltem_param_schema_from_rf_strategy() -> None:
    # Arrange
    orcon = MagicMock(spec=HvacVentilator)
    orcon.get_configured_strategy = MagicMock(return_value=OrconStrategy())

    # Act
    schema = meltem_param_schema(_rf_meltem_device())

    # Assert
    assert schema == {
        "0D": {
            "description": "LOW (level I) airflow (m³/h)",
            "min_value": 0,
            "max_value": 100,
            "precision": 10,
            "data_type": "00",
            "data_unit": "m³/h",
        }
    }
    assert meltem_param_schema(orcon) is None


@pytest.mark.parametrize(
    ("key", "hidden"),
    [
        ("fan_mode", False),  # decoded from 22F4
        ("fan_rate", False),  # airflow
        ("filter_remaining", False),  # filter days from 10D0
        ("param_0D", False),  # Meltem set with correct names
        ("param_0d", False),  # key case doesn't matter
        ("param_CF", True),  # Orcon ID left over, not in the Meltem set
        ("param_3E", True),
        ("fan_info", True),  # still Orcon labels
        ("indoor_humidity", True),
        ("has_fault", True),
    ],
)
def test_meltem_hides_key_with_rf_decoding(key: str, hidden: bool) -> None:
    # Arrange / Act / Assert
    assert (
        meltem_hides_key(key, rf_decodes=True, param_ids={"0D", "54"})
        is hidden
    )


def test_orcon_param_rehidden_after_wrong_unhide() -> None:
    # Arrange: unhidden (marker removed) by the first rf-decoding version
    entity, registry = _meltem_entity("param_CF")
    entity._device = _rf_meltem_device()

    # Act
    _hide(entity, registry)

    # Assert: hidden again, with the marker
    registry.async_update_entity.assert_called_once_with(
        entity.entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION
    )
    registry.async_update_entity_options.assert_called_once_with(
        entity.entity_id, "ramses_cc", {"meltem_hidden": True}
    )


def test_entity_hidden_before_is_unhidden_with_rf_decoding() -> None:
    # Arrange: hidden by ramses_cc while ramses_rf decoded it as Orcon
    entity, registry = _meltem_entity("fan_rate")
    entity._device = _rf_meltem_device()
    registry.async_get.return_value = MagicMock(
        hidden_by=er.RegistryEntryHider.INTEGRATION,
        options={"ramses_cc": {"meltem_hidden": True}},
    )

    # Act
    _hide(entity, registry)

    # Assert
    registry.async_update_entity.assert_called_once_with(
        entity.entity_id, hidden_by=None
    )
    registry.async_update_entity_options.assert_called_once_with(
        entity.entity_id, "ramses_cc", {}
    )


def test_user_hidden_entity_stays_hidden_with_rf_decoding() -> None:
    # Arrange: the user hid it themselves
    entity, registry = _meltem_entity("fan_rate")
    entity._device = _rf_meltem_device()
    registry.async_get.return_value = MagicMock(
        hidden_by=er.RegistryEntryHider.USER,
        options={"ramses_cc": {"meltem_hidden": True}},
    )

    # Act
    _hide(entity, registry)

    # Assert: only the marker is cleared
    registry.async_update_entity.assert_not_called()
    registry.async_update_entity_options.assert_called_once_with(
        entity.entity_id, "ramses_cc", {}
    )


def test_never_hidden_entity_untouched_with_rf_decoding() -> None:
    # Arrange
    entity, registry = _meltem_entity("param_0D")
    entity._device = _rf_meltem_device()

    # Act
    _hide(entity, registry)

    # Assert
    registry.async_update_entity.assert_not_called()
    registry.async_update_entity_options.assert_not_called()
    assert entity.entity_registry_visible_default is True


def test_param_descriptions_use_meltem_set() -> None:
    # Arrange
    device = _rf_meltem_device()
    device.supports_2411 = True

    # Act
    descriptions = get_param_descriptions(device)

    # Assert
    assert [d.key for d in descriptions] == ["param_0D"]
    assert descriptions[0].name == "LOW (level I) airflow (m³/h)"
    assert descriptions[0].unit_of_measurement == "m³/h"


def test_real_rf_meltem_strategy_if_available() -> None:
    # Arrange: ramses_rf with its Meltem strategy (skipped on 0.61.4)
    meltem = pytest.importorskip("ramses_rf.strategies.meltem")
    device = MagicMock(spec=HvacVentilator)
    device.model = "VMD-22RES22"
    device.get_configured_strategy = MagicMock(
        return_value=meltem.MeltemStrategy()
    )

    # Act
    schema = meltem_param_schema(device)

    # Assert
    assert rf_decodes_meltem(device) is True
    assert schema is not None
    assert schema["0D"]["description"] == "LOW (level I) airflow (m³/h)"
    assert "5D" not in schema  # factory reset


@pytest.mark.parametrize(
    ("rf_mode", "expected"),
    [
        ("medium", "medium"),  # decoded by ramses_rf from 22F4
        ("extract_only", "extract_only"),
        ("off", "off"),
        ("manual", "speed 4"),  # free airflow: from the 31DA level
    ],
)
def test_climate_fan_mode_from_rf_meltem_decoding(
    rf_mode: str, expected: str
) -> None:
    # Arrange
    hvac, device, _ = _meltem_hvac()
    device.get_configured_strategy = MagicMock(
        return_value=_RfMeltemStrategy()
    )
    device.hvac_state.fan_mode = rf_mode
    hvac._get_cached_fan_info = MagicMock(  # type: ignore[method-assign]
        return_value="speed 4"
    )

    # Act / Assert
    assert hvac.fan_mode == expected


def test_climate_fan_mode_ignores_rf_mode_without_meltem_strategy() -> None:
    # Arrange: ramses_rf 0.61.4 decodes 22F4 mode 3 as "manual" too
    hvac, device, _ = _meltem_hvac()
    device.hvac_state.fan_mode = "medium"  # e.g. stale or foreign value
    hvac._get_cached_fan_info = MagicMock(  # type: ignore[method-assign]
        return_value="speed 3, high"
    )

    # Act / Assert
    assert hvac.fan_mode == "speed 3"


def _registry_with(*entries: MagicMock) -> MagicMock:
    registry = MagicMock()
    registry.entities = {e.entity_id: e for e in entries}
    return registry


def _reg_entry(
    unique_id: str,
    hidden_by: Any = None,
    options: dict[str, Any] | None = None,
) -> MagicMock:
    entry = MagicMock()
    entry.platform = "ramses_cc"
    entry.unique_id = unique_id
    entry.entity_id = f"number.{unique_id.replace(':', '_').replace('-', '_')}"
    entry.hidden_by = hidden_by
    entry.options = options or {}
    return entry


def test_hide_params_outside_meltem_set() -> None:
    # Arrange: a leftover Orcon param, a Meltem param, a user-unhidden one
    orcon = _reg_entry(f"{FAN_ID}-param_CF", options={"ramses_cc": {}})
    meltem = _reg_entry(f"{FAN_ID}-param_0D")
    user = _reg_entry(
        f"{FAN_ID}-param_3E", options={"ramses_cc": {"meltem_hidden": True}}
    )
    other_fan = _reg_entry("32:999999-param_CF")
    registry = _registry_with(orcon, meltem, user, other_fan)

    # Act
    with patch(
        "custom_components.ramses_cc.meltem.er.async_get",
        return_value=registry,
    ):
        hidden = hide_params_outside_meltem_set(
            MagicMock(), _rf_meltem_device()
        )

    # Assert: only the leftover Orcon param of this unit
    assert hidden == 1
    registry.async_update_entity.assert_called_once_with(
        orcon.entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION
    )
    registry.async_update_entity_options.assert_called_once_with(
        orcon.entity_id, "ramses_cc", {"meltem_hidden": True}
    )


def test_hide_params_outside_meltem_set_needs_rf_meltem() -> None:
    # Arrange: Meltem model, but ramses_rf 0.61.x without the strategy
    device = MagicMock(spec=HvacVentilator)
    device.id = FAN_ID
    device.model = "VMD-22RES22"
    registry = _registry_with(_reg_entry(f"{FAN_ID}-param_CF"))

    # Act
    with patch(
        "custom_components.ramses_cc.meltem.er.async_get",
        return_value=registry,
    ):
        hidden = hide_params_outside_meltem_set(MagicMock(), device)

    # Assert: the per-entity rule handles that case
    assert hidden == 0
    registry.async_update_entity.assert_not_called()
