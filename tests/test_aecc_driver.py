"""Tests for the AECC local TCP battery driver."""

import asyncio
import json
import logging
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.omnibattery.config_flow import MarstekVenusConfigFlow
from custom_components.omnibattery.drivers import aecc as aecc_module
from custom_components.omnibattery.drivers import aecc_flow as aecc_flow_module
from custom_components.omnibattery.drivers.aecc import (
    AeccTcpDriver,
    _decode_modbus_lifetime_energy,
    _decode_modbus_lifetime_grid_energy,
    _decode_modbus_temperatures,
    _decode_modbus_telemetry,
)
from custom_components.omnibattery.drivers.setup import FlowKind, SetupContext


class _FakeWriter:
    def __init__(self, reader, respond):
        self.reader = reader
        self.respond = respond
        self.closed = False

    def write(self, data):
        self.respond(json.loads(data), self.reader)

    async def drain(self):
        return None

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


def _feed_response(payload, reader, response):
    reader.feed_data(
        (json.dumps({"SerialNumber": payload["SerialNumber"], **response}) + "\n").encode()
    )


class _TrackingWriter:
    def __init__(self, reader, tracker, respond):
        self.reader = reader
        self.tracker = tracker
        self.respond = respond
        self.closed = False

    def write(self, data):
        self.respond(data, self.reader)

    async def drain(self):
        return None

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True

    async def wait_closed(self):
        if self.tracker["active"] > 0:
            self.tracker["active"] -= 1


def _install_aecc_tcp_server(monkeypatch, modbus_reply):
    tracker = {
        "active": 0,
        "max_active": 0,
        "json_commands": [],
        "modbus_requests": [],
    }

    def respond(data, reader):
        if data.startswith(b"{"):
            payload = json.loads(data)
            tracker["json_commands"].append(payload)
            command = payload.get("Get") or payload.get("Set")
            if command == "EnergyParameter":
                response = {
                    "Storage_list": [{"BatterySoc": 42}],
                    "SSumInfoList": {"AverageBatteryAverageSOC": 42},
                }
            else:
                response = {"Response": "OK"}
            _feed_response(payload, reader, response)
            return

        transaction_id, protocol_id, _length, unit_id, function, start, count = (
            struct.unpack(">HHHBBHH", data)
        )
        tracker["modbus_requests"].append(
            (protocol_id, unit_id, function, start, count)
        )
        reply = (
            modbus_reply.get(start, "valid")
            if isinstance(modbus_reply, dict)
            else modbus_reply
        )
        if reply == "timeout":
            return
        if reply == "exception":
            body = struct.pack(">BBB", unit_id, function | 0x80, 2)
        elif reply == "malformed":
            body = struct.pack(">BBBHH", unit_id, function, 2, 0, 1)
        else:
            words = [0] * count
            if start == 65030:
                words[3] = 0xFF06
                words[5] = 1200
                words[7] = 2400
                words[9] = 0
                words[21] = 2
                words[22] = 1
            elif start == 30073:
                words[:] = [250, 0xFF9C, 300]
            elif start == 52050:
                words[:] = [10, 2, 20, 1]
            elif start == 52080:
                words[:] = [30, 3]
            body = struct.pack(">BBB", unit_id, function, 2 * count)
            body += struct.pack(f">{count}H", *words)
        reader.feed_data(
            struct.pack(">HHH", transaction_id, 0, len(body)) + body
        )

    async def open_connection(_host, _port):
        reader = asyncio.StreamReader()
        tracker["active"] += 1
        tracker["max_active"] = max(tracker["max_active"], tracker["active"])
        return reader, _TrackingWriter(reader, tracker, respond)

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    return tracker


@pytest.mark.asyncio
async def test_connect_and_telemetry_decode_aecc_json(monkeypatch):
    sample = {
        "Storage_list": [
            {"BatterySoc": 42, "BatteryChargingPower": 1234, "BatteryDischargingPower": 0}
        ],
        "SSumInfoList": {
            "AverageBatteryAverageSOC": 42,
            "TotalBatteryOutputPower": 0,
            "TotalPVPower": 350,
            "TotalGridOutputPower": -250,
            "TotalBackUpPower": 0,
        },
    }

    def respond(payload, reader):
        if payload.get("Get") == "Energycontrolparameters":
            response = {
                "ControlInfo": {
                    "3003": "0,00:00,00:00,0,0,0,0,0,0,100,10"
                }
            }
        else:
            response = sample
        _feed_response(payload, reader, response)

    async def open_connection(host, port):
        reader = asyncio.StreamReader()
        return reader, _FakeWriter(reader, respond)

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    driver = AeccTcpDriver("battery.local")

    assert await driver.connect() is True
    snapshot = await driver.read_telemetry()
    assert snapshot == {
        "battery_soc": 42,
        "battery_power": pytest.approx(123.4),
        "solar_power": 350,
        "ac_delivered_power": 600,
        "power_setpoint": 0,
        "battery_power_estimated": False,
    }
    await driver.close()
    assert driver.connected is False


