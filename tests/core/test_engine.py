"""Engine: full ticks from raw states to commands, sessions and push intents."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time, timedelta

import pytest

from custom_components.ev_charging_pilot.core.executor import ExecState
from custom_components.ev_charging_pilot.core.inputs import Inp
from custom_components.ev_charging_pilot.core.model import Reason
from custom_components.ev_charging_pilot.core.planner import OverrideMode, WeeklySchedule
from custom_components.ev_charging_pilot.core.ports import CommandKind

from .world import TZ, WITH_CP, WITH_OVMS, World


def local(*args):
    return datetime(*args, tzinfo=TZ)


def test_fixed_start_night_charges_and_records_session():
    # Tuesday 02:59, plan without SOC falls back to the fixed start 03:00.
    world = World(local(2026, 10, 13, 2, 59))
    world.run(55)
    assert CommandKind.ENABLE_CHARGER not in world.commands
    world.run(120)
    assert world.commands[0] is CommandKind.ENABLE_CHARGER
    assert world.engine.executor.state is ExecState.CHARGING
    assert world.engine.desired.reason is Reason.SCHEDULE
    # 05:30 departure ends the window → Halo off, session closed with energy and cost.
    world.now = local(2026, 10, 13, 5, 29, 55)
    world.tick(10)
    world.run(30)
    assert CommandKind.DISABLE_CHARGER in world.commands
    world.run(60)  # the session waits for late Halo counter readings
    sessions = world.engine.monitor.data.sessions
    assert len(sessions) == 1
    assert sessions[0].success
    assert sessions[0].grid_energy_kwh > 0
    assert sessions[0].cost_eur > 0
    assert world.engine.last_result["success"] is True


def test_charge_now_override_and_unplug_ends_it():
    world = World(local(2026, 10, 13, 12, 0))
    world.engine.set_override(world.now, OverrideMode.UNTIL_UNPLUGGED)
    world.run(60)
    assert world.engine.executor.state is ExecState.CHARGING
    world.set(Inp.CABLE_CONNECTED, "off")
    world.tick()
    assert world.engine.override is None
    assert world.engine.executor.state is ExecState.DISCONNECTED
    assert "SESSION_END" in world.events


def test_automation_off_leaves_halo_alone():
    world = World(local(2026, 10, 13, 3, 30))
    world.engine.set_automation(world.now, False)
    world.set(Inp.CHARGER_ENABLE, "on")
    world.run(300)
    assert world.commands == []
    assert world.engine.desired.reason is Reason.AUTOMATION_OFF


def test_failed_start_pushes_and_records_failed_session():
    world = World(local(2026, 10, 13, 3, 0), configured=WITH_CP, cp_pulse=True,
                  cp_failsafe_verified=True)
    world.car_charges_when_enabled = False
    world.run(300)
    assert CommandKind.CP_PULSE in world.commands
    assert world.engine.executor.state is ExecState.START_FAILED
    assert "start_failed" in world.notifications
    failed = world.engine.monitor.data.sessions[-1]
    assert not failed.success
    assert failed.cp_wakeup_used
    assert failed.failure_code == "CHARGE_START_FAILED"


def test_shelly_unavailable_is_error_and_pushes_cp():
    world = World(local(2026, 10, 13, 12, 0), configured=WITH_CP)
    world.set(Inp.CP_RELAY, "unavailable")
    world.tick()
    assert world.engine.health.status == "ERROR"
    assert "cp" in world.notifications


def test_plug_in_offers_actionable_notification():
    world = World(local(2026, 10, 13, 18, 0))
    world.set(Inp.CABLE_CONNECTED, "off")
    world.tick()
    world.set(Inp.CABLE_CONNECTED, "on")
    result = world.tick()
    assert any(n.actionable for n in result.notifications)
    assert "PLUGGED_IN" in world.events


def test_evening_plug_reminder_once_per_day():
    world = World(local(2026, 10, 13, 20, 59, 50), plug_reminder_time="21:00:00")
    world.set(Inp.CABLE_CONNECTED, "off")
    world.run(30)
    world.run(30)
    assert world.notifications.count("plug_reminder") == 1


def test_target_soc_stops_charging_with_good_soc_only():
    world = World(local(2026, 10, 13, 4, 0), configured=WITH_OVMS)
    world.set(Inp.OVMS_SOC, "50")
    world.set(Inp.OVMS_CHARGING, "on")
    world.run(60)
    assert world.engine.executor.state is ExecState.CHARGING
    assert world.engine.desired.reason is Reason.SCHEDULE
    # An old SOC (sleeping car, no update) never switches off.
    world.set(Inp.OVMS_SOC, "91")
    world.updated[Inp.OVMS_SOC] = world.reported[Inp.OVMS_SOC] = world.now.replace(hour=2)
    world.run(150)
    assert CommandKind.DISABLE_CHARGER not in world.commands
    world.set(Inp.OVMS_SOC, "89")  # OVMS reports the SOC step by step
    world.run(5)
    world.set(Inp.OVMS_SOC, "91")
    world.updated[Inp.OVMS_SOC] = world.reported[Inp.OVMS_SOC] = world.now
    world.run(30)
    assert world.engine.desired.reason is Reason.TARGET_SOC_REACHED
    assert CommandKind.DISABLE_CHARGER in world.commands
    assert CommandKind.CP_PULSE not in world.commands


def test_window_start_is_latched_while_soc_rises():
    world = World(local(2026, 10, 13, 4, 0), configured=WITH_OVMS)
    world.set(Inp.OVMS_SOC, "40")
    world.set(Inp.OVMS_CHARGING, "off")
    world.tick()
    start = world.engine.active_window.start if world.engine.active_window else None
    assert start is not None and start <= world.now
    world.set(Inp.OVMS_SOC, "85")
    world.tick()
    assert world.engine.active_window is not None
    assert world.engine.active_window.start == start


def test_one_shot_tonight_on_a_weekend():
    world = World(local(2026, 10, 17, 20, 0))  # Saturday – no weekday plan
    world.engine.start_one_shot(world.now)
    world.tick()
    assert world.engine.next_window.reason is Reason.ONE_SHOT
    world.now = local(2026, 10, 18, 3, 0)
    world.run(60)
    assert world.engine.desired.reason is Reason.ONE_SHOT
    world.now = local(2026, 10, 18, 5, 31)
    world.tick()
    assert world.engine.one_shot is None


def test_manual_cp_wakeup_respects_failsafe():
    world = World(local(2026, 10, 13, 12, 0), configured=WITH_CP, cp_pulse=True)
    world.tick()
    world.apply(world.engine.wakeup(world.now, CommandKind.CP_PULSE))
    assert CommandKind.CP_PULSE not in world.commands
    assert "WAKEUP_REJECTED" in world.events


def test_plans_round_trip_and_primary_update():
    world = World(local(2026, 10, 13, 12, 0))
    world.engine.update_primary_plan(world.now, departure_time="06:15")
    assert world.engine.plans[0].departure_time == time(6, 15)
    data = world.engine.as_dict()
    other = World(local(2026, 10, 13, 12, 0))
    other.engine.restore(data)
    assert other.engine.plans == world.engine.plans


def test_restart_during_session_resumes_it():
    world = World(local(2026, 10, 13, 12, 0))
    world.engine.set_override(world.now, OverrideMode.UNTIL_UNPLUGGED)
    world.run(60)
    saved = world.engine.as_dict()
    restarted = World(local(2026, 10, 13, 12, 1))
    restarted.states = dict(world.states)
    restarted.updated = dict(world.updated)
    restarted.reported = dict(world.reported)
    restarted.engine.restore(saved)
    restarted.run(30)
    assert restarted.engine.executor.state is ExecState.CHARGING
    assert restarted.engine.sessions.open is not None
    assert restarted.engine.sessions.open.session_id == world.engine.sessions.open.session_id


def test_disabled_plan_produces_no_window():
    world = World(local(2026, 10, 13, 3, 30))
    world.engine.set_plans(world.now, [WeeklySchedule(id="x", enabled=False)])
    world.tick()
    assert world.engine.next_window is None
    assert world.engine.desired.reason is Reason.DEFAULT_OFF


def test_data_conflict_is_flagged():
    world = World(local(2026, 10, 13, 12, 0), configured=WITH_OVMS)
    world.set(Inp.OVMS_CHARGING, "off")
    world.set(Inp.OVMS_SOC, "50")
    world.engine.set_override(world.now, OverrideMode.UNTIL_UNPLUGGED)
    world.run(30)
    # different polling delays: a short contradiction is no conflict yet
    assert not world.engine.data_conflict
    world.run(180)
    assert world.engine.data_conflict
    assert "DATA_CONFLICT" in world.events


def climate_world(policy: str, configured=WITH_OVMS) -> World:
    """Tuesday 05:10, departure 05:30, target 90 % already reached, 10 °C outside → 10 min."""
    world = World(local(2026, 10, 13, 5, 10), configured=configured, ovms_port=True,
                  climate_enabled=True, ovms_enabled=True, climate_after_target_soc=policy,
                  ovms_climate_command="homelink {level}")
    world.set(Inp.OVMS_SOC, "92")
    world.set(Inp.OVMS_CHARGING, "off")
    world.set(Inp.OVMS_OUTSIDE_TEMP, "6")
    return world


def test_climate_allow_topup_enables_halo_and_starts_climate():
    world = climate_world("allow_topup")
    world.run(60)
    assert world.engine.desired.reason is Reason.TARGET_SOC_REACHED  # before the climate window
    world.now = local(2026, 10, 13, 5, 25, 30)  # 05:30 + 5 min − 10 min
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(10)
    assert world.engine.desired.reason is Reason.CLIMATE
    assert world.engine.desired.charger_enabled is True
    assert CommandKind.CLIMATE_START in world.commands
    assert world.commands.count(CommandKind.CLIMATE_START) == 1


def test_climate_battery_only_keeps_halo_off():
    world = climate_world("battery_only")
    world.now = local(2026, 10, 13, 5, 25, 30)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(10)
    assert world.engine.desired.reason is Reason.TARGET_SOC_REACHED
    assert world.engine.desired.charger_enabled is False
    assert world.engine.desired.climate is not None
    assert CommandKind.CLIMATE_START in world.commands


def test_climate_blocked_without_soc():
    world = climate_world("allow_topup")
    world.set(Inp.OVMS_SOC, "20")
    world.now = local(2026, 10, 13, 5, 25, 30)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(10)
    assert world.engine.climate_blocked == "SOC_TOO_LOW"
    assert CommandKind.CLIMATE_START not in world.commands


def test_plug_in_push_buttons_expire_with_the_plug_in():
    world = World(local(2026, 10, 13, 12, 0))
    world.set(Inp.CABLE_CONNECTED, "off")
    world.run(10)
    world.set(Inp.CABLE_CONNECTED, "on")
    world.run(10)
    assert world.engine.plug_offer_valid(world.now)
    assert not world.engine.plug_offer_valid(world.now + timedelta(hours=13))
    world.set(Inp.CABLE_CONNECTED, "off")
    world.run(10)
    assert not world.engine.plug_offer_valid(world.now)  # unplugged since the push


def test_failed_start_push_offers_retry():
    world = World(local(2026, 10, 13, 4, 0))
    world.car_charges_when_enabled = False
    world.run(900)
    failed = [n for r in world.results for n in r.notifications if n.category == "start_failed"]
    assert failed and failed[0].actions == ("retry",)
    assert "Stecker" in failed[0].message
    world.car_charges_when_enabled = True
    world.engine.retry(world.now)
    world.run(300)
    assert world.engine.executor.state is ExecState.CHARGING


def test_one_off_departure_with_date_and_target():
    world = World(local(2026, 10, 13, 12, 0), configured=WITH_OVMS)
    friday = datetime(2026, 10, 16, 7, 0)  # naive = local time, as the panel sends it
    world.engine.start_one_shot(world.now, departure_at=friday, target_soc=100)
    shot = world.engine.one_shot
    assert shot.departure_at.astimezone(TZ).hour == 7
    assert shot.preferred_departure_soc_pct == 100
    assert shot.minimum_departure_soc_pct == 80
    with pytest.raises(ValueError):
        world.engine.start_one_shot(world.now, departure_at=datetime(2026, 11, 30, 7, 0))


def test_restart_before_the_ovms_plug_is_known_is_no_plug_in():
    from custom_components.ev_charging_pilot.core.inputs import Inp as I

    world = World(datetime(2026, 10, 17, 20, 49, tzinfo=TZ),
                  configured=WITH_OVMS | {I.OVMS_PLUG})
    # Halo locked: it reports no cable; the OVMS integration has not loaded yet.
    world.set(I.CABLE_CONNECTED, "off")
    world.run(10)
    world.set(I.OVMS_PLUG, "yes")
    world.run(10)
    assert world.engine.values[I.CABLE_CONNECTED].normalized is True
    assert "PLUGGED_IN" not in world.events
    assert "CABLE_CONNECTED" not in world.events


def test_one_off_departure_stops_at_its_own_target():
    world = World(local(2026, 10, 20, 12, 0), configured=WITH_OVMS)
    world.engine.plans = []
    world.set(Inp.OVMS_SOC, "50")
    world.tick()
    world.apply(world.engine.start_one_shot(world.now, departure_at=world.now + timedelta(hours=3),
                                            target_soc=70))
    world.tick()
    world.now = world.engine.next_window.start
    world.run(60)
    world.set(Inp.OVMS_SOC, "68")  # OVMS reports the SOC step by step
    world.run(5)
    world.set(Inp.OVMS_SOC, "70")
    world.run(60)
    assert world.engine.desired.charger_enabled is False


CLIMATE_START_AT = (2026, 10, 13, 5, 25, 30)  # 05:30 + 5 min − 10 min


def hvac_world() -> World:
    world = climate_world("allow_topup", WITH_OVMS | {Inp.OVMS_HVAC})
    world.set(Inp.OVMS_HVAC, "off")
    world.set(Inp.OVMS_HV_CYCLES, "100")
    return world


def test_climate_command_waits_for_the_halo_release():
    world = climate_world("allow_topup")
    world.now = local(*CLIMATE_START_AT)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.tick()
    assert world.commands == [CommandKind.ENABLE_CHARGER]  # Halo first, no climate yet
    world.tick()
    assert world.commands.index(CommandKind.CLIMATE_START) > \
        world.commands.index(CommandKind.ENABLE_CHARGER)


def test_climate_is_skipped_when_the_halo_does_not_confirm():
    world = climate_world("allow_topup")
    original = world.apply

    def halo_refuses(result):
        original(result)
        world.set(Inp.CHARGER_ENABLE, "off")
    world.apply = halo_refuses
    world.now = local(*CLIMATE_START_AT)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(70)
    assert CommandKind.CLIMATE_START not in world.commands
    assert "CLIMATE_SKIPPED" in world.events
    assert "start_failed" in world.notifications
    assert world.engine.climate_phase == "skipped"
    world.run(10)
    assert world.engine.desired.reason is not Reason.CLIMATE


def test_climate_gap_restarts_a_block_and_keeps_the_wallbox_until_the_planned_end():
    """Field 20.10.2026: OVMS skipped the third 5-min block – the pilot restarts it."""
    world = hvac_world()
    world.now = local(*CLIMATE_START_AT)  # 05:25:30, planned until 05:35
    world.set(Inp.OVMS_SOC, "92")
    world.set(Inp.OVMS_OUTSIDE_TEMP, "6")
    world.run(10)
    assert world.engine.climate_phase == "sent"
    world.set(Inp.OVMS_HVAC, "on")
    world.set(Inp.OVMS_HV_CYCLES, "99")  # the HV contactor closes for the climate
    world.run(120)
    assert world.engine.climate_phase == "running"
    world.set(Inp.OVMS_HVAC, "off")  # block over at 05:27:40, 7 min before the end
    world.set(Inp.OVMS_SOC, "92")
    world.run(40)
    assert "CLIMATE_RESTART" in world.events
    assert world.commands.count(CommandKind.CLIMATE_START) == 2
    assert world.states[Inp.CHARGER_ENABLE][0] == "on"  # no cut in the gap
    assert "HV_CYCLE_WITHOUT_ACTIVITY" not in world.events
    # The car stops the climate for good shortly before the end: the wallbox stays on
    # until the planned end, then the target rules again.
    world.set(Inp.OVMS_HVAC, "on")
    world.run(60)
    world.now = local(2026, 10, 13, 5, 33, 30)
    world.set(Inp.OVMS_SOC, "92")
    world.set(Inp.OVMS_HVAC, "off")
    world.run(30)
    assert "CLIMATE_ENDED" in world.events
    assert world.states[Inp.CHARGER_ENABLE][0] == "on"
    world.now = local(2026, 10, 13, 5, 35, 10)
    world.set(Inp.OVMS_SOC, "92")
    world.run(30)
    assert world.engine.desired.charger_enabled is False
    assert world.commands.count(CommandKind.CLIMATE_START) == 2


def test_climate_restarts_at_most_three_times():
    world = hvac_world()
    world.now = local(2026, 10, 13, 5, 15, 30)  # 20 min before the planned end
    world.engine.manual_climate = None
    world.set(Inp.OVMS_SOC, "92")
    world.set(Inp.OVMS_OUTSIDE_TEMP, "-5")  # 15 min → starts 05:20
    world.now = local(2026, 10, 13, 5, 20, 5)
    world.run(10)
    for _ in range(5):  # the car keeps dropping the climate after a minute
        world.set(Inp.OVMS_HVAC, "on")
        world.set(Inp.OVMS_SOC, "92")
        world.run(60)
        world.set(Inp.OVMS_HVAC, "off")
        world.run(40)
    assert world.events.count("CLIMATE_RESTART") == 3
    assert world.commands.count(CommandKind.CLIMATE_START) == 4


def test_climate_start_is_frozen_once_reached():
    world = climate_world("allow_topup")
    world.now = local(*CLIMATE_START_AT)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(10)
    world.set(Inp.OVMS_OUTSIDE_TEMP, "-5")  # would mean 15 min – must not send again
    world.run(60)
    assert world.commands.count(CommandKind.CLIMATE_START) == 1
    assert world.engine.climate_plan.duration_min == 10


def test_climate_is_not_sent_twice_after_a_restart():
    world = climate_world("allow_topup")
    world.now = local(*CLIMATE_START_AT)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(10)
    stored = world.engine.as_dict()
    fresh = climate_world("allow_topup")
    fresh.now = world.now
    fresh.engine.restore(stored)
    fresh.set(Inp.CHARGER_ENABLE, "on")
    fresh.run(30)
    assert CommandKind.CLIMATE_START not in fresh.commands
    assert fresh.engine.climate_phase == "sent"


def test_short_shelly_dropout_is_tolerated_for_three_minutes():
    """Field 18.10.2026: the Shelly dropped off the WLAN for a minute, 30 times."""
    from custom_components.ev_charging_pilot.core.health import HealthStatus

    world = World(local(2026, 10, 13, 12, 0), configured=WITH_CP)
    world.run(30)
    assert world.engine.health.status is HealthStatus.HEALTHY
    world.set(Inp.CP_RELAY, "unavailable")
    world.run(170)
    assert world.engine.health.status is HealthStatus.HEALTHY
    world.run(20)
    assert world.engine.health.status is HealthStatus.ERROR
    assert "CP_STATE_UNKNOWN" in world.engine.health.reasons
    world.set(Inp.CP_RELAY, "on")
    world.run(10)
    assert world.engine.health.status is HealthStatus.HEALTHY


def test_no_dropout_grace_right_after_a_cp_pulse_or_an_open_cp():
    from datetime import timedelta

    from custom_components.ev_charging_pilot.core.health import HealthStatus

    world = World(local(2026, 10, 13, 12, 0), configured=WITH_CP)
    world.run(30)
    world.engine.executor.last_pulse_at = world.now - timedelta(minutes=2)
    world.set(Inp.CP_RELAY, "unavailable")
    world.tick()
    assert world.engine.health.status is HealthStatus.ERROR

    world = World(local(2026, 10, 13, 12, 0), configured=WITH_CP)
    world.set(Inp.CP_RELAY, "off")
    world.run(30)
    world.set(Inp.CP_RELAY, "unavailable")
    world.tick()
    assert "CP_STATE_UNKNOWN" in world.engine.health.reasons


def full_charge_world() -> World:
    """One-off departure in 3 h with target 100 %, charging at 60 %."""
    world = World(local(2026, 10, 20, 12, 0), configured=WITH_OVMS)
    world.engine.plans = []
    world.set(Inp.OVMS_SOC, "60")
    world.set(Inp.OVMS_CHARGING, "off")
    world.tick()
    world.apply(world.engine.start_one_shot(world.now, departure_at=world.now + timedelta(hours=3),
                                            target_soc=100))
    world.tick()
    world.now = world.engine.next_window.start
    world.run(60)
    world.set(Inp.OVMS_CHARGING, "on")
    world.run(60)
    assert world.engine.executor.state is ExecState.CHARGING
    return world


def test_target_100_lets_the_car_finish_and_balance():
    """Field 19.10.2026: the display read 100 % at a real ~93 % – the pilot cut too early."""
    world = full_charge_world()
    world.set(Inp.OVMS_SOC, "100")
    world.run(600)  # the car keeps balancing at 100 %
    assert world.engine.desired.charger_enabled is True
    assert world.engine.executor.state is ExecState.CHARGING
    # The car ends the charge itself.
    world.car_charges_when_enabled = False
    world.set(Inp.OVMS_CHARGING, "off")
    world.set(Inp.OVMS_SOC, "100")  # the awake car keeps reporting its SOC
    world.run(60)
    assert world.engine.executor.state is ExecState.CHARGE_ENDED
    assert world.engine.desired.charger_enabled is True  # not before three minutes
    world.set(Inp.OVMS_SOC, "100")
    world.run(150)
    assert world.engine.desired.charger_enabled is False
    assert world.engine.desired.reason is Reason.TARGET_SOC_REACHED
    world.run(30)
    assert world.states[Inp.CHARGER_ENABLE][0] == "off"
    assert "CHARGE_INTERRUPTED" not in world.events


def test_target_100_resumed_balancing_restarts_the_wait():
    world = full_charge_world()
    world.set(Inp.OVMS_SOC, "100")
    world.car_charges_when_enabled = False
    world.run(120)
    assert world.engine.executor.state is ExecState.CHARGE_ENDED
    world.car_charges_when_enabled = True  # balancing pulls power again
    world.run(120)
    assert world.engine.desired.charger_enabled is True
    world.car_charges_when_enabled = False
    world.set(Inp.OVMS_SOC, "100")
    world.run(150)
    assert world.engine.desired.charger_enabled is True
    world.set(Inp.OVMS_SOC, "100")
    world.run(60)
    assert world.engine.desired.charger_enabled is False


def test_target_below_100_still_stops_at_the_soc():
    world = full_charge_world()
    world.engine.one_shot = replace(world.engine.one_shot, preferred_departure_soc_pct=90)
    world.set(Inp.OVMS_SOC, "88")  # OVMS reports the SOC step by step
    world.run(5)
    world.set(Inp.OVMS_SOC, "90")
    world.run(30)
    assert world.engine.desired.charger_enabled is False


def test_a_new_start_after_session_end_gets_a_new_session_id():
    """Field 19.10.2026: the climate session reused the night's session ID."""
    world = full_charge_world()
    world.engine.one_shot = replace(world.engine.one_shot, preferred_departure_soc_pct=90)
    first = world.engine.executor.session_id
    assert first
    world.set(Inp.OVMS_SOC, "88")  # OVMS reports the SOC step by step
    world.run(5)
    world.set(Inp.OVMS_SOC, "90")
    world.run(30)
    assert "SESSION_END" in world.events
    assert world.engine.executor.session_id is None


