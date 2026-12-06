"""The battery panel keeps optional AECC Modbus diagnostics distinct."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PANEL = Path("custom_components/omnibattery/frontend/marstek-panel.js").resolve()

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const ctx = {
  HTMLElement: class {},
  customElements: { get: () => null, define: () => {} },
  document: {}, window: {}, console,
};
vm.createContext(ctx);
const src = fs.readFileSync(process.argv[2], "utf8").replace(/import\.meta\.url/g, '"file:///"');
vm.runInContext(src + "\n;this.__cls = MarstekVenusPanel;", ctx);

const entities = {};
const states = {};
const add = (key, state, unit, disabledBy = null) => {
  const id = `sensor.aecc_${key}`;
  entities[id] = {
    entity_id: id, platform: "omnibattery", translation_key: key, device_id: "aecc",
    disabled_by: disabledBy,
  };
  states[id] = { entity_id: id, state: String(state), attributes: { unit_of_measurement: unit } };
};
add("battery_soc", 80);
add("battery_power", 250, "W");
add("solar_power", 420, "W");
add("internal_temperature", 24.8, "°C");
add("modbus_available_charge_power", 2380, "W");
add("modbus_nominal_battery_power", 2400, "W", "integration");
add("modbus_pv_radiator_temperature", 48.2, "°C", "integration");
add("modbus_inverter_temperature", 49.3, "°C");
add("modbus_transformer_temperature", 65.8, "°C", "integration");
delete entities["sensor.aecc_modbus_inverter_temperature"].disabled_by;
delete entities["sensor.aecc_modbus_transformer_temperature"].disabled_by;
delete states["sensor.aecc_modbus_transformer_temperature"];

const inst = Object.create(ctx.__cls.prototype);
inst._hass = { entities, states, devices: {}, locale: { language: "en" } };
inst._domain = () => "omnibattery";
inst._lang = () => "en";
const battery = inst._batteryModel()[0];
const fullSignature = inst._batteryCardSig(battery);
const enabledDiagnostics = inst._aeccDiagnosticMetrics(battery)
  .map(([, , key]) => key);
const withoutDiagnostics = { ...battery, entIds: { ...battery.entIds } };
for (const key of [
  "modbus_available_charge_power", "modbus_nominal_battery_power",
  "modbus_pv_radiator_temperature", "modbus_inverter_temperature",
  "modbus_transformer_temperature",
]) delete withoutDiagnostics.entIds[key];
const noEnabledSignature = (() => {
  for (const id of Object.keys(entities)) {
    if (entities[id].translation_key.startsWith("modbus_")) {
      entities[id].disabled_by = "integration";
    }
  }
  return inst._batteryCardSig(battery);
})();
console.log(JSON.stringify({
  values: {
    batteryPower: battery.powerW,
    solarPower: battery.solarPowerW,
    internalTemperature: battery.temp,
    availableChargePower: battery.aeccAvailableChargePower,
    nominalBatteryPower: battery.aeccNominalBatteryPower,
    pvRadiatorTemperature: battery.aeccPvRadiatorTemperature,
    inverterTemperature: battery.aeccInverterTemperature,
    transformerTemperature: battery.aeccTransformerTemperature,
  },
  enabledDiagnostics,
  fallbackExcludesDiagnosticWithoutState:
    !inst._aeccDiagnosticMetrics(battery)
      .some(([, , key]) => key === "modbus_transformer_temperature"),
  signatureChangesWithOptionalDiagnostics:
    fullSignature !== inst._batteryCardSig(withoutDiagnostics),
  accordionAbsentWhenAllDiagnosticsDisabled:
    inst._aeccDiagnosticMetrics(battery).length === 0,
  signatureChangesWhenAllDiagnosticsDisabled:
    fullSignature !== noEnabledSignature,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_aecc_diagnostics_are_separate_and_optional(tmp_path):
    script = tmp_path / "harness.js"
    script.write_text(HARNESS, encoding="utf-8")
    out = subprocess.run(
        ["node", str(script), str(PANEL)],
        capture_output=True, text=True, check=True,
    ).stdout
    result = json.loads(out.strip().splitlines()[-1])

    assert result["values"] == {
        "batteryPower": 250,
        "solarPower": 420,
        "internalTemperature": 24.8,
        "availableChargePower": 2380,
        "nominalBatteryPower": 2400,
        "pvRadiatorTemperature": 48.2,
        "inverterTemperature": 49.3,
        "transformerTemperature": None,
    }
    assert result["enabledDiagnostics"] == [
        "modbus_available_charge_power",
        "modbus_inverter_temperature",
    ]
    assert result["fallbackExcludesDiagnosticWithoutState"] is True
    assert result["signatureChangesWithOptionalDiagnostics"] is True
    assert result["accordionAbsentWhenAllDiagnosticsDisabled"] is True
    assert result["signatureChangesWhenAllDiagnosticsDisabled"] is True