def test_modbus_fixture_decodes_only_mapped_diagnostic_values():
    words = [0] * 23
    words[5] = 1200
    words[3] = 0xFF06
    words[7] = 0xFC18
    words[9] = 1
    words[21] = 0x0002
    words[22] = 0x0001

    assert _decode_modbus_telemetry(words) == {
        "modbus_device_status": 1,
        "modbus_alarm_flags": 0x00010002,
        "modbus_nominal_power": 1200,
        "modbus_available_charge_power": -250,
        "modbus_nominal_battery_power": -1000,
    }


def test_modbus_fixture_decodes_signed_scaled_temperatures_and_lifetime_energy():
    assert _decode_modbus_temperatures([250, 0xFF9C, 300]) == {
        "modbus_pv_radiator_temperature": 25.0,
        "modbus_inverter_temperature": -10.0,
        "modbus_transformer_temperature": 30.0,
    }
    assert _decode_modbus_lifetime_energy([10, 2, 20, 1]) == {
        "modbus_lifetime_charged_energy": 13108.2,
        "modbus_lifetime_discharged_energy": 6555.6,
    }
    assert _decode_modbus_lifetime_grid_energy([30, 3]) == {
        "modbus_lifetime_grid_energy": 19663.8,
    }


@pytest.mark.asyncio
async def test_modbus_switch_closes_json_before_open_and_never_uses_write_function(
    monkeypatch,
):
    tracker = _install_aecc_tcp_server(monkeypatch, "valid")
    driver = AeccTcpDriver("battery.local")

    assert await driver.connect() is True
    assert driver._modbus_supported is True
    assert any(group.scan_interval == "low" for group in driver.read_groups)
    assert await driver.read_telemetry(["modbus_nominal_power"]) == {
        "modbus_nominal_power": 1200,
    }
    assert driver._writer is not None
    driver._writer.closed = True
    assert await driver.read_telemetry(["modbus_nominal_power"]) == {
        "modbus_nominal_power": 1200,
    }
    _, _, setpoint = await asyncio.gather(
        driver.read_telemetry(["modbus_nominal_power"]),
        driver.read_telemetry(["battery_soc"]),
        driver.apply_setpoint(500, read_back=False),
    )

    assert tracker["max_active"] == 1
    assert tracker["modbus_requests"]
    assert all(
        request == (0, 1, 3, 65030, 23)
        for request in tracker["modbus_requests"]
    )
    assert all(request[2] == 3 for request in tracker["modbus_requests"])
    assert setpoint.ok is True
    assert any(payload.get("Set") for payload in tracker["json_commands"])
    await driver.close()


@pytest.mark.asyncio
async def test_disabled_optional_modbus_keeps_json_telemetry_and_control(monkeypatch):
    tracker = _install_aecc_tcp_server(monkeypatch, "valid")
    driver = AeccTcpDriver("battery.local", modbus_telemetry_enabled=False)

    assert await driver.connect() is True
    assert driver._modbus_supported is None
    assert all(group.scan_interval != "low" for group in driver.read_groups)
    assert await driver.read_telemetry(["modbus_device_status"]) == {}
    assert await driver.read_telemetry(["battery_soc"]) == {"battery_soc": 42}
    result = await driver.apply_setpoint(500, read_back=False)

    assert result.ok is True
    assert tracker["modbus_requests"] == []
    assert [
        payload.get("Get") or payload.get("Set")
        for payload in tracker["json_commands"]
    ] == ["EnergyParameter", "EnergyParameter", "Energycontrolparameters"]
    assert any(
        payload.get("Set") == "Energycontrolparameters"
        for payload in tracker["json_commands"]
    )
    await driver.close()