def test_heating_from_the_grid_is_no_data_conflict():
    """Field 19.10.2026: DATA_CONFLICT while the full car heated from the wallbox."""
    world = hvac_world()
    world.now = local(*CLIMATE_START_AT)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(10)
    world.set(Inp.OVMS_HVAC, "on")
    world.set(Inp.OVMS_CHARGING, "off")
    world.run(200)  # longer than the conflict grace of 180 s
    assert world.engine.desired.reason is Reason.CLIMATE
    assert "DATA_CONFLICT" not in world.events
    assert not world.engine.data_conflict


TEMPS = WITH_OVMS | {Inp.OUTSIDE_TEMP, Inp.OVMS_CABIN_TEMP}


def test_outdoor_station_wins_over_the_car_sensor():
    """Field 19.10.2026: the car said 13.1 °C, the weather station 7.4 °C."""
    world = World(local(2026, 10, 19, 20, 0), configured=TEMPS)
    world.set(Inp.OVMS_OUTSIDE_TEMP, "13.1")
    world.set(Inp.OUTSIDE_TEMP, "7.4")
    world.run(10)
    assert world.engine.outside.normalized == 7.4


def test_a_frozen_car_temperature_is_not_current():
    world = World(local(2026, 10, 19, 16, 8), configured=WITH_OVMS | {Inp.WEATHER})
    world.set(Inp.OVMS_OUTSIDE_TEMP, "13.1")
    world.set(Inp.WEATHER, "cloudy", temperature=8.5)
    world.run(10)
    assert world.engine.outside.normalized == 13.1  # just measured: the car counts
    for _ in range(40):  # the sleeping car repeats 13.1 for 40 minutes
        world.set(Inp.OVMS_OUTSIDE_TEMP, "13.1")
        world.set(Inp.WEATHER, "cloudy", temperature=8.5)
        world.run(60)
    assert world.engine.outside.normalized == 8.5


