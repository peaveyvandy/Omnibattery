"""AECC local TCP connection flow."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .setup import DriverSetup, FlowKind, ReplacesBattery, SetupContext
from ..const import (
    CONF_AECC_MODBUS_TELEMETRY_ENABLED,
    CONF_DC_PV_CONNECTED,
    CONF_FULL_CHARGE_VOLTAGE_TAPER_ENABLED,
)

_LOGGER = logging.getLogger(__name__)

BRAND = "aecc"
STEP_CONNECTION = "battery_connection_aecc"
STEP_RECONFIGURE = "reconfigure_battery_aecc"
CAPACITY_KEY = "battery_capacity_kwh"
PORT_DEFAULT = 8080
MAX_POWER_W = 2400
DEFAULT_POWER_W = 800


async def _probe(
    host: str, port: int, *, modbus_telemetry_enabled: bool = True
) -> bool:
    from .aecc import AeccTcpDriver

    _LOGGER.info("Probing AECC device at %s:%s", host, port)
    return await AeccTcpDriver.probe(
        host, port, modbus_telemetry_enabled=modbus_telemetry_enabled
    )


def _battery_config(user_input: dict[str, Any], current: dict) -> dict[str, Any]:
    return {
        CONF_NAME: user_input[CONF_NAME].strip(),
        CONF_HOST: user_input[CONF_HOST].strip(),
        CONF_PORT: int(user_input.get(CONF_PORT, PORT_DEFAULT)),
        "brand": BRAND,
        "manufacturer": user_input.get("manufacturer", "Sunpura").strip() or "AECC",
        "model": user_input.get("model", "S2400").strip() or "S2400",
        CONF_AECC_MODBUS_TELEMETRY_ENABLED: user_input.get(
            CONF_AECC_MODBUS_TELEMETRY_ENABLED,
            current.get(CONF_AECC_MODBUS_TELEMETRY_ENABLED, True),
        ),
        "max_charge_power": current.get("max_charge_power", DEFAULT_POWER_W),
        "max_discharge_power": current.get("max_discharge_power", DEFAULT_POWER_W),
    }


def _connection_schema(
    current: dict, default_name: str, *, port_required: bool
) -> vol.Schema:
    port_field = vol.Required if port_required else vol.Optional
    fields = {
        vol.Required(CONF_NAME, default=current.get(CONF_NAME, default_name)): str,
        vol.Required(CONF_HOST, default=current.get(CONF_HOST, "")): str,
        port_field(CONF_PORT, default=current.get(CONF_PORT, PORT_DEFAULT)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
        vol.Required("manufacturer", default=current.get("manufacturer", "Sunpura")): str,
        vol.Required("model", default=current.get("model", "S2400")): str,
        vol.Required(
            CONF_AECC_MODBUS_TELEMETRY_ENABLED,
            default=current.get(CONF_AECC_MODBUS_TELEMETRY_ENABLED, True),
        ): BooleanSelector(),
    }
    return vol.Schema(fields)


async def _connection(
    flow, user_input: dict[str, Any] | None, ctx: SetupContext
) -> FlowResult | dict:
    battery_num = flow.battery_index + 1
    current = (ctx.battery or {}) if ctx.kind is FlowKind.OPTIONS else {}
    errors = {}
    if user_input is not None:
        config = _battery_config(user_input, current)
        unchanged_options_endpoint = (
            ctx.kind is FlowKind.OPTIONS
            and str(current.get(CONF_HOST) or "").strip() == config[CONF_HOST]
            and int(current.get(CONF_PORT) or PORT_DEFAULT) == config[CONF_PORT]
        )
        if unchanged_options_endpoint or await _probe(
            config[CONF_HOST],
            config[CONF_PORT],
            modbus_telemetry_enabled=config[CONF_AECC_MODBUS_TELEMETRY_ENABLED],
        ):
            return config
        errors["base"] = "cannot_connect"

    return flow.async_show_form(
        step_id=STEP_CONNECTION,
        data_schema=_connection_schema(
            current, f"Sunpura S2400 {battery_num}", port_required=False
        ),
        errors=errors,
        description_placeholders={"battery_num": str(battery_num)},
    )


async def _reconfigure(
    flow, user_input: dict[str, Any] | None, ctx: SetupContext
) -> FlowResult | dict:
    current = ctx.battery or {}
    battery_num = flow.battery_index + 1
    errors = {}
    if user_input is not None:
        config = _battery_config(user_input, current)
        if await _probe(
            config[CONF_HOST],
            config[CONF_PORT],
            modbus_telemetry_enabled=config[CONF_AECC_MODBUS_TELEMETRY_ENABLED],
        ):
            old_host = current.get(CONF_HOST)
            old_port = current.get(CONF_PORT)
            if old_host and old_port and (
                old_host != config[CONF_HOST] or old_port != config[CONF_PORT]
            ):
                flow._migrate_battery_registry_ids(
                    ctx.entry,
                    old_host,
                    old_port,
                    config[CONF_HOST],
                    config[CONF_PORT],
                )
            return ReplacesBattery(current | config)
        errors["base"] = "cannot_connect"

    return flow.async_show_form(
        step_id=STEP_RECONFIGURE,
        data_schema=_connection_schema(
            current, f"Sunpura S2400 {battery_num}", port_required=True
        ),
        errors=errors,
        description_placeholders={"battery_num": str(battery_num)},
    )


class _AeccSetup(DriverSetup):
    async def reprobe(self, hass: Any, battery_config: dict, host: str) -> bool:
        return await _probe(
            host,
            battery_config.get(CONF_PORT) or PORT_DEFAULT,
            modbus_telemetry_enabled=battery_config.get(
                CONF_AECC_MODBUS_TELEMETRY_ENABLED, True
            ),
        )

    def power_ceilings(self, battery_data: dict) -> tuple[int, int]:
        return MAX_POWER_W, MAX_POWER_W

    def limits_schema(self, battery_data: dict, base_fields: dict, ctx: SetupContext) -> dict:
        fields = dict(base_fields)
        saved = float(
            (ctx.battery or {}).get(CAPACITY_KEY)
            or battery_data.get(CAPACITY_KEY)
            or 0.0
        )
        capacity = (
            vol.Required(CAPACITY_KEY, default=saved)
            if ctx.kind is FlowKind.OPTIONS and saved > 0
            else vol.Required(CAPACITY_KEY)
        )
        fields[capacity] = NumberSelector(
            NumberSelectorConfig(
                min=0.01,
                max=100,
                step=0.01,
                unit_of_measurement="kWh",
                mode=NumberSelectorMode.BOX,
            )
        )
        return fields

    def finalize_limits(
        self, merged: dict, user_input: dict, battery_data: dict, ctx: SetupContext
    ) -> None:
        merged[CONF_DC_PV_CONNECTED] = False
        merged[CONF_FULL_CHARGE_VOLTAGE_TAPER_ENABLED] = False
        capacity = (
            user_input.get(CAPACITY_KEY)
            or merged.get(CAPACITY_KEY)
            or battery_data.get(CAPACITY_KEY)
            or (ctx.battery or {}).get(CAPACITY_KEY)
        )
        if capacity:
            merged[CAPACITY_KEY] = round(float(capacity), 2)


AECC_SETUP = _AeccSetup(
    steps={STEP_CONNECTION: _connection, STEP_RECONFIGURE: _reconfigure},
    entry_step=STEP_CONNECTION,
    reconfigure_entry_step=STEP_RECONFIGURE,
)