async def test_unsupported_modbus_keeps_json_polling_and_control_working(monkeypatch):
    tracker = _install_aecc_tcp_server(monkeypatch, "exception")
    driver = AeccTcpDriver("battery.local")

    assert await driver.connect() is True
    assert driver._modbus_supported is False
    assert all(group.scan_interval != "low" for group in driver.read_groups)
    optional_definitions = {
        definition["key"]: definition for definition in driver.sensor_definitions
        if definition["key"].startswith("modbus_")
    }
    assert set(optional_definitions) == {
        "modbus_device_status",
        "modbus_alarm_flags",
        "modbus_nominal_power",
        "modbus_available_charge_power",
        "modbus_nominal_battery_power",
        "modbus_pv_radiator_temperature",
        "modbus_inverter_temperature",
        "modbus_transformer_temperature",
        "modbus_lifetime_charged_energy",
        "modbus_lifetime_discharged_energy",
        "modbus_lifetime_grid_energy",
    }
    assert all(
        definition["enabled_by_default"] is False
        for definition in optional_definitions.values()
    )
    assert await driver.read_telemetry(["battery_soc"]) == {"battery_soc": 42}
    assert await driver.read_telemetry(["modbus_device_status"]) == {}
    result = await driver.apply_setpoint(500, read_back=False)

    assert result.ok is True
    assert len(tracker["modbus_requests"]) == 1
    assert any(
        payload.get("Set") == "Energycontrolparameters"
        for payload in tracker["json_commands"]
    )
    assert tracker["max_active"] == 1
    await driver.close()


@pytest.mark.asyncio
async def test_probe_can_skip_optional_modbus(monkeypatch):
    tracker = _install_aecc_tcp_server(monkeypatch, "valid")

    assert await AeccTcpDriver.probe(
        "battery.local", modbus_telemetry_enabled=False
    )
    assert tracker["modbus_requests"] == []
    assert [
        payload.get("Get") or payload.get("Set")
        for payload in tracker["json_commands"]
    ] == ["EnergyParameter"]


@pytest.mark.asyncio
async def test_optional_modbus_blocks_use_exact_reads_and_keep_connection_exclusive(
    monkeypatch,
):
    tracker = _install_aecc_tcp_server(monkeypatch, "valid")
    driver = AeccTcpDriver("battery.local")

    assert await driver.connect() is True
    extra_keys = [
        "modbus_pv_radiator_temperature",
        "modbus_inverter_temperature",
        "modbus_transformer_temperature",
        "modbus_lifetime_charged_energy",
        "modbus_lifetime_discharged_energy",
        "modbus_lifetime_grid_energy",
    ]
    extras, soc, setpoint = await asyncio.gather(
        driver.read_telemetry(extra_keys),
        driver.read_telemetry(["battery_soc"]),
        driver.apply_setpoint(500, read_back=False),
    )

    assert extras == {
        "modbus_pv_radiator_temperature": 25.0,
        "modbus_inverter_temperature": -10.0,
        "modbus_transformer_temperature": 30.0,
        "modbus_lifetime_charged_energy": 13108.2,
        "modbus_lifetime_discharged_energy": 6555.6,
        "modbus_lifetime_grid_energy": 19663.8,
    }
    assert soc == {"battery_soc": 42}
    assert setpoint.ok is True
    assert await driver.read_telemetry(["modbus_inverter_temperature"]) == {
        "modbus_inverter_temperature": -10.0,
    }
    assert tracker["max_active"] == 1
    assert {(request[3], request[4]) for request in tracker["modbus_requests"]} == {
        (65030, 23),
        (30073, 3),
        (52050, 4),
        (52080, 2),
    }
    assert all(request[2] == 3 for request in tracker["modbus_requests"])
    await driver.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("modbus_reply", ["exception", "malformed", "timeout"])
async def test_optional_modbus_failure_preserves_json_telemetry_and_control(
    monkeypatch, modbus_reply
):
    tracker = _install_aecc_tcp_server(
        monkeypatch, {30073: modbus_reply}
    )
    if modbus_reply == "timeout":
        monkeypatch.setattr(
            "custom_components.omnibattery.drivers.aecc._MODBUS_TIMEOUT_S", 0.01
        )
    driver = AeccTcpDriver("battery.local")

    assert await driver.connect() is True
    assert driver._modbus_supported is True
    assert await driver.read_telemetry(["modbus_inverter_temperature"]) == {}
    assert driver._modbus_supported is True
    assert driver._modbus_extra_supported["temperatures"] is False
    assert await driver.read_telemetry(["battery_soc"]) == {"battery_soc": 42}
    result = await driver.apply_setpoint(500, read_back=False)

    assert result.ok is True
    assert [request[3] for request in tracker["modbus_requests"]].count(30073) == 1
    assert tracker["max_active"] == 1
    await driver.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("modbus_reply", ["malformed", "timeout"])