def test_last_change_survives_a_restart():
    """HA resets last_updated on restart – the cabin value must keep its real age."""
    start = local(2026, 10, 19, 15, 36)
    world = World(start, configured=TEMPS)
    world.set(Inp.OVMS_CABIN_TEMP, "21")
    world.run(10)
    assert world.engine.cabin_changed_at == start
    stored = world.engine.as_dict()
    later = World(local(2026, 10, 19, 20, 39, 40), configured=TEMPS)
    later.set(Inp.OVMS_CABIN_TEMP, "21")  # restart: "changed" now, same value
    later.engine.restore(stored)
    later.run(10)
    assert later.engine.cabin_changed_at == start


def test_wallbox_stays_on_for_the_climate_although_the_full_car_draws_nothing():
    """Field 20.10.2026: 60 s without charging power → TOPUP_SKIPPED, wallbox off at
    05:18:06; the HVAC started at 05:18:12 and heated from the battery."""
    world = hvac_world()
    world.car_charges_when_enabled = False  # full battery: no charging power
    world.now = local(*CLIMATE_START_AT)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(70)
    assert world.states[Inp.CHARGER_ENABLE][0] == "on"
    world.set(Inp.OVMS_HVAC, "on")
    world.run(240)
    assert world.states[Inp.CHARGER_ENABLE][0] == "on"
    assert "TOPUP_SKIPPED" not in world.events
    assert "CHARGE_INTERRUPTED" not in world.events


