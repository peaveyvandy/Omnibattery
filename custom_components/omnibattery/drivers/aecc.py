"""Local TCP driver for AECC-protocol batteries such as the Sunpura S2400.

The JSON command framing and register semantics follow the MIT-licensed
AECC Battery (Local TCP) integration:
https://github.com/StekkerDeal/aecc-battery-local
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import struct
import time
from typing import Any, Optional

from homeassistant.util import dt as dt_util

from ..const import CONF_AECC_MODBUS_TELEMETRY_ENABLED
from .base import (
    BATTERY_POWER_ESTIMATED_KEY,
    DELIVERED_AC_POWER_KEY,
    BatteryDriver,
    DriverCapabilities,
    DriverContext,
    DriverTraits,
    ReadGroup,
    SetpointResult,
    TelemetrySnapshot,
)
from .aecc_flow import AECC_SETUP

_LOGGER = logging.getLogger(__name__)
_DEFAULT_PORT = 8080
_DEFAULT_POWER_LIMIT_W = 800
_MAX_POWER_W = 2400
_ACTUATOR_LATENCY_S = 25.0
_READBACK_LATENCY_S = 45.0
_ENGAGE_GRACE_S = 45.0
_CONNECT_TIMEOUT_S = 5
_REQUEST_TIMEOUT_S = 10
_MAX_RESPONSE_BYTES = 1_048_576
_BATTERY_POWER_IDLE_THRESHOLD_W = 10.0
_POWER_DIAGNOSTIC_LOG_INTERVAL_S = 60.0
_POWER_DIAGNOSTIC_MAX_SAMPLES = 10
_POWER_DIAGNOSTIC_MAX_STORAGE_UNITS = 4
_POWER_DIAGNOSTIC_STORAGE_FIELDS = (
    "BatteryChargingPower",
    "BatteryDischargingPower",
    "AcChargingPower",
)
_POWER_DIAGNOSTIC_SUMMARY_FIELDS = (
    "TotalBatteryOutputPower",
    "TotalPVPower",
    "TotalGridOutputPower",
    "TotalBackUpPower",
    "TotalACChargePower",
)
_POWER_DIAGNOSTIC_LOGGER = logging.getLogger(f"{__name__}.power_diagnostics")
_SCHEMA_DIAGNOSTIC_LOG_INTERVAL_S = 60.0
_SCHEMA_DIAGNOSTIC_MAX_SAMPLES = 10
_SCHEMA_DIAGNOSTIC_MAX_STORAGE_UNITS = 4
_SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_DEPTH = 3
_SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_ITEMS = 128
_SCHEMA_DIAGNOSTIC_MAX_CANDIDATES = 16
_SCHEMA_DIAGNOSTIC_LOGGER = logging.getLogger(f"{__name__}.schema_diagnostics")
_SCHEMA_DIAGNOSTIC_CANDIDATE_NAME = re.compile(
    r"^(?:(?:battery|pack|cell|pv|solar|grid|ac|dc|inverter|"
    r"phase[123]|line[123]|l[123]|charge|discharge|input|output))*"
    r"(?:voltage|current)(?:[123])?$"
)
_MODBUS_BLOCK_START = 65030
_MODBUS_BLOCK_COUNT = 23
_MODBUS_EXTRA_BLOCKS = {
    "temperatures": (30073, 3),
    "lifetime_energy": (52050, 4),
    "lifetime_grid_energy": (52080, 2),
}
_MODBUS_TIMEOUT_S = 3.0

_REG_EMS_ENABLE = "3000"
_REG_SCHEDULE_MODE = "3020"
_REG_AI_SMART_CHARGE = "3021"
_REG_AI_SMART_DISCHARGE = "3022"
_REG_CONTROL_TIME1 = "3003"
_REG_CUSTOM_MODE = "3030"
_REG_MAX_FEED_POWER = "3039"
_CONTROL_READ_REGISTERS = [int(_REG_CONTROL_TIME1)]
_CONTROL_KEYS = frozenset({"power_setpoint"})
_POWER_KEYS = frozenset({
    "battery_soc",
    "battery_power",
    "solar_power",
    DELIVERED_AC_POWER_KEY,
})
_MODBUS_CORE_KEYS = frozenset({
    "modbus_device_status",
    "modbus_alarm_flags",
    "modbus_nominal_power",
    "modbus_available_charge_power",
    "modbus_nominal_battery_power",
})
_MODBUS_EXTRA_KEYS = {
    "temperatures": frozenset({
        "modbus_pv_radiator_temperature",
        "modbus_inverter_temperature",
        "modbus_transformer_temperature",
    }),
    "lifetime_energy": frozenset({
        "modbus_lifetime_charged_energy",
        "modbus_lifetime_discharged_energy",
    }),
    "lifetime_grid_energy": frozenset({"modbus_lifetime_grid_energy"}),
}
_MODBUS_KEYS = _MODBUS_CORE_KEYS.union(*_MODBUS_EXTRA_KEYS.values())

SENSOR_DEFINITIONS = [
    {"key": "battery_soc", "name": "Battery SOC", "unit": "%", "device_class": "battery", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "high", "enabled_by_default": True},
    {"key": "battery_power", "name": "Battery Power", "unit": "W", "device_class": "power", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "high", "enabled_by_default": True},
    {"key": "solar_power", "name": "Solar Power", "unit": "W", "device_class": "power", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "high", "enabled_by_default": True},
    {"key": "power_setpoint", "name": "Power Setpoint", "unit": "W", "device_class": "power", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "medium", "enabled_by_default": False},
    {"key": "modbus_device_status", "name": "Modbus Device Status", "category": "diagnostic", "icon": "mdi:information-outline", "scale": 1, "precision": 0, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_alarm_flags", "name": "Modbus Alarm Flags", "category": "diagnostic", "icon": "mdi:flag-outline", "scale": 1, "precision": 0, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_nominal_power", "name": "Modbus Nominal Power", "unit": "W", "category": "diagnostic", "icon": "mdi:flash-outline", "scale": 1, "precision": 0, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_available_charge_power", "name": "Modbus Available Charge Power", "unit": "W", "device_class": "power", "category": "diagnostic", "icon": "mdi:battery-arrow-up-outline", "scale": 1, "precision": 0, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_nominal_battery_power", "name": "Modbus Nominal Battery Power", "unit": "W", "device_class": "power", "category": "diagnostic", "icon": "mdi:flash-outline", "scale": 1, "precision": 0, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_pv_radiator_temperature", "name": "Modbus PV Radiator Temperature", "unit": "°C", "device_class": "temperature", "state_class": "measurement", "category": "diagnostic", "icon": "mdi:thermometer", "scale": 1, "precision": 1, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_inverter_temperature", "name": "Modbus Inverter Temperature", "unit": "°C", "device_class": "temperature", "state_class": "measurement", "category": "diagnostic", "icon": "mdi:thermometer", "scale": 1, "precision": 1, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_transformer_temperature", "name": "Modbus Transformer Temperature", "unit": "°C", "device_class": "temperature", "state_class": "measurement", "category": "diagnostic", "icon": "mdi:thermometer", "scale": 1, "precision": 1, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_lifetime_charged_energy", "name": "Modbus Lifetime Charged Energy", "unit": "kWh", "device_class": "energy", "state_class": "total_increasing", "category": "diagnostic", "icon": "mdi:battery-arrow-up-outline", "scale": 1, "precision": 1, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_lifetime_discharged_energy", "name": "Modbus Lifetime Discharged Energy", "unit": "kWh", "device_class": "energy", "state_class": "total_increasing", "category": "diagnostic", "icon": "mdi:battery-arrow-down-outline", "scale": 1, "precision": 1, "scan_interval": "low", "enabled_by_default": False},
    {"key": "modbus_lifetime_grid_energy", "name": "Modbus Lifetime Grid Energy", "unit": "kWh", "device_class": "energy", "state_class": "total_increasing", "category": "diagnostic", "icon": "mdi:transmission-tower-export", "scale": 1, "precision": 1, "scan_interval": "low", "enabled_by_default": False},
]


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _schema_field_names(value: dict) -> list[str]:
    """Return field names without exposing serial or device identifiers."""
    fields = []
    for field in value:
        if not isinstance(field, str):
            continue
        normalized = "".join(char for char in field.casefold() if char.isalnum())
        if (
            "serial" in normalized
            or any(
                identifier in normalized
                for identifier in (
                    "identifier",
                    "unitid",
                    "batteryid",
                    "storageid",
                    "deviceid",
                    "devid",
                    "storagesn",
                    "devicesn",
                    "devsn",
                    "devicemac",
                    "devaddr",
                    "deviceaddr",
                    "devaddress",
                    "deviceaddress",
                    "macaddress",
                    "macaddr",
                    "uuid",
                    "imei",
                )
            )
            or normalized in {"id", "mac", "sn"}
        ):
            continue
        fields.append(field)
    return sorted(fields)


def _voltage_current_candidate_name(field: Any) -> str | None:
    if not isinstance(field, str):
        return None
    normalized = "".join(char for char in field.casefold() if char.isalnum())
    if _SCHEMA_DIAGNOSTIC_CANDIDATE_NAME.fullmatch(normalized) is None:
        return None
    return normalized


def _voltage_current_candidates(response: dict[str, Any]) -> list[tuple[str, float]]:
    """Extract only bounded, finite voltage/current values from energy sections."""
    candidates: list[tuple[str, float]] = []
    items_seen = 0

    def visit(value: Any, depth: int) -> None:
        nonlocal items_seen
        if (
            depth > _SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_DEPTH
            or items_seen >= _SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_ITEMS
            or len(candidates) >= _SCHEMA_DIAGNOSTIC_MAX_CANDIDATES
        ):
            return

        if isinstance(value, dict):
            for field, child in value.items():
                if (
                    items_seen >= _SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_ITEMS
                    or len(candidates) >= _SCHEMA_DIAGNOSTIC_MAX_CANDIDATES
                ):
                    break
                items_seen += 1
                candidate_name = _voltage_current_candidate_name(field)
                if candidate_name is not None:
                    number = _number(child)
                    if number is not None:
                        candidates.append((candidate_name, number))
                if isinstance(child, (dict, list)):
                    visit(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                if (
                    items_seen >= _SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_ITEMS
                    or len(candidates) >= _SCHEMA_DIAGNOSTIC_MAX_CANDIDATES
                ):
                    break
                items_seen += 1
                if isinstance(child, (dict, list)):
                    visit(child, depth + 1)

    storage = response.get("Storage_list")
    if isinstance(storage, list):
        visit(storage[:_SCHEMA_DIAGNOSTIC_MAX_STORAGE_UNITS], 0)
    summary = response.get("SSumInfoList")
    if isinstance(summary, dict):
        visit(summary, 0)
    return candidates


def _register_value(parameters: dict, address: str) -> Any:
    return parameters.get(address, parameters.get(int(address)))


def _signed_register(word: int) -> int:
    return word - 0x10000 if word >= 0x8000 else word


def _decode_modbus_telemetry(words: list[int]) -> dict[str, int]:
    if len(words) != _MODBUS_BLOCK_COUNT:
        raise ValueError("AECC Modbus response had an unexpected register count")

    return {
        "modbus_device_status": words[65039 - _MODBUS_BLOCK_START],
        "modbus_alarm_flags": (
            words[65051 - _MODBUS_BLOCK_START]
            | words[65052 - _MODBUS_BLOCK_START] << 16
        ),
        "modbus_nominal_power": _signed_register(words[65035 - _MODBUS_BLOCK_START]),
        "modbus_available_charge_power": _signed_register(
            words[65033 - _MODBUS_BLOCK_START]
        ),
        "modbus_nominal_battery_power": _signed_register(
            words[65037 - _MODBUS_BLOCK_START]
        ),
    }


def _decode_modbus_temperatures(words: list[int]) -> dict[str, float]:
    if len(words) != 3:
        raise ValueError("AECC Modbus temperature block had an unexpected register count")
    keys = (
        "modbus_pv_radiator_temperature",
        "modbus_inverter_temperature",
        "modbus_transformer_temperature",
    )
    return {
        key: _signed_register(value) * 0.1
        for key, value in zip(keys, words, strict=True)
    }


def _decode_modbus_lifetime_energy(words: list[int]) -> dict[str, float]:
    if len(words) != 4:
        raise ValueError("AECC Modbus lifetime energy block had an unexpected register count")
    charged = words[0] | words[1] << 16
    discharged = words[2] | words[3] << 16
    return {
        "modbus_lifetime_charged_energy": round(charged * 0.1, 1),
        "modbus_lifetime_discharged_energy": round(discharged * 0.1, 1),
    }


def _decode_modbus_lifetime_grid_energy(words: list[int]) -> dict[str, float]:
    if len(words) != 2:
        raise ValueError("AECC Modbus lifetime grid energy block had an unexpected register count")
    return {
        "modbus_lifetime_grid_energy": round(
            (words[0] | words[1] << 16) * 0.1, 1
        )
    }


class AeccTcpDriver(BatteryDriver):
    """Own one persistent, serialized TCP connection to an AECC device."""

    BRAND = "aecc"
    SETUP = AECC_SETUP
    TRAITS = DriverTraits(
        supports_voltage_taper=False,
        fixed_power_envelope=True,
        ip_addressed=True,
        capacity_field="required",
        min_soc_range=(0, 30, 10),
    )
    LABEL = "AECC local TCP (Sunpura S2400)"
    MANUFACTURER = "Sunpura"
    DEFAULT_MODEL = "S2400"

    @classmethod
    def from_config(
        cls, battery_config: dict, context: DriverContext
    ) -> "AeccTcpDriver":
        return cls(
            battery_config["host"],
            port=battery_config.get("port", _DEFAULT_PORT),
            manufacturer=battery_config.get("manufacturer", cls.MANUFACTURER),
            model=battery_config.get("model", cls.DEFAULT_MODEL),
            max_charge_power_w=context.max_charge_power_w,
            max_discharge_power_w=context.max_discharge_power_w,
            modbus_telemetry_enabled=battery_config.get(
                CONF_AECC_MODBUS_TELEMETRY_ENABLED, True
            ),
        )

    def __init__(
        self,
        host: str,
        *,
        port: int = _DEFAULT_PORT,
        manufacturer: str = "Sunpura",
        model: str = "S2400",
        max_charge_power_w: int = _DEFAULT_POWER_LIMIT_W,
        max_discharge_power_w: int = _DEFAULT_POWER_LIMIT_W,
        modbus_telemetry_enabled: bool = True,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.manufacturer = manufacturer.strip() or "AECC"
        self._model = model.strip() or "S2400"
        self._max_charge_power_w = max(0, min(int(max_charge_power_w), _MAX_POWER_W))
        self._max_discharge_power_w = max(0, min(int(max_discharge_power_w), _MAX_POWER_W))
        self._modbus_telemetry_enabled = bool(modbus_telemetry_enabled)
        self._capabilities = DriverCapabilities(
            hardware_soc_cutoff=False,
            has_force_mode=False,
            push_telemetry=False,
            max_charge_power_w=_MAX_POWER_W,
            max_discharge_power_w=_MAX_POWER_W,
            has_mppt_pv=False,
            has_alarm_registers=False,
            has_rs485_control=False,
            has_energy_counters=False,
            has_nominal_capacity=False,
            has_daily_energy_counters=False,
            has_solar_telemetry=True,
            # AECC's aggregate AC estimate and fallback battery power are not
            # independent measurements; its synthetic energy totals are not
            # lifetime AC counters either.
            independent_power_planes=False,
            lifetime_counters_ac=False,
            setpoint_confirm_reliable=False,
            actuator_latency_s=_ACTUATOR_LATENCY_S,
            predictive_slot_energy_pacing=True,
            readback_latency_s=_READBACK_LATENCY_S,
            engage_grace_s=_ENGAGE_GRACE_S,
        )
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._rx_reader: asyncio.StreamReader | None = None
        self._rx_buffer = b""
        self._serial = 0
        self._io_lock = asyncio.Lock()
        self._connected = False
        self._shutting_down = False
        self._has_storage = False
        self._max_soc_pct = 100
        self._min_soc_pct = 10
        self._modbus_probe_done = False
        self._modbus_supported: bool | None = None
        self._modbus_cache: dict[str, int] | None = None
        self._modbus_extra_supported: dict[str, bool] = {}
        self._last_power_diagnostic_sample_mono: float | None = None
        self._power_diagnostic_sample_count = 0
        self._last_schema_diagnostic_sample_mono: float | None = None
        self._schema_diagnostic_sample_count = 0
        self._read_groups = [
            ReadGroup("high", tuple(_POWER_KEYS)),
            ReadGroup("medium", tuple(_CONTROL_KEYS)),
        ]

    @property
    def capabilities(self) -> DriverCapabilities:
        return self._capabilities

    @property
    def model_label(self) -> Optional[str]:
        return self._model

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def read_groups(self) -> list[ReadGroup]:
        if self._modbus_telemetry_enabled and self._modbus_supported:
            return self._read_groups + [ReadGroup("low", tuple(_MODBUS_KEYS))]
        return self._read_groups

    @property
    def sensor_definitions(self) -> list[dict]:
        return SENSOR_DEFINITIONS

    @property
    def number_definitions(self) -> list[dict]:
        return []

    @property
    def select_definitions(self) -> list[dict]:
        return []

    @property
    def switch_definitions(self) -> list[dict]:
        return []

    @property
    def binary_sensor_definitions(self) -> list[dict]:
        return []

    @property
    def button_definitions(self) -> list[dict]:
        return []

    @property
    def all_definitions(self) -> list[dict]:
        return SENSOR_DEFINITIONS

    @property
    def control_dependency_keys(self) -> frozenset:
        return frozenset({"battery_soc", "battery_power", "power_setpoint", DELIVERED_AC_POWER_KEY})

    async def connect(self) -> bool:
        result = await self._request("EnergyParameter")
        json_connected = bool(
            result
            and (result.get("Storage_list") or result.get("SSumInfoList"))
        )
        self._connected = json_connected
        if (
            json_connected
            and self._modbus_telemetry_enabled
            and not self._modbus_probe_done
        ):
            self._modbus_probe_done = True
            telemetry = await self._read_modbus_telemetry()
            self._modbus_supported = telemetry is not None
            self._modbus_cache = telemetry
            try:
                async with self._io_lock:
                    await self._get_reader_writer_unlocked()
            except (OSError, TimeoutError) as exc:
                _LOGGER.debug(
                    "AECC JSON connection could not be restored after Modbus probe: %s",
                    exc,
                )
        return json_connected

    async def close(self) -> None:
        async with self._io_lock:
            await self._close_unlocked()

    def set_shutting_down(self, value: bool) -> None:
        self._shutting_down = value

    def _log_power_diagnostic_sample(
        self,
        response: dict[str, Any],
        snapshot: dict[str, Any],
        battery_power_estimated: bool,
    ) -> None:
        """Log an opt-in, allowlisted sample at a low, bounded rate."""
        if (
            not _POWER_DIAGNOSTIC_LOGGER.isEnabledFor(logging.DEBUG)
            or self._power_diagnostic_sample_count >= _POWER_DIAGNOSTIC_MAX_SAMPLES
        ):
            return

        now = time.monotonic()
        last = self._last_power_diagnostic_sample_mono
        if last is not None and now - last < _POWER_DIAGNOSTIC_LOG_INTERVAL_S:
            return

        storage = response.get("Storage_list")
        raw_storage_power = []
        if isinstance(storage, list):
            for unit in storage[:_POWER_DIAGNOSTIC_MAX_STORAGE_UNITS]:
                if not isinstance(unit, dict):
                    continue
                fields = {}
                for field in _POWER_DIAGNOSTIC_STORAGE_FIELDS:
                    value = _number(unit.get(field))
                    if value is not None:
                        fields[field] = value
                if fields:
                    raw_storage_power.append(fields)

        summary = response.get("SSumInfoList")
        raw_summary_power = {}
        if isinstance(summary, dict):
            raw_summary_power = {
                field: value
                for field in _POWER_DIAGNOSTIC_SUMMARY_FIELDS
                if (value := _number(summary.get(field))) is not None
            }

        mapped = {
            key: snapshot[key]
            for key in ("battery_power", "solar_power", DELIVERED_AC_POWER_KEY)
            if key in snapshot
        }
        if "battery_power" in snapshot:
            mapped[BATTERY_POWER_ESTIMATED_KEY] = battery_power_estimated
        if not raw_storage_power and not raw_summary_power:
            return

        self._power_diagnostic_sample_count += 1
        self._last_power_diagnostic_sample_mono = now
        _POWER_DIAGNOSTIC_LOGGER.debug(
            "AECC bounded EnergyParameter power sample %d/%d: raw=%s mapped=%s",
            self._power_diagnostic_sample_count,
            _POWER_DIAGNOSTIC_MAX_SAMPLES,
            {
                "Storage_list": raw_storage_power,
                "SSumInfoList": raw_summary_power,
            },
            mapped,
        )

    def _log_schema_diagnostic_sample(self, response: dict[str, Any]) -> None:
        """Log only field names from a bounded sample of normal energy reports."""
        if (
            not _SCHEMA_DIAGNOSTIC_LOGGER.isEnabledFor(logging.DEBUG)
            or self._schema_diagnostic_sample_count >= _SCHEMA_DIAGNOSTIC_MAX_SAMPLES
        ):
            return

        now = time.monotonic()
        last = self._last_schema_diagnostic_sample_mono
        if last is not None and now - last < _SCHEMA_DIAGNOSTIC_LOG_INTERVAL_S:
            return

        storage = response.get("Storage_list")
        summary = response.get("SSumInfoList")
        if not isinstance(storage, list) and not isinstance(summary, dict):
            return

        storage_schema = (
            [
                _schema_field_names(unit)
                for unit in storage[:_SCHEMA_DIAGNOSTIC_MAX_STORAGE_UNITS]
                if isinstance(unit, dict)
            ]
            if isinstance(storage, list)
            else []
        )
        summary_schema = (
            _schema_field_names(summary) if isinstance(summary, dict) else []
        )
        candidates = _voltage_current_candidates(response)

        self._schema_diagnostic_sample_count += 1
        self._last_schema_diagnostic_sample_mono = now
        _SCHEMA_DIAGNOSTIC_LOGGER.debug(
            "AECC bounded EnergyParameter schema sample %d/%d: "
            "Storage_list=%s SSumInfoList=%s voltage_current=%s",
            self._schema_diagnostic_sample_count,
            _SCHEMA_DIAGNOSTIC_MAX_SAMPLES,
            storage_schema,
            summary_schema,
            candidates,
        )

    async def read_telemetry(self, keys: Optional[list[str]] = None) -> TelemetrySnapshot:
        requested = (
            set(keys)
            if keys is not None
            else set(_POWER_KEYS | _CONTROL_KEYS | _MODBUS_KEYS)
        )
        snapshot: dict[str, Any] = {}
        sample_times = {}
        battery_power_estimated = False

        if requested & _POWER_KEYS:
            response = await self._request("EnergyParameter")
            if response is not None:
                # EnergyParameter has no device-side timestamp. Record when this
                # response was actually received rather than using the poll-cycle
                # timestamp maintained by the coordinator.
                response_received_at = dt_util.utcnow()
                storage = response.get("Storage_list")
                if isinstance(storage, list):
                    self._has_storage = bool(storage)
                self._log_schema_diagnostic_sample(response)
                summary = response.get("SSumInfoList")
                summary = summary if isinstance(summary, dict) else {}
                storage = storage if isinstance(storage, list) else []

                soc = _number(summary.get("AverageBatteryAverageSOC"))
                if soc is None:
                    values = [
                        n for unit in storage
                        if isinstance(unit, dict)
                        if (n := _number(unit.get("BatterySoc"))) is not None
                    ]
                    if values:
                        soc = sum(values) / len(values)
                if soc is not None and "battery_soc" in requested:
                    snapshot["battery_soc"] = soc

                charge_values = [
                    n * 0.1 for unit in storage
                    if isinstance(unit, dict)
                    if (n := _number(unit.get("BatteryChargingPower"))) is not None
                ]
                discharge = _number(summary.get("TotalBatteryOutputPower"))
                if discharge is None:
                    discharge_values = [
                        n * 0.1 for unit in storage
                        if isinstance(unit, dict)
                        if (n := _number(unit.get("BatteryDischargingPower"))) is not None
                    ]
                    if discharge_values:
                        discharge = sum(discharge_values)
                if "battery_power" in requested and (charge_values or discharge is not None):
                    snapshot["battery_power"] = sum(charge_values) - (discharge or 0.0)
                    sample_times["battery_power"] = response_received_at

                pv = _number(summary.get("TotalPVPower"))
                if pv is not None and "solar_power" in requested:
                    snapshot["solar_power"] = pv

                grid_output = _number(summary.get("TotalGridOutputPower"))
                backup = _number(summary.get("TotalBackUpPower"))
                ac_delivered = None
                if (
                    pv is not None
                    and grid_output is not None
                    and backup is not None
                    and (
                        DELIVERED_AC_POWER_KEY in requested
                        or "battery_power" in requested
                    )
                ):
                    ac_delivered = pv - grid_output - (backup * 10)
                    if DELIVERED_AC_POWER_KEY in requested:
                        snapshot[DELIVERED_AC_POWER_KEY] = ac_delivered
                        sample_times[DELIVERED_AC_POWER_KEY] = response_received_at

                if (
                    "battery_power" in requested
                    and abs(snapshot.get("battery_power", 0.0))
                    <= _BATTERY_POWER_IDLE_THRESHOLD_W
                ):
                    reported_battery_power = snapshot.get("battery_power", 0.0)
                    fallback_applied = (
                        ac_delivered is not None
                        and abs(ac_delivered) > _BATTERY_POWER_IDLE_THRESHOLD_W
                    )
                    _LOGGER.debug(
                        "AECC near-zero power telemetry: battery_power=%s, "
                        "charge_values=%s, discharge=%s, pv=%s, grid_output=%s, "
                        "backup=%s, ac_delivered=%s, fallback_applied=%s",
                        reported_battery_power,
                        charge_values,
                        discharge,
                        pv,
                        grid_output,
                        backup,
                        ac_delivered,
                        fallback_applied,
                    )
                    if fallback_applied:
                        # AC-side power is an estimate; conversion losses mean
                        # it can differ from power reaching the cells.
                        snapshot["battery_power"] = ac_delivered
                        battery_power_estimated = True

                if requested & {
                    "battery_power",
                    "solar_power",
                    DELIVERED_AC_POWER_KEY,
                }:
                    self._log_power_diagnostic_sample(
                        response, snapshot, battery_power_estimated
                    )

        if requested & _CONTROL_KEYS:
            response = await self._request(
                "Energycontrolparameters",
                {"RegControlAddr": _CONTROL_READ_REGISTERS},
            )
            params = (
                response.get("ControlInfo") or response.get("GetParameters") or {}
                if response
                else {}
            )
            if isinstance(params, dict):
                net_power = self._decode_slot(_register_value(params, _REG_CONTROL_TIME1))
                if net_power is not None:
                    snapshot["power_setpoint"] = net_power

        if (
            self._modbus_telemetry_enabled
            and requested & _MODBUS_KEYS
            and self._modbus_supported
        ):
            if requested & _MODBUS_CORE_KEYS:
                telemetry = self._modbus_cache
                self._modbus_cache = None
                if telemetry is None:
                    telemetry = await self._read_modbus_telemetry()
                if telemetry is None:
                    self._modbus_supported = False
                else:
                    snapshot.update(
                        (key, value)
                        for key, value in telemetry.items()
                        if key in requested
                    )

            if self._modbus_supported:
                decoders = {
                    "temperatures": _decode_modbus_temperatures,
                    "lifetime_energy": _decode_modbus_lifetime_energy,
                    "lifetime_grid_energy": _decode_modbus_lifetime_grid_energy,
                }
                for block, keys in _MODBUS_EXTRA_KEYS.items():
                    if not requested.intersection(keys):
                        continue
                    if self._modbus_extra_supported.get(block) is False:
                        continue
                    start, count = _MODBUS_EXTRA_BLOCKS[block]
                    words = await self._read_modbus_registers(start, count)
                    if words is None:
                        self._modbus_extra_supported[block] = False
                        continue
                    self._modbus_extra_supported[block] = True
                    snapshot.update(
                        (key, value)
                        for key, value in decoders[block](words).items()
                        if key in requested
                    )

        if "battery_power" in snapshot:
            snapshot[BATTERY_POWER_ESTIMATED_KEY] = battery_power_estimated
        return TelemetrySnapshot(snapshot, sample_times=sample_times)

    async def apply_setpoint(
        self,
        net_power_w: int,
        *,
        mode_hint: Optional[str] = None,
        read_back: bool = True,
    ) -> SetpointResult:
        applied = max(
            -self._max_discharge_power_w,
            min(self._max_charge_power_w, int(net_power_w)),
        )
        slot = self._slot_for(applied)
        payload = {
            _REG_EMS_ENABLE: "1",
            _REG_SCHEDULE_MODE: "6",
            _REG_AI_SMART_CHARGE: "0",
            _REG_AI_SMART_DISCHARGE: "0",
            _REG_CUSTOM_MODE: "1",
            _REG_CONTROL_TIME1: slot,
        }
        response = await self._request(
            "Energycontrolparameters",
            {"SetControlInfo": payload},
            set_command=True,
        )
        if response is None:
            return SetpointResult(
                False, applied, False, failure_reason="setpoint_write_failed"
            )
        if not read_back:
            return SetpointResult(
                True,
                applied,
                False,
                applied={"power_setpoint": applied},
            )

        readback = await self._request(
            "Energycontrolparameters",
            {"RegControlAddr": _CONTROL_READ_REGISTERS},
        )
        params = (
            readback.get("ControlInfo") or readback.get("GetParameters") or {}
            if readback
            else {}
        )
        actual = (
            self._decode_slot(_register_value(params, _REG_CONTROL_TIME1))
            if isinstance(params, dict)
            else None
        )
        return SetpointResult(
            True,
            applied,
            actual == applied,
            applied={"power_setpoint": applied},
        )

    async def write_control(self, key: str, value: int) -> bool:
        return False

    def net_power_from_data(self, data: dict) -> Optional[int]:
        value = data.get("power_setpoint")
        return int(value) if value is not None else None

    async def apply_config(
        self,
        *,
        max_soc_pct: float,
        min_soc_pct: float,
        max_charge_power_w: int,
        max_discharge_power_w: int,
    ) -> bool:
        self._max_soc_pct = max(0, min(100, round(float(max_soc_pct))))
        self._min_soc_pct = max(0, min(100, round(float(min_soc_pct))))
        self._max_charge_power_w = max(0, min(int(max_charge_power_w), _MAX_POWER_W))
        self._max_discharge_power_w = max(0, min(int(max_discharge_power_w), _MAX_POWER_W))
        extended_limit = max(self._max_charge_power_w, self._max_discharge_power_w)
        if extended_limit <= _DEFAULT_POWER_LIMIT_W:
            return True
        response = await self._request(
            "Energycontrolparameters",
            {"SetControlInfo": {_REG_MAX_FEED_POWER: str(extended_limit)}},
            set_command=True,
        )
        return response is not None

    async def set_charge_cutoff(self, soc_pct: float) -> bool:
        return False

    async def standby(self) -> bool:
        return (await self.apply_setpoint(0, read_back=False)).ok

    def _slot_for(self, net_power_w: int) -> str:
        if net_power_w == 0:
            return (
                f"0,00:00,00:00,0,0,0,0,0,0,"
                f"{self._max_soc_pct},{self._min_soc_pct}"
            )
        # AECC's register uses negative values for charging and positive for
        # discharging, opposite to Omnibattery's signed net-power convention.
        register_power = -net_power_w
        field7 = 5 if self._has_storage else 4
        return (
            f"1,00:00,23:59,{register_power},0,6,{field7},0,0,"
            f"{self._max_soc_pct},{self._min_soc_pct}"
        )

    @staticmethod
    def _decode_slot(value: Any) -> Optional[int]:
        if not isinstance(value, str):
            return None
        fields = value.split(",")
        if len(fields) < 4:
            return None
        try:
            return -int(float(fields[3]))
        except (TypeError, ValueError):
            return None

    async def _request(
        self,
        command: str,
        extra: dict | None = None,
        *,
        set_command: bool = False,
    ) -> Optional[dict]:
        async with self._io_lock:
            self._serial += 1
            serial = self._serial
            payload = {
                "Set" if set_command else "Get": command,
                "SerialNumber": serial,
                "CommandSource": "HA",
                **(extra or {}),
            }
            try:
                reader, writer = await self._get_reader_writer_unlocked()
                writer.write((json.dumps(payload) + "\n").encode("utf-8"))
                await writer.drain()
                response = await self._read_json(reader, serial)
                self._connected = True
                return response
            except (
                OSError,
                TimeoutError,
                asyncio.IncompleteReadError,
                UnicodeDecodeError,
                ValueError,
            ) as exc:
                self._connected = False
                if not self._shutting_down:
                    _LOGGER.warning(
                        "AECC TCP %s %s failed at %s:%s: %s",
                        "SET" if set_command else "GET",
                        command,
                        self.host,
                        self.port,
                        exc,
                    )
                await self._close_unlocked()
                return None

    async def _get_reader_writer_unlocked(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if (
            self._reader is not None
            and self._writer is not None
            and not self._writer.is_closing()
        ):
            return self._reader, self._writer
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=_CONNECT_TIMEOUT_S,
        )
        self._connected = True
        return self._reader, self._writer

    async def _read_json(
        self, reader: asyncio.StreamReader, expected_serial: int
    ) -> dict:
        if reader is not self._rx_reader:
            self._rx_reader = reader
            self._rx_buffer = b""
        decoder = json.JSONDecoder()
        async with asyncio.timeout(_REQUEST_TIMEOUT_S):
            while True:
                while self._rx_buffer:
                    text = self._rx_buffer.decode("utf-8").lstrip()
                    try:
                        response, end = decoder.raw_decode(text)
                    except json.JSONDecodeError:
                        break
                    self._rx_buffer = text[end:].encode("utf-8")
                    if not isinstance(response, dict):
                        continue
                    serial = response.get("SerialNumber")
                    if serial is not None and serial != expected_serial:
                        continue
                    return response
                if len(self._rx_buffer) > _MAX_RESPONSE_BYTES:
                    raise ValueError("AECC TCP response exceeded the size limit")
                chunk = await reader.read(4096)
                if not chunk:
                    raise ConnectionResetError("AECC battery closed the TCP connection")
                self._rx_buffer += chunk

    async def _read_modbus_telemetry(self) -> dict[str, int] | None:
        words = await self._read_modbus_registers(
            _MODBUS_BLOCK_START, _MODBUS_BLOCK_COUNT
        )
        if words is None:
            return None
        return _decode_modbus_telemetry(words)

    async def _read_modbus_registers(
        self, start: int, count: int
    ) -> list[int] | None:
        async with self._io_lock:
            # The battery accepts only one client. Close the JSON stream before
            # opening the short-lived Modbus stream, then leave JSON reconnects
            # to the next normal request.
            await self._close_unlocked()
            writer: asyncio.StreamWriter | None = None
            try:
                async with asyncio.timeout(_MODBUS_TIMEOUT_S):
                    reader, writer = await asyncio.open_connection(self.host, self.port)
                    transaction_id = 1
                    writer.write(
                        struct.pack(
                            ">HHHBBHH",
                            transaction_id,
                            0,
                            6,
                            1,
                            3,
                            start,
                            count,
                        )
                    )
                    await writer.drain()
                    header = await reader.readexactly(6)
                    reply_id, protocol_id, length = struct.unpack(">HHH", header)
                    if (
                        reply_id != transaction_id
                        or protocol_id != 0
                        or length < 3
                        or length > 3 + 2 * count
                    ):
                        raise ValueError("Invalid AECC Modbus response header")
                    body = await reader.readexactly(length)
                    if body[0] != 1:
                        raise ValueError("Unexpected AECC Modbus unit id")
                    if body[1] == 0x83:
                        _LOGGER.debug(
                            "AECC Modbus telemetry block was refused (exception %s)",
                            body[2],
                        )
                        return None
                    if (
                        body[1] != 3
                        or body[2] != 2 * count
                        or length != 3 + 2 * count
                    ):
                        raise ValueError("Invalid AECC Modbus register response")
                    return list(
                        struct.unpack(
                            f">{count}H",
                            body[3 : 3 + 2 * count],
                        )
                    )
            except (
                OSError,
                TimeoutError,
                asyncio.IncompleteReadError,
                UnicodeDecodeError,
                ValueError,
                struct.error,
            ) as exc:
                _LOGGER.debug("AECC Modbus telemetry probe/read failed: %s", exc)
                return None
            finally:
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except OSError as exc:
                        if not self._shutting_down:
                            _LOGGER.debug(
                                "AECC Modbus TCP close at %s:%s failed: %s",
                                self.host,
                                self.port,
                                exc,
                            )

    async def _close_unlocked(self) -> None:
        writer = self._writer
        self._reader = None
        self._writer = None
        self._rx_reader = None
        self._rx_buffer = b""
        if writer is not None:
            if not writer.is_closing():
                writer.close()
            try:
                await writer.wait_closed()
            except OSError as exc:
                if not self._shutting_down:
                    _LOGGER.debug("AECC TCP close at %s:%s failed: %s", self.host, self.port, exc)
        self._connected = False

    @classmethod
    async def probe(
        cls,
        host: str,
        port: int = _DEFAULT_PORT,
        *,
        modbus_telemetry_enabled: bool = True,
    ) -> bool:
        driver = cls(
            host,
            port=port,
            modbus_telemetry_enabled=modbus_telemetry_enabled,
        )
        try:
            return await driver.connect()
        finally:
            await driver.close()