async def test_failed_modbus_probe_cleans_transport_and_does_not_retry(
    monkeypatch, modbus_reply
):
    tracker = _install_aecc_tcp_server(monkeypatch, modbus_reply)
    monkeypatch.setattr(
        "custom_components.omnibattery.drivers.aecc._MODBUS_TIMEOUT_S", 0.01
    )
    driver = AeccTcpDriver("battery.local")

    assert await driver.connect() is True
    assert driver._modbus_supported is False
    assert driver._reader is not None
    assert driver._writer is not None
    assert driver._rx_buffer == b""
    assert driver.connected is True
    assert await driver.read_telemetry(["battery_soc"]) == {"battery_soc": 42}
    assert len(tracker["modbus_requests"]) == 1
    assert tracker["max_active"] == 1
    await driver.close()


@pytest.mark.asyncio
async def test_read_telemetry_honors_requested_keys(monkeypatch):
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "SSumInfoList": {"AverageBatteryAverageSOC": 52},
    })

    assert await driver.read_telemetry(["battery_soc"]) == {"battery_soc": 52}
    driver._request.assert_awaited_once_with("EnergyParameter")


@pytest.mark.asyncio
async def test_ac_delivery_is_omitted_when_source_power_fields_are_missing():
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "SSumInfoList": {"TotalGridOutputPower": -250},
    })

    assert await driver.read_telemetry(["ac_delivered_power"]) == {}


@pytest.mark.asyncio
async def test_ac_delivery_fills_missing_battery_charge_power():
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "Storage_list": [{"BatterySoc": 71}],
        "SSumInfoList": {
            "TotalBatteryOutputPower": 0,
            "TotalPVPower": 0,
            "TotalGridOutputPower": -408,
            "TotalBackUpPower": 0,
        },
    })

    snapshot = await driver.read_telemetry(["battery_power", "ac_delivered_power"])

    assert snapshot["battery_power"] == 408
    assert snapshot["ac_delivered_power"] == 408
    assert snapshot.sample_times["battery_power"] is not None
    assert (
        snapshot.sample_times["battery_power"]
        == snapshot.sample_times["ac_delivered_power"]
    )
    assert snapshot["battery_power_estimated"] is True


@pytest.mark.asyncio
async def test_ac_delivery_replaces_near_zero_reported_battery_power():
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "Storage_list": [{"BatteryChargingPower": 0}],
        "SSumInfoList": {
            "TotalBatteryOutputPower": 0,
            "TotalPVPower": 0,
            "TotalGridOutputPower": -408,
            "TotalBackUpPower": 0,
        },
    })

    snapshot = await driver.read_telemetry(["battery_power", "ac_delivered_power"])

    assert snapshot["battery_power"] == 408
    assert snapshot["ac_delivered_power"] == 408
    assert snapshot["battery_power_estimated"] is True


@pytest.mark.asyncio
async def test_ac_delivery_replaces_small_negative_battery_power_noise():
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "Storage_list": [{"BatterySoc": 71}],
        "SSumInfoList": {
            "TotalBatteryOutputPower": 5,
            "TotalPVPower": 0,
            "TotalGridOutputPower": -408,
            "TotalBackUpPower": 0,
        },
    })

    snapshot = await driver.read_telemetry(["battery_power", "ac_delivered_power"])

    assert snapshot["battery_power"] == 408
    assert snapshot["ac_delivered_power"] == 408


@pytest.mark.asyncio
async def test_nonzero_battery_power_is_preserved_over_ac_estimate():
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "Storage_list": [{"BatteryChargingPower": 1234}],
        "SSumInfoList": {
            "TotalBatteryOutputPower": 0,
            "TotalPVPower": 0,
            "TotalGridOutputPower": -408,
            "TotalBackUpPower": 0,
        },
    })

    snapshot = await driver.read_telemetry(["battery_power", "ac_delivered_power"])

    assert snapshot["battery_power"] == pytest.approx(123.4)
    assert snapshot["ac_delivered_power"] == 408
    assert snapshot["battery_power_estimated"] is False


@pytest.mark.asyncio
async def test_near_zero_battery_telemetry_logs_ac_fallback_inputs(caplog):
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "Storage_list": [{"BatterySoc": 71}],
        "SSumInfoList": {"TotalBatteryOutputPower": 0, "TotalPVPower": 0},
    })
    caplog.set_level(
        logging.DEBUG, logger="custom_components.omnibattery.drivers.aecc"
    )

    snapshot = await driver.read_telemetry(["battery_power", "ac_delivered_power"])

    assert snapshot["battery_power"] == 0
    assert "battery_power=0.0" in caplog.text
    assert "grid_output=None" in caplog.text
    assert "ac_delivered=None" in caplog.text
    assert "fallback_applied=False" in caplog.text