def test_heater_cycling_during_the_climate_is_no_interruption():
    world = hvac_world()
    world.now = local(*CLIMATE_START_AT)
    world.set(Inp.OVMS_SOC, world.states[Inp.OVMS_SOC][0])  # keep the SOC fresh
    world.set(Inp.OVMS_OUTSIDE_TEMP, world.states[Inp.OVMS_OUTSIDE_TEMP][0])
    world.run(10)
    world.set(Inp.OVMS_HVAC, "on")
    world.run(60)
    world.car_charges_when_enabled = False  # heater pauses for four minutes
    world.run(240)
    assert "CHARGE_INTERRUPTED" not in world.events
    assert world.states[Inp.CHARGER_ENABLE][0] == "on"


def test_pause_at_60_keeps_the_wallbox_past_the_window_and_finishes_at_90():
    """Frank's case (20.10.2026): summer, battery too warm at 60 % of a 90 % target."""
    world = World(local(2026, 10, 20, 12, 0), configured=WITH_OVMS)
    world.engine.plans = []
    world.set(Inp.OVMS_SOC, "55")
    world.set(Inp.OVMS_CHARGING, "off")
    world.tick()
    world.apply(world.engine.start_one_shot(
        world.now, departure_at=world.now + timedelta(minutes=50), target_soc=90))
    world.tick()
    departure = world.engine.next_window.departure
    world.now = max(world.now, world.engine.next_window.start)
    world.run(60)
    world.set(Inp.OVMS_CHARGING, "on")
    world.run(120)
    assert world.engine.executor.state is ExecState.CHARGING
    # The battery gets too warm: the car stops drawing power at 60 %.
    world.car_charges_when_enabled = False
    while world.now < departure + timedelta(minutes=20):  # well past the departure
        world.set(Inp.OVMS_SOC, "60")
        world.set(Inp.OVMS_CHARGING, "off")
        world.run(60)
    assert "CHARGE_PAUSED" in world.events and "PAUSE_HOLD" in world.events
    assert world.states[Inp.CHARGER_ENABLE][0] == "on"  # held although the window is over
    assert world.notifications.count("start_failed") == 1  # one push about the pause
    # Cooled down: the car charges again and is stopped at its target.
    world.car_charges_when_enabled = True
    world.set(Inp.OVMS_CHARGING, "on")
    world.run(120)
    assert "PAUSE_RESUMED" in world.events
    world.set(Inp.OVMS_SOC, "90")
    world.run(300)
    assert world.states[Inp.CHARGER_ENABLE][0] == "off"
    assert "CHARGE_ENDED" not in world.events


