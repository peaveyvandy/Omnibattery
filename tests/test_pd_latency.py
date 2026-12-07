"""Per-actuator persistence for normal PD allocation increases."""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from custom_components.omnibattery.control import power_distribution
from custom_components.omnibattery.control.power_distribution import PowerDistribution


@dataclass(eq=False)
class _Battery:
    name: str
    latency_s: float
    commanded_charge_power: int = 0
    commanded_discharge_power: int = 0

    @property
    def capabilities(self):
        return SimpleNamespace(actuator_latency_s=self.latency_s)


def _distribution(*batteries):
    return PowerDistribution(
        None,
        None,
        SimpleNamespace(coordinators=list(batteries)),
    )


def _apply(pd, allocation, _now, *, is_charging=False, allow_increases=True):
    emitted = pd._apply_latency_increase_persistence(
        dict(allocation),
        is_charging,
        allow_increases=allow_increases,
    )
    for battery, power in emitted.items():
        if is_charging:
            battery.commanded_charge_power = int(power)
            battery.commanded_discharge_power = 0
        else:
            battery.commanded_discharge_power = int(power)
            battery.commanded_charge_power = 0
    return emitted


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(power_distribution.time, "monotonic", lambda: now[0])
    return now


def test_one_second_alternation_does_not_repeat_slow_increases(clock):
    aecc = _Battery("AECC", latency_s=25.0, commanded_discharge_power=500)
    pd = _distribution(aecc)

    outputs = []
    for second in range(30):
        clock[0] = float(second)
        requested = 800 if second % 2 == 0 else 400
        outputs.append(_apply(pd, {aecc: requested}, clock)[aecc])

    assert outputs[0] == 500
    assert outputs[1] == 400
    assert all(power <= 500 for power in outputs)
    assert aecc.commanded_discharge_power == 400
    assert aecc not in pd._latency_increase_pending


def test_sustained_step_applies_latest_request_after_latency(clock):
    aecc = _Battery("AECC", latency_s=25.0, commanded_discharge_power=500)
    pd = _distribution(aecc)

    assert _apply(pd, {aecc: 900}, clock)[aecc] == 500
    clock[0] = 10.0
    assert _apply(pd, {aecc: 1100}, clock)[aecc] == 500
    clock[0] = 25.0
    assert _apply(pd, {aecc: 1400}, clock)[aecc] == 1400


def test_slow_only_uses_aecc_latency(clock):
    aecc = _Battery("AECC", latency_s=25.0, commanded_discharge_power=300)
    pd = _distribution(aecc)

    assert _apply(pd, {aecc: 700}, clock)[aecc] == 300
    clock[0] = 24.0
    assert _apply(pd, {aecc: 700}, clock)[aecc] == 300
    clock[0] = 25.0
    assert _apply(pd, {aecc: 700}, clock)[aecc] == 700


def test_fast_only_uses_zendure_latency(clock):
    zendure = _Battery("Zendure", latency_s=3.0, commanded_discharge_power=300)
    pd = _distribution(zendure)

    assert _apply(pd, {zendure: 700}, clock)[zendure] == 300
    clock[0] = 2.0
    assert _apply(pd, {zendure: 700}, clock)[zendure] == 300
    clock[0] = 3.0
    assert _apply(pd, {zendure: 700}, clock)[zendure] == 700


def test_charge_increase_uses_the_charge_setpoint(clock):
    aecc = _Battery("AECC", latency_s=25.0, commanded_charge_power=300)
    pd = _distribution(aecc)

    assert _apply(pd, {aecc: 700}, clock, is_charging=True)[aecc] == 300
    clock[0] = 25.0
    assert _apply(pd, {aecc: 700}, clock, is_charging=True)[aecc] == 700


def test_mixed_fleet_advances_each_actuator_independently(clock):
    aecc = _Battery("AECC", latency_s=25.0, commanded_discharge_power=300)
    zendure = _Battery("Zendure", latency_s=3.0, commanded_discharge_power=300)
    pd = _distribution(aecc, zendure)

    allocation = {aecc: 700, zendure: 700}
    assert _apply(pd, allocation, clock) == {aecc: 300, zendure: 300}
    clock[0] = 3.0
    assert _apply(pd, allocation, clock) == {aecc: 300, zendure: 700}
    clock[0] = 25.0
    assert _apply(pd, allocation, clock) == {aecc: 700, zendure: 700}


def test_zero_decrease_and_stale_sample_bypass_or_clear_pending(clock):
    aecc = _Battery("AECC", latency_s=25.0, commanded_discharge_power=500)
    pd = _distribution(aecc)

    assert _apply(pd, {aecc: 900}, clock)[aecc] == 500
    clock[0] = 2.0
    assert _apply(pd, {aecc: 300}, clock)[aecc] == 300
    assert aecc not in pd._latency_increase_pending

    assert _apply(pd, {aecc: 600}, clock)[aecc] == 300
    assert _apply(pd, {aecc: 900}, clock)[aecc] == 300
    assert aecc in pd._latency_increase_pending
    assert _apply(pd, {aecc: 900}, clock, allow_increases=False)[aecc] == 300
    assert aecc not in pd._latency_increase_pending

    assert _apply(pd, {aecc: 0}, clock)[aecc] == 0
    assert aecc not in pd._latency_increase_pending


def test_unselected_battery_pending_increase_is_cleared(clock):
    aecc = _Battery("AECC", latency_s=25.0, commanded_discharge_power=500)
    zendure = _Battery("Zendure", latency_s=3.0, commanded_discharge_power=400)
    pd = _distribution(aecc, zendure)

    _apply(pd, {aecc: 900, zendure: 400}, clock)
    assert aecc in pd._latency_increase_pending

    _apply(pd, {zendure: 400}, clock)
    assert aecc not in pd._latency_increase_pending