@pytest.mark.asyncio
async def test_power_diagnostic_logging_is_opt_in_allowlisted_and_bounded(
    caplog, monkeypatch
):
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "Storage_list": [
            {
                "BatteryChargingPower": 1250,
                "BatteryDischargingPower": 17,
                "AcChargingPower": 678.9,
                "SerialNumber": "must-not-be-logged",
                "Password": "must-not-be-logged",
            },
            {"AcChargingPower": 2},
            {"AcChargingPower": 3},
            {"AcChargingPower": 4},
            {"AcChargingPower": 5},
        ],
        "SSumInfoList": {
            "TotalBatteryOutputPower": 25,
            "TotalPVPower": 5,
            "TotalGridOutputPower": -25,
            "TotalBackUpPower": 1,
            "TotalACChargePower": 789.1,
            "DeviceId": "must-not-be-logged",
        },
    })
    diagnostic_logger = f"{aecc_module.__name__}.power_diagnostics"
    requested = ["battery_power", "solar_power", "ac_delivered_power"]
    caplog.set_level(logging.INFO, logger=diagnostic_logger)

    await driver.read_telemetry(requested)

    assert not [
        record for record in caplog.records
        if record.name == diagnostic_logger
    ]

    caplog.set_level(logging.DEBUG, logger=diagnostic_logger)
    await driver.read_telemetry(requested)
    await driver.read_telemetry(requested)

    samples = [
        record for record in caplog.records
        if record.name == diagnostic_logger
    ]
    assert len(samples) == 1
    first_sample = samples[0].getMessage()
    assert "BatteryChargingPower': 1250.0" in first_sample
    assert "BatteryDischargingPower': 17.0" in first_sample
    assert "AcChargingPower': 678.9" in first_sample
    assert "AcChargingPower': 2.0" in first_sample
    assert "AcChargingPower': 3.0" in first_sample
    assert "AcChargingPower': 4.0" in first_sample
    assert "AcChargingPower': 5.0" not in first_sample
    assert "TotalBatteryOutputPower': 25.0" in first_sample
    assert "TotalPVPower': 5.0" in first_sample
    assert "TotalGridOutputPower': -25.0" in first_sample
    assert "TotalBackUpPower': 1.0" in first_sample
    assert "TotalACChargePower': 789.1" in first_sample
    assert "battery_power': 100.0" in first_sample
    assert "solar_power': 5.0" in first_sample
    assert "ac_delivered_power': 20.0" in first_sample
    assert "battery_power_estimated': False" in first_sample
    assert "must-not-be-logged" not in first_sample
    assert "SerialNumber" not in first_sample
    assert "Password" not in first_sample
    assert "DeviceId" not in first_sample

    monkeypatch.setattr(aecc_module, "_POWER_DIAGNOSTIC_LOG_INTERVAL_S", 0.0)
    for _ in range(12):
        await driver.read_telemetry(requested)

    samples = [
        record for record in caplog.records
        if record.name == diagnostic_logger
    ]
    assert len(samples) == 10
    assert "10/10" in samples[-1].getMessage()


@pytest.mark.asyncio
async def test_schema_diagnostic_logging_is_key_only_opt_in_and_bounded(
    caplog, monkeypatch
):
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={
        "Storage_list": [{
            "BatterySoc": 48.5,
            "BatteryChargingPower": 987,
            "SerialNumber": "serial-secret",
            "StorageSN": "storage-serial-secret",
            "DeviceIdentifier": "device-identifier-secret",
            "DeviceSN": "device-serial-secret",
            "id": "generic-id-secret",
            "UnitId": "unit-id-secret",
            "BatteryId": "battery-id-secret",
            "Password": "value-secret",
        }],
        "SSumInfoList": {
            "TotalPVPower": 500,
            "DeviceId": "device-secret",
            "DevAddr": "device-address-secret",
            "DeviceAddress": "full-device-address-secret",
            "MacAddress": "mac-secret",
        },
    })
    diagnostic_logger = f"{aecc_module.__name__}.schema_diagnostics"
    caplog.set_level(logging.INFO, logger=diagnostic_logger)

    await driver.read_telemetry(["battery_power"])
    assert not [
        record for record in caplog.records
        if record.name == diagnostic_logger
    ]

    caplog.set_level(logging.DEBUG, logger=diagnostic_logger)
    await driver.read_telemetry(["battery_power"])
    await driver.read_telemetry(["battery_power"])

    samples = [
        record for record in caplog.records
        if record.name == diagnostic_logger
    ]
    assert len(samples) == 1
    first_sample = samples[0].getMessage()
    assert "BatterySoc" in first_sample
    assert "BatteryChargingPower" in first_sample
    assert "TotalPVPower" in first_sample
    for private_value in (
        "48.5",
        "987",
        "500",
        "serial-secret",
        "storage-serial-secret",
        "device-secret",
        "device-address-secret",
        "full-device-address-secret",
        "device-serial-secret",
        "device-identifier-secret",
        "generic-id-secret",
        "unit-id-secret",
        "battery-id-secret",
        "mac-secret",
        "SerialNumber",
        "StorageSN",
        "DeviceIdentifier",
        "DeviceId",
        "DevAddr",
        "DeviceAddress",
        "DeviceSN",
        "id",
        "UnitId",
        "BatteryId",
        "MacAddress",
        "value-secret",
    ):
        assert private_value not in first_sample

    monkeypatch.setattr(aecc_module, "_SCHEMA_DIAGNOSTIC_LOG_INTERVAL_S", 0.0)
    for _ in range(12):
        await driver.read_telemetry(["battery_power"])

    samples = [
        record for record in caplog.records
        if record.name == diagnostic_logger
    ]
    assert len(samples) == aecc_module._SCHEMA_DIAGNOSTIC_MAX_SAMPLES
    assert "10/10" in samples[-1].getMessage()
    assert driver._request.await_count == 15