def test_target_100_with_a_pause_at_60_is_not_full():
    world = full_charge_world()
    world.set(Inp.OVMS_SOC, "60")
    world.car_charges_when_enabled = False
    for _ in range(10):
        world.set(Inp.OVMS_SOC, "60")
        world.run(60)
    assert world.engine.executor.state is ExecState.PAUSED
    assert world.engine.desired.charger_enabled is True


PROBE = WITH_OVMS | {Inp.OVMS_PLUG, Inp.OVMS_LOCATION, Inp.OVMS_LOCKED}


def _parked_at_home(start):
    """Field 27.10.2026: home 16:51, asleep 16:56, locked 17:06 – plugged in while asleep,
    the car reports "not plugged in" and the disabled Halo sees no cable."""
    world = World(start, configured=PROBE)
    for key, state in ((Inp.CABLE_CONNECTED, "off"), (Inp.CHARGER_STATUS, "Unavailable"),
                       (Inp.OVMS_PLUG, "no"), (Inp.OVMS_LOCATION, "home"),
                       (Inp.OVMS_LOCKED, "unlocked"), (Inp.OVMS_VEHICLE_ON, "off"),
                       (Inp.OVMS_SOC, "54"), (Inp.OVMS_CHARGING, "off")):
        world.set(key, state)
    world.run(30)
    assert world.engine.executor.state is ExecState.DISCONNECTED
    return world


