from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.pricing import (
    SLOT_PURPOSE_DEFICIT,
    PriceSlot,
)
from tests.test_control_sample_scheduling import _predictive_controller, _state


class _HashableNamespace(SimpleNamespace):
    __hash__ = object.__hash__


def _paced_controller(*, now, slot_end=None, quota_kwh=0.382, soc=34.0):
    slot = PriceSlot(
        now - timedelta(minutes=5),
        slot_end or now + timedelta(minutes=55),
        0.2,
    )
    coordinator = _HashableNamespace(
        name="Sunpura",
        data={"battery_soc": soc, "battery_total_energy": 2.08},
        capabilities=SimpleNamespace(
            actuator_latency_s=25.0,
            readback_latency_s=45.0,
            predictive_slot_energy_pacing=True,
        ),
    )
    schedule = SimpleNamespace(
        selected_slots=[slot],
        slot_energy_targets_kwh={slot: quota_kwh},
    )
    controller = SimpleNamespace(
        predictive_charging_mode="dynamic_pricing",
        _active_dynamic_slot_purpose=SLOT_PURPOSE_DEFICIT,
        coordinators=[coordinator],
        _dynamic_pricing_schedule=schedule,
        _pricing_mgr=SimpleNamespace(_now=lambda: now),
        _slot_charge_baseline=None,
    )
    return controller, coordinator, slot


def _paced_rate(controller):
    return ChargeDischargeController._predictive_energy_paced_charge_w(controller)


def test_paced_rate_uses_remaining_slot_energy_and_time_with_aecc_latency():
    now = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
    controller, _, _ = _paced_controller(now=now)

    rate = _paced_rate(controller)

    expected = 0.382 * 3_600_000 / (55 * 60 - 45) / 0.85
    assert rate == pytest.approx(expected)
    assert rate < 2200


def test_paced_rate_is_enabled_by_driver_capability_not_brand():
    now = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
    controller, coordinator, _ = _paced_controller(now=now)
    coordinator.capabilities.predictive_slot_energy_pacing = False

    assert _paced_rate(controller) is None


def test_paced_rate_subtracts_energy_already_delivered():
    now = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
    controller, coordinator, _ = _paced_controller(now=now)
    _paced_rate(controller)
    coordinator.data["battery_soc"] += 0.1 / 2.08 * 100

    assert _paced_rate(controller) == pytest.approx(
        0.282 * 3_600_000 / (55 * 60 - 45) / 0.85
    )


def test_paced_rate_refreshes_the_slot_quota_instead_of_using_a_cached_target():
    now = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
    controller, _, slot = _paced_controller(now=now)
    original = _paced_rate(controller)
    controller._dynamic_pricing_schedule.slot_energy_targets_kwh[slot] = 0.1

    assert _paced_rate(controller) < original


def test_paced_rate_handles_expired_and_latency_short_windows():
    now = datetime(2026, 12, 8, 5, 59, 30, tzinfo=timezone.utc)
    controller, _, _ = _paced_controller(now=now, slot_end=now + timedelta(seconds=30))

    assert _paced_rate(controller) > 2200

    controller._pricing_mgr._now = lambda: now + timedelta(seconds=30)
    assert _paced_rate(controller) == 0.0


def test_predictive_handler_dispatches_the_energy_rate_instead_of_grid_target():
    now = datetime.now(timezone.utc)
    state_holder = {"state": _state(100.0, now)}
    writes = []
    controller = _predictive_controller(state_holder, writes)
    coordinator = controller.coordinators[0]
    coordinator.capabilities = SimpleNamespace(
        actuator_latency_s=25.0,
        readback_latency_s=45.0,
        predictive_slot_energy_pacing=True,
    )
    coordinator.data["battery_total_energy"] = 2.08
    slot = PriceSlot(now - timedelta(minutes=5), now + timedelta(minutes=55), 0.2)
    controller._dynamic_pricing_schedule = SimpleNamespace(
        selected_slots=[slot],
        slot_energy_targets_kwh={slot: 0.1},
    )
    controller._active_dynamic_slot_purpose = SLOT_PURPOSE_DEFICIT
    controller._pricing_mgr = SimpleNamespace(_now=lambda: now)
    controller._compute_predictive_target_soc = lambda: {coordinator: 80.0}

    asyncio.run(controller._handle_predictive_grid_charging())

    expected = 0.1 * 3_600_000 / (55 * 60 - 45) / 0.85
    assert writes[-1][1] == pytest.approx(expected)
    assert writes[-1][1] < controller._predictive_charge_ceiling()


def test_dispatch_holds_setpoint_until_aecc_readback_latency_elapses(monkeypatch):
    now = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
    controller, coordinator, _ = _paced_controller(now=now)
    writes = []
    monotonic = {"now": 100.0}

    async def set_power(coord, charge, discharge):
        writes.append((coord, charge, discharge))

    controller.previous_power = 0.0
    controller._predictive_charge_ceiling = lambda: 7000.0
    controller._predictive_hard_limit_confirmed = lambda **_kwargs: False
    controller._measured_battery_power = lambda: 1000.0
    controller._power_distribution = SimpleNamespace(
        _select_batteries_for_operation=lambda _w, batteries, is_charging: batteries,
        _distribute_power_by_limits=lambda w, batteries, is_charging: {
            battery: w / len(batteries) for battery in batteries
        },
    )
    controller._set_battery_power = set_power
    controller.coordinators = [coordinator]
    monkeypatch.setattr(
        "custom_components.omnibattery.time.monotonic",
        lambda: monotonic["now"],
    )

    dispatch = ChargeDischargeController._handle_predictive_energy_paced_charge
    asyncio.run(dispatch(
        controller,
        sensor_filtered=6800.0,
        has_new_control_sample=True,
        has_fresh_publication=True,
        sensor_within_stale_tolerance=True,
        available_batteries=[coordinator],
        max_battery_charge=2200.0,
        requested_charge_w=800.0,
    ))
    assert writes[-1][1] == pytest.approx(200.0)

    monotonic["now"] += 25.0
    asyncio.run(dispatch(
        controller,
        sensor_filtered=4000.0,
        has_new_control_sample=True,
        has_fresh_publication=True,
        sensor_within_stale_tolerance=True,
        available_batteries=[coordinator],
        max_battery_charge=2200.0,
        requested_charge_w=1800.0,
    ))
    assert writes[-1][1] == pytest.approx(200.0)
    assert len(writes) == 1

    monotonic["now"] += 20.0
    asyncio.run(dispatch(
        controller,
        sensor_filtered=5000.0,
        has_new_control_sample=True,
        has_fresh_publication=True,
        sensor_within_stale_tolerance=True,
        available_batteries=[coordinator],
        max_battery_charge=2200.0,
        requested_charge_w=1200.0,
    ))
    assert writes[-1][1] == pytest.approx(1200.0)
    assert controller.previous_power == pytest.approx(-1200.0)