def test_voltage_current_candidates_match_only_finite_values():
    response = {
        "Storage_list": [{
            "BatteryVoltage": 52.4,
            "Grid_Current": -1.5,
            "DeviceCurrent": 999,
            "CurrentUser": "user-secret",
            "BatteryCurrent": True,
            "PVVoltage": float("nan"),
        }],
        "SSumInfoList": {
            "InverterVoltage": "51.25",
            "GridCurrent": float("inf"),
            "OutputCurrent": 10**10000,
        },
    }

    assert aecc_module._voltage_current_candidates(response) == [
        ("batteryvoltage", 52.4),
        ("gridcurrent", -1.5),
        ("invertervoltage", 51.25),
    ]


def test_voltage_current_candidate_traversal_is_bounded(monkeypatch):
    response = {
        "Storage_list": [{
            "BatteryVoltage": 52.4,
            "Nested": {"GridCurrent": 2.0},
            "GridVoltage": 230,
        }],
        "SSumInfoList": {},
    }

    monkeypatch.setattr(
        aecc_module, "_SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_DEPTH", 1
    )
    assert aecc_module._voltage_current_candidates(response) == [
        ("batteryvoltage", 52.4),
        ("gridvoltage", 230.0),
    ]

    monkeypatch.setattr(
        aecc_module, "_SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_DEPTH", 3
    )
    monkeypatch.setattr(
        aecc_module, "_SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_ITEMS", 3
    )
    assert aecc_module._voltage_current_candidates(response) == [
        ("batteryvoltage", 52.4),
    ]

    monkeypatch.setattr(
        aecc_module, "_SCHEMA_DIAGNOSTIC_MAX_TRAVERSAL_ITEMS", 128
    )
    monkeypatch.setattr(aecc_module, "_SCHEMA_DIAGNOSTIC_MAX_CANDIDATES", 1)
    assert aecc_module._voltage_current_candidates(response) == [
        ("batteryvoltage", 52.4),
    ]


def test_voltage_current_diagnostic_is_debug_only_and_privacy_filtered(caplog):
    driver = AeccTcpDriver("battery.local")
    response = {
        "Storage_list": [{
            "BatteryVoltage": 52.4,
            "DeviceCurrent": 1234567,
            "SerialNumber": "serial-secret",
            "Password": "password-secret",
            "Nested": {
                "GridCurrent": -1.5,
                "DeviceId": "device-secret",
            },
        }],
        "SSumInfoList": {"BatterySoc": 48, "TotalPVPower": 500},
    }
    diagnostic_logger = f"{aecc_module.__name__}.schema_diagnostics"
    caplog.set_level(logging.INFO, logger=diagnostic_logger)

    driver._log_schema_diagnostic_sample(response)
    assert not [
        record for record in caplog.records
        if record.name == diagnostic_logger
    ]
    assert driver._schema_diagnostic_sample_count == 0

    caplog.set_level(logging.DEBUG, logger=diagnostic_logger)
    driver._log_schema_diagnostic_sample(response)
    sample = next(
        record.getMessage()
        for record in caplog.records
        if record.name == diagnostic_logger
    )
    candidate_output = sample.split("voltage_current=", maxsplit=1)[1]
    assert "('batteryvoltage', 52.4)" in candidate_output
    assert "('gridcurrent', -1.5)" in candidate_output
    assert "devicecurrent" not in candidate_output
    assert "1234567" not in sample
    for private_value in (
        "serial-secret",
        "password-secret",
        "device-secret",
        "SerialNumber",
        "DeviceId",
    ):
        assert private_value not in sample