def test_plug_probe_after_locking_at_home_finds_the_sleeping_car():
    world = _parked_at_home(local(2026, 10, 27, 17, 5))
    world.set(Inp.OVMS_LOCKED, "locked")
    world.run(9 * 60)
    assert CommandKind.ENABLE_CHARGER not in world.commands
    world.run(90)
    assert world.commands == [CommandKind.ENABLE_CHARGER]
    assert "PLUG_PROBE_START" in world.events
    # The released Halo wakes the plugged car: it reports its plug.
    world.set(Inp.OVMS_PLUG, "yes")
    world.set(Inp.CABLE_CONNECTED, "on")
    world.run(30)
    assert "CABLE_CONNECTED" in world.events and "PLUGGED_IN" in world.events
    assert world.engine.executor.state is not ExecState.DISCONNECTED
    # no charge window: off at once, not after the switch pause (08.12.2026)
    assert world.commands[-1] is CommandKind.DISABLE_CHARGER
    world.run(300)
    assert world.commands[-1] is CommandKind.DISABLE_CHARGER
    assert "PLUG_PROBE_EMPTY" not in world.events


def test_ocpp_preparing_during_probe_is_no_cable():
    """16.11.2026: an OCPP wallbox released without a car waits in "Preparing" for its
    connection timeout (60 s) – that must not count as a plugged cable."""
    world = _parked_at_home(local(2026, 10, 27, 17, 5))
    world.set(Inp.OVMS_LOCKED, "locked")
    world.run(11 * 60)
    assert world.commands == [CommandKind.ENABLE_CHARGER]
    world.set(Inp.CHARGER_STATUS, "Preparing")
    world.set(Inp.CABLE_CONNECTED, "Preparing")
    world.run(60)
    assert "PLUGGED_IN" not in world.events and "CABLE_CONNECTED" not in world.events
    assert world.engine.executor.state is ExecState.DISCONNECTED
    # A real car answers at once with SuspendedEV/Charging.
    world.set(Inp.CHARGER_STATUS, "SuspendedEV")
    world.set(Inp.CABLE_CONNECTED, "SuspendedEV")
    world.run(30)
    assert "CABLE_CONNECTED" in world.events


def test_plug_probe_without_car_switches_off_and_runs_once_per_lock():
    world = _parked_at_home(local(2026, 10, 27, 17, 5))
    world.set(Inp.OVMS_LOCKED, "locked")
    world.run(11 * 60)
    assert world.commands == [CommandKind.ENABLE_CHARGER]
    world.run(3 * 60)
    assert world.commands == [CommandKind.ENABLE_CHARGER, CommandKind.DISABLE_CHARGER]
    assert "PLUG_PROBE_EMPTY" in world.events
    world.run(30 * 60)
    assert world.commands.count(CommandKind.ENABLE_CHARGER) == 1
    # Unlocked and locked again: a new chance (something may have been plugged in).
    world.set(Inp.OVMS_LOCKED, "unlocked")
    world.run(60)
    world.set(Inp.OVMS_LOCKED, "locked")
    world.run(11 * 60)
    assert world.commands.count(CommandKind.ENABLE_CHARGER) == 2


def test_no_plug_probe_away_from_home_or_while_driving():
    world = _parked_at_home(local(2026, 10, 27, 12, 0))
    world.set(Inp.OVMS_LOCATION, "not_home")
    world.set(Inp.OVMS_LOCKED, "locked")
    world.run(20 * 60)
    world.set(Inp.OVMS_LOCATION, "home")
    world.set(Inp.OVMS_VEHICLE_ON, "on")
    world.run(20 * 60)
    assert CommandKind.ENABLE_CHARGER not in world.commands