def test_capabilities_allow_for_observed_aecc_response_latency():
    capabilities = AeccTcpDriver("battery.local").capabilities

    assert capabilities.actuator_latency_s == 25.0
    assert capabilities.readback_latency_s == 45.0
    assert capabilities.engage_grace_s == 45.0
    assert capabilities.setpoint_confirm_reliable is False
    assert capabilities.independent_power_planes is False
    assert capabilities.lifetime_counters_ac is False


@pytest.mark.asyncio
async def test_setpoint_sign_clamping_and_readback():
    driver = AeccTcpDriver("battery.local", max_charge_power_w=800)
    driver._has_storage = True
    driver._request = AsyncMock(side_effect=[
        {"Response": "OK"},
        {"ControlInfo": {"3003": "1,00:00,23:59,-800,0,6,5,0,0,100,10"}},
    ])

    result = await driver.apply_setpoint(2400)

    assert result.ok is True
    assert result.net_power_w == 800
    assert result.confirmed is True
    write = driver._request.await_args_list[0]
    assert write.args[0] == "Energycontrolparameters"
    assert write.kwargs["set_command"] is True
    assert write.args[1]["SetControlInfo"]["3003"].split(",")[3] == "-800"


@pytest.mark.asyncio
async def test_control_slot_ack_can_precede_settled_power_telemetry():
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(side_effect=[
        {"Response": "OK"},
        {"ControlInfo": {"3003": "0,00:00,00:00,0,0,0,0,0,0,100,10"}},
        {
            "Storage_list": [
                {"BatteryChargingPower": 1250, "BatteryDischargingPower": 0}
            ],
            "SSumInfoList": {},
        },
    ])

    result = await driver.apply_setpoint(0)
    telemetry = await driver.read_telemetry(["battery_power"])

    assert result.ok is True
    assert result.confirmed is True
    assert result.applied == {"power_setpoint": 0}
    assert telemetry["battery_power"] == pytest.approx(125)


@pytest.mark.asyncio
async def test_discharge_and_idle_use_aecc_register_sign_and_slot():
    driver = AeccTcpDriver(
        "battery.local",
        max_charge_power_w=2400,
        max_discharge_power_w=2400,
    )
    driver._request = AsyncMock(return_value={"Response": "OK"})

    discharge = await driver.apply_setpoint(-900, read_back=False)
    idle = await driver.apply_setpoint(0, read_back=False)

    assert discharge.net_power_w == -900
    assert driver._request.await_args_list[0].args[1]["SetControlInfo"]["3003"].split(",")[3] == "900"
    assert idle.net_power_w == 0
    assert driver._request.await_args_list[1].args[1]["SetControlInfo"]["3003"].startswith(
        "0,00:00,00:00,0"
    )


@pytest.mark.asyncio
async def test_setpoint_write_failure_is_not_reported_as_success():
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value=None)

    result = await driver.apply_setpoint(500, read_back=False)

    assert result.ok is False
    assert result.failure_reason == "setpoint_write_failed"


@pytest.mark.asyncio
async def test_apply_config_sets_extended_limit_and_caps_power_at_s2400_rating():
    driver = AeccTcpDriver("battery.local")
    driver._request = AsyncMock(return_value={"Response": "OK"})

    assert await driver.apply_config(
        max_soc_pct=95,
        min_soc_pct=10,
        max_charge_power_w=3000,
        max_discharge_power_w=1800,
    )
    limit_write = driver._request.await_args_list[0]
    assert limit_write.args[1]["SetControlInfo"] == {"3039": "2400"}

    result = await driver.apply_setpoint(3000, read_back=False)

    assert result.net_power_w == 2400


@pytest.mark.asyncio
async def test_tcp_connection_failure_can_be_retried(monkeypatch):
    reader = asyncio.StreamReader()
    attempts = 0

    async def open_connection(host, port):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("offline")
        writer = _FakeWriter(
            reader,
            lambda payload, target: _feed_response(
                payload,
                target,
                {
                    "Storage_list": [{"BatterySoc": 45}],
                    "SSumInfoList": {},
                },
            ),
        )
        return reader, writer

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    driver = AeccTcpDriver("battery.local")

    assert await driver.connect() is False
    assert await driver.connect() is True
    assert attempts == 4  # JSON reconnect, Modbus probe, then JSON socket restoration.
    assert driver.connected is True
    await driver.close()