def test_fallback_releases_the_wallbox_before_departure_without_a_cable():
    """Frank 28.10.2026: a planned charge releases the wallbox at the latest two hours
    before the departure, plugged in or not – and switches it off at the departure."""
    world = _parked_at_home(local(2026, 10, 13, 0, 0))   # Tuesday plan, never locked
    window = world.engine.next_window
    assert window.start < window.departure - timedelta(hours=2)
    # Window start: the short plug probe finds nothing and switches off again.
    world.now = window.start - timedelta(seconds=30)
    world.run(5 * 60)
    assert world.commands == [CommandKind.ENABLE_CHARGER, CommandKind.DISABLE_CHARGER]
    # Two hours before the departure: released and held.
    world.now = window.departure - timedelta(hours=2, minutes=1)
    world.run(30)
    assert len(world.commands) == 2
    world.run(60)
    assert world.commands[-1] is CommandKind.ENABLE_CHARGER
    assert "FALLBACK_ENABLE" in world.events
    from custom_components.ev_charging_pilot.core.summary import summary
    assert summary(world.engine, world.now, True)["headline"] == "Wallbox zur Sicherheit frei"
    world.run(30 * 60)
    assert world.commands.count(CommandKind.DISABLE_CHARGER) == 1   # held
    world.now = window.departure - timedelta(seconds=30)
    world.run(5 * 60)
    assert world.commands[-1] is CommandKind.DISABLE_CHARGER
    assert world.commands.count(CommandKind.ENABLE_CHARGER) == 2


def test_fallback_finds_the_car_and_charges_normally():
    world = _parked_at_home(local(2026, 10, 13, 0, 0))
    world.now = world.engine.next_window.departure - timedelta(hours=2)
    world.run(60)
    assert world.states[Inp.CHARGER_ENABLE][0] == "on"
    world.set(Inp.OVMS_PLUG, "yes")          # the released Halo woke the car
    world.set(Inp.CABLE_CONNECTED, "on")
    world.set(Inp.OVMS_CHARGING, "on")
    world.run(180)
    assert world.engine.executor.state is ExecState.CHARGING
    assert "CHARGE_STABLE" in world.events


def test_no_fallback_when_the_car_is_away_or_the_automation_is_off():
    world = _parked_at_home(local(2026, 10, 13, 0, 0))
    world.set(Inp.OVMS_LOCATION, "not_home")
    world.now = world.engine.next_window.departure - timedelta(hours=1)
    world.run(5 * 60)
    assert CommandKind.ENABLE_CHARGER not in world.commands
    world.set(Inp.OVMS_LOCATION, "home")
    world.apply(world.engine.set_automation(world.now, False))
    world.run(5 * 60)
    assert CommandKind.ENABLE_CHARGER not in world.commands


def test_plug_probe_survives_a_restart():
    world = _parked_at_home(local(2026, 10, 27, 17, 5))
    world.set(Inp.OVMS_LOCKED, "locked")
    world.run(11 * 60)
    data = world.engine.as_dict()
    fresh = World(world.now, configured=PROBE)
    fresh.states, fresh.updated, fresh.reported = world.states, world.updated, world.reported
    fresh.engine.restore(data)
    fresh.run(4 * 60)
    assert fresh.commands == [CommandKind.DISABLE_CHARGER]   # the probe ends, no new one
    assert "PLUG_PROBE_EMPTY" in fresh.events


def test_stop_ends_only_the_manual_charge_and_the_night_plan_still_charges():
    """Field 27./28.10.2026: "Laden stoppen" after a short manual charge at 17:57 stayed
    active until unplugged – the night window 03:28 never started, the status showed
    the plan."""
    world = World(local(2026, 10, 12, 17, 55))   # Monday evening, plan Tue 03:00
    world.engine.charge_now(world.now)
    world.run(90)
    assert world.engine.executor.state is ExecState.CHARGING
    world.apply(world.engine.stop_charging(world.now))
    assert world.engine.override is None
    world.run(300)
    assert world.commands[-1] is CommandKind.DISABLE_CHARGER
    assert "OVERRIDE_CLEARED" in world.events
    # Hours later, still plugged in: the night plan charges as usual.
    world.now = local(2026, 10, 13, 2, 59)
    world.run(180)
    assert world.commands[-1] is CommandKind.ENABLE_CHARGER
    assert world.engine.executor.state is ExecState.CHARGING


def test_stop_without_manual_charge_changes_nothing():
    world = World(local(2026, 10, 12, 18, 0))
    world.run(30)
    with pytest.raises(ValueError, match="keine manuelle Ladung"):
        world.engine.stop_charging(world.now)
    with pytest.raises(ValueError):
        world.engine.set_override(world.now, OverrideMode.STOP)
    assert world.engine.override is None


def test_a_stored_lasting_stop_is_dropped_on_restore():
    world = World(local(2026, 10, 12, 18, 0))
    data = world.engine.as_dict()
    data["override"] = {"mode": "stop", "started_at": "2026-10-27T16:57:45+00:00",
                        "expires_at": None, "target_soc": None, "source": "override"}
    world.engine.restore(data)
    assert world.engine.override is None


# --- stale OVMS location (field 15.11.2026) ---------------------------------------

GPS = WITH_OVMS | {Inp.OVMS_PLUG, Inp.OVMS_LOCATION, Inp.OVMS_ODOMETER}
AWAY = {"latitude": 53.658459, "longitude": 10.027832}


def gps_world() -> World:
    world = World(local(2026, 11, 7, 16, 0), configured=GPS)
    world.set(Inp.CABLE_CONNECTED, "off")
    world.set(Inp.OVMS_PLUG, "no")
    world.set(Inp.OVMS_LOCATION, "not_home", **AWAY)
    world.set(Inp.OVMS_ODOMETER, "9955.0", unit_of_measurement="km")
    world.run(10)
    return world


def test_plug_away_from_home_is_no_home_cable():
    world = gps_world()
    world.set(Inp.OVMS_PLUG, "yes")
    world.run(10)
    assert world.engine.values[Inp.CABLE_CONNECTED].normalized is False
    assert not world.engine.location_stale