@pytest.mark.asyncio
async def test_concurrent_requests_keep_serials_with_slow_drain():
    driver = AeccTcpDriver("battery.local")
    drain_started = asyncio.Event()
    release_drain = asyncio.Event()
    expected_serials = []
    writer = _FakeWriter(asyncio.StreamReader(), lambda *_: None)
    drain = writer.drain

    async def slow_drain():
        if not drain_started.is_set():
            drain_started.set()
            await release_drain.wait()
        await drain()

    writer.drain = slow_drain
    driver._get_reader_writer_unlocked = AsyncMock(return_value=(writer.reader, writer))

    async def read_json(_reader, expected_serial):
        expected_serials.append(expected_serial)
        return {"SerialNumber": expected_serial}

    driver._read_json = read_json
    first = asyncio.create_task(driver._request("First"))
    await drain_started.wait()
    second = asyncio.create_task(driver._request("Second"))
    await asyncio.sleep(0)
    release_drain.set()

    assert await asyncio.gather(first, second) == [
        {"SerialNumber": 1},
        {"SerialNumber": 2},
    ]
    assert expected_serials == [1, 2]


@pytest.mark.asyncio
async def test_config_flow_probes_and_saves_aecc_endpoint(monkeypatch):
    flow = MarstekVenusConfigFlow()
    flow.battery_index = 0
    flow._current_battery_data = {"brand": "aecc"}
    flow.async_step_battery_limits = AsyncMock(return_value={"type": "form"})
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(AeccTcpDriver, "probe", probe)

    form = await flow.async_step_battery_connection_aecc()
    field_defaults = {
        marker.schema: marker.default()
        for marker in form["data_schema"].schema
    }
    assert field_defaults["aecc_modbus_telemetry_enabled"] is True

    result = await flow.async_step_battery_connection_aecc({
        "name": "Garage",
        "host": "192.0.2.10",
        "port": 8080,
        "manufacturer": "Sunpura",
        "model": "S2400",
        "aecc_modbus_telemetry_enabled": False,
    })

    assert result == {"type": "form"}
    probe.assert_awaited_once_with(
        "192.0.2.10", 8080, modbus_telemetry_enabled=False
    )
    assert flow._current_battery_data["brand"] == "aecc"
    assert flow._current_battery_data["max_charge_power"] == 800
    assert flow._current_battery_data["max_discharge_power"] == 800
    assert flow._current_battery_data["aecc_modbus_telemetry_enabled"] is False
    configured_driver = AeccTcpDriver.from_config(
        flow._current_battery_data,
        SimpleNamespace(max_charge_power_w=800, max_discharge_power_w=800),
    )
    assert configured_driver._modbus_telemetry_enabled is False
    flow.async_step_battery_limits.assert_awaited_once()


@pytest.mark.asyncio
async def test_options_skip_probe_for_unchanged_aecc_endpoint(monkeypatch):
    current = {
        "name": "Garage",
        "host": "192.0.2.10",
        "port": 8080,
        "manufacturer": "Sunpura",
        "model": "S2400",
        "aecc_modbus_telemetry_enabled": True,
    }
    user_input = {
        **current,
        "aecc_modbus_telemetry_enabled": False,
    }
    flow = SimpleNamespace(battery_index=0)
    context = SetupContext(
        kind=FlowKind.OPTIONS,
        battery=current,
        entry=None,
        coordinator=None,
    )
    probe = AsyncMock(return_value=False)
    monkeypatch.setattr(aecc_flow_module, "_probe", probe)

    result = await aecc_flow_module._connection(flow, user_input, context)

    assert result["aecc_modbus_telemetry_enabled"] is False
    probe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("192.0.2.11", 8080),
        ("192.0.2.10", 8081),
    ],
)
async def test_options_probe_changed_aecc_endpoint(
    monkeypatch, host, port
):
    current = {
        "name": "Garage",
        "host": "192.0.2.10",
        "port": 8080,
        "manufacturer": "Sunpura",
        "model": "S2400",
        "aecc_modbus_telemetry_enabled": True,
    }
    user_input = {
        **current,
        "host": host,
        "port": port,
        "aecc_modbus_telemetry_enabled": False,
    }
    flow = SimpleNamespace(battery_index=0)
    context = SetupContext(
        kind=FlowKind.OPTIONS,
        battery=current,
        entry=None,
        coordinator=None,
    )
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(aecc_flow_module, "_probe", probe)

    result = await aecc_flow_module._connection(flow, user_input, context)

    assert result["host"] == host
    assert result["port"] == port
    probe.assert_awaited_once_with(
        host, port, modbus_telemetry_enabled=False
    )