def test_location_goes_stale_when_the_car_drives_on_without_gps():
    """OVMS kept the position of the last fix; the car drove 14 km home and was plugged
    in – the pilot showed "nicht eingesteckt" for a week."""
    world = gps_world()
    world.set(Inp.OVMS_ODOMETER, "9969.18", unit_of_measurement="km")
    world.set(Inp.OVMS_PLUG, "yes")
    world.run(10)
    assert world.engine.location_stale
    assert world.engine.values[Inp.CABLE_CONNECTED].normalized is True
    assert world.events.count("LOCATION_STALE") == 1
    # a new fix makes the location count again
    world.set(Inp.OVMS_LOCATION, "not_home", latitude=53.7, longitude=10.1)
    world.run(10)
    assert not world.engine.location_stale
    assert world.engine.values[Inp.CABLE_CONNECTED].normalized is False


def test_location_fix_survives_a_restart_and_takes_the_recorder_odometer():
    world = gps_world()
    restarted = World(world.now, configured=GPS)
    restarted.states, restarted.updated = dict(world.states), dict(world.updated)
    restarted.reported = dict(world.reported)
    restarted.engine.restore(world.engine.as_dict())
    restarted.set(Inp.OVMS_ODOMETER, "9969.18", unit_of_measurement="km")
    restarted.run(10)
    assert restarted.engine.location_stale

    # First run of this release: the fix is first seen with today's odometer.
    fresh = World(local(2026, 11, 15, 12, 0), configured=GPS)
    fresh.set(Inp.CABLE_CONNECTED, "off")
    fresh.set(Inp.OVMS_PLUG, "yes")
    fresh.set(Inp.OVMS_LOCATION, "not_home", **AWAY)
    fresh.set(Inp.OVMS_ODOMETER, "9969.18", unit_of_measurement="km")
    fresh.run(10)
    key = fresh.engine.location_fix_unseeded
    assert key == "53.658459,10.027832" and not fresh.engine.location_stale
    fresh.engine.seed_location_fix(key, 9955.0)
    fresh.run(10)
    assert fresh.engine.location_fix_unseeded is None
    assert fresh.engine.location_stale
    assert fresh.engine.values[Inp.CABLE_CONNECTED].normalized is True


def test_restart_while_unplugged_reports_no_unplugging():
    world = World(local(2026, 11, 14, 17, 0), configured=WITH_OVMS | {Inp.OVMS_PLUG})
    world.set(Inp.CABLE_CONNECTED, "off")
    world.set(Inp.OVMS_PLUG, "no")
    world.run(10)
    assert world.engine.executor.state is ExecState.DISCONNECTED
    restarted = World(world.now, configured=WITH_OVMS | {Inp.OVMS_PLUG})
    restarted.states, restarted.updated = dict(world.states), dict(world.updated)
    restarted.reported = dict(world.reported)
    del restarted.states[Inp.OVMS_PLUG]  # OVMS loads later than the pilot
    restarted.engine.restore(world.engine.as_dict())
    restarted.run(10)
    restarted.set(Inp.OVMS_PLUG, "no")
    restarted.run(10)
    assert restarted.engine.executor.state is ExecState.DISCONNECTED
    assert "CABLE_DISCONNECTED" not in restarted.events
    # a real unplugging after a restart while plugged in is still reported
    restarted.set(Inp.OVMS_PLUG, "yes")
    restarted.run(10)
    restarted.set(Inp.OVMS_PLUG, "no")
    restarted.run(10)
    assert restarted.events.count("CABLE_DISCONNECTED") == 1


def test_plug_probe_also_runs_with_a_stale_location():
    """GPS down for a week: without the probe a car plugged in asleep stays unseen."""
    world = World(local(2026, 11, 16, 17, 5), configured=PROBE | {Inp.OVMS_ODOMETER})
    for key, state in ((Inp.CABLE_CONNECTED, "off"), (Inp.CHARGER_STATUS, "Unavailable"),
                       (Inp.OVMS_PLUG, "no"), (Inp.OVMS_LOCKED, "unlocked"),
                       (Inp.OVMS_VEHICLE_ON, "off"), (Inp.OVMS_SOC, "54"),
                       (Inp.OVMS_CHARGING, "off")):
        world.set(key, state)
    world.set(Inp.OVMS_LOCATION, "not_home", **AWAY)
    world.set(Inp.OVMS_ODOMETER, "9955.0", unit_of_measurement="km")
    world.run(30)
    world.set(Inp.OVMS_LOCKED, "locked")
    world.run(11 * 60)
    assert CommandKind.ENABLE_CHARGER not in world.commands  # really elsewhere: no probe
    world.set(Inp.OVMS_LOCKED, "unlocked")
    world.set(Inp.OVMS_ODOMETER, "9969.0", unit_of_measurement="km")  # drove on without GPS
    world.run(30)
    world.set(Inp.OVMS_LOCKED, "locked")
    world.run(11 * 60)
    assert "PLUG_PROBE_START" in world.events


# --- Wallbox-Leistung beweist Laden zuhause (22.11.2026) ---------------------------


def test_wallbox_power_beats_a_frozen_away_location():
    """Tracker stuck 16 km away, car charging at the home wallbox: no DATA_CONFLICT, the
    location counts as home."""
    world = gps_world()
    world.set(Inp.CABLE_CONNECTED, "on")
    world.set(Inp.OVMS_CHARGING, "off")
    world.engine.set_override(world.now, OverrideMode.UNTIL_UNPLUGGED)
    world.run(200)
    assert world.engine.values[Inp.CHARGE_POWER].normalized > 1000
    assert world.engine.values[Inp.OVMS_LOCATION].normalized is True
    assert "DATA_CONFLICT" not in world.events
    assert not world.engine.data_conflict


def test_home_location_stays_main_criterion():
    """With a confirmed home location a contradiction is still reported."""
    world = gps_world()
    world.set(Inp.OVMS_LOCATION, "home", latitude=53.65683, longitude=9.78112)
    world.set(Inp.CABLE_CONNECTED, "on")
    world.set(Inp.OVMS_CHARGING, "off")
    world.engine.set_override(world.now, OverrideMode.UNTIL_UNPLUGGED)
    world.run(200)
    assert world.engine.data_conflict
