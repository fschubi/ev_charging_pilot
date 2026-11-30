"""Replay service, notification actions, push delivery."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.ev_charging_pilot.const import ACTION_TONIGHT, CONF_NOTIFY_SERVICE, DOMAIN
from custom_components.ev_charging_pilot.core.inputs import Inp, RawState
from custom_components.ev_charging_pilot.core.replay import ReplayDataset

from .conftest import CABLE


async def _setup(hass, entry):
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _dataset() -> dict:
    start = datetime(2026, 10, 13, 2, 50, tzinfo=dt_util.UTC)
    on, off = start + timedelta(minutes=10), start + timedelta(hours=2)
    states = {
        Inp.CHARGER_ENABLE: [RawState("off", start), RawState("on", on), RawState("off", off)],
        Inp.CABLE_CONNECTED: [RawState("on", start)],
        Inp.CHARGE_POWER: [RawState("0", start), RawState("2300", on + timedelta(seconds=40)),
                           RawState("0", off)],
        Inp.TOTAL_ENERGY: [RawState("100", start)],
    }
    return ReplayDataset("test", "UTC", start, off + timedelta(minutes=5), states,
                         plans=[{"id": "p", "weekdays": ["tue"], "mode": "fixed_start",
                                 "charge_start_time": "03:00", "departure_time": "04:50"}],
                         ).as_dict()


async def test_start_replay_with_inline_dataset(hass, entry, halo):
    calls = async_mock_service(hass, "homeassistant", "turn_on")
    await _setup(hass, entry)
    result = await hass.services.async_call(
        DOMAIN, "start_replay", {"dataset": _dataset(), "tick_s": 10}, blocking=True,
        return_response=True)
    assert result["agreement"] == 1.0
    assert calls == []  # replay never touches hardware
    assert entry.runtime_data.last_replay["name"] == "test"


async def test_plug_in_sends_actionable_push_and_action_sets_one_shot(hass, entry, halo):
    entry = MockConfigEntry(domain=DOMAIN, version=2, options={"mode": "dry_run"},
                            data={**entry.data, CONF_NOTIFY_SERVICE: "notify.mobile_app_phone"})
    pushes = async_mock_service(hass, "notify", "mobile_app_phone")
    await _setup(hass, entry)
    hass.states.async_set(CABLE, "off")
    await hass.async_block_till_done()
    hass.states.async_set(CABLE, "on")
    await hass.async_block_till_done()
    actionable = [p for p in pushes if "actions" in p.data.get("data", {})]
    if entry.runtime_data.engine.active_window is None:
        assert actionable, pushes
    hass.bus.async_fire("mobile_app_notification_action", {"action": ACTION_TONIGHT})
    await hass.async_block_till_done()
    assert entry.runtime_data.engine.one_shot is not None


async def test_set_plans_service_and_validation(hass, entry, halo):
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "set_plans", {"plans": [
        {"id": "a", "weekdays": ["mon"], "departure_time": "07:00"},
        {"id": "b", "weekdays": ["sat"], "departure_time": "10:00", "climate": "off"},
    ]}, blocking=True)
    assert [p.id for p in entry.runtime_data.engine.plans] == ["a", "b"]
    await hass.services.async_call(
        DOMAIN, "set_override", {"mode": "duration", "duration_min": 30}, blocking=True)
    assert entry.runtime_data.engine.override.expires_at is not None
    await hass.services.async_call(DOMAIN, "start_climate", {"minutes": "5"}, blocking=True)
    assert entry.runtime_data.engine.manual_climate.duration_min == 5


async def test_system_check_switches_nothing_and_can_send_a_test_push(hass, entry, halo,
                                                                      hass_ws_client):
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=2,
                            options={"mode": "live"},
                            data={**entry.data, CONF_NOTIFY_SERVICE: "notify.mobile_app_phone"})
    pushes = async_mock_service(hass, "notify", "mobile_app_phone")
    switched = async_mock_service(hass, "homeassistant", "turn_on")
    await _setup(hass, entry)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": f"{DOMAIN}/run_system_check",
                            "send_test_push": True})
    msg = await client.receive_json()
    assert msg["success"], msg
    steps = {r["step"]: r for r in msg["result"]["results"]}
    assert steps["charger"]["status"] == "ok"
    assert steps["push"]["status"] == "ok"
    assert steps["mode"]["status"] == "ok"
    assert switched == []
    assert any(p.data["title"].endswith("Testnachricht") for p in pushes)
    assert any(e["code"] == "SYSTEM_CHECK" for e in entry.runtime_data.events)


async def test_weekly_summary_is_pushed(hass, entry, halo):
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=2,
                            options={"mode": "dry_run"},
                            data={**entry.data, CONF_NOTIFY_SERVICE: "notify.mobile_app_phone"})
    pushes = async_mock_service(hass, "notify", "mobile_app_phone")
    await _setup(hass, entry)
    text = await entry.runtime_data.async_weekly_summary(dt_util.utcnow())
    await hass.async_block_till_done()
    assert "kWh zu Hause" in text
    assert any("Wochenrückblick" in p.data["title"] for p in pushes)


async def test_one_off_departure_service(hass, entry, halo):
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "start_one_shot", {
        "departure_at": "2026-10-16 07:00:00", "target_soc": 100}, blocking=True)
    shot = entry.runtime_data.engine.one_shot
    assert shot is not None and shot.preferred_departure_soc_pct == 100


async def test_charge_test_service(hass, entry, halo):
    await _setup(hass, entry)
    # Dry run: the test would switch for real, so it is refused.
    with pytest.raises(ServiceValidationError, match="Live-Modus"):
        await hass.services.async_call(DOMAIN, "charge_test", {}, blocking=True)
    switch_on = async_mock_service(hass, "homeassistant", "turn_on")
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.ev_pilot_dry_run"}, blocking=True)
    await hass.async_block_till_done()
    await hass.services.async_call(DOMAIN, "charge_test", {}, blocking=True)
    await hass.async_block_till_done()
    assert entry.runtime_data.engine.charge_test.running
    assert switch_on


async def test_price_typed_into_the_push_completes_the_external_charge(hass, entry, halo):
    from custom_components.ev_charging_pilot.const import ACTION_EXT_PRICE
    from custom_components.ev_charging_pilot.core.statistics import ExternalCharge
    from custom_components.ev_charging_pilot.notifications import _actions

    buttons = _actions("ext_price:auto-202610171200", (0.39, 0.49))
    assert [b["title"] for b in buttons] == ["0,39 €/kWh", "0,49 €/kWh"]
    assert buttons[1]["action"] == f"{ACTION_EXT_PRICE}|auto-202610171200|0.49"

    await _setup(hass, entry)
    center = entry.runtime_data
    center.monitor.add_external(ExternalCharge(
        "auto-202610171200", dt_util.now().date(), "public", 10.0, price_eur_kwh=0.59,
        detected=True, quality="ESTIMATED"))
    # Quick-pick button in the push – only a button that was offered counts.
    hass.bus.async_fire("mobile_app_notification_action", {
        "action": f"{ACTION_EXT_PRICE}|auto-202610171200|0.49"})
    await hass.async_block_till_done()
    assert center.monitor.data.external[0].price_eur_kwh == 0.59
    from custom_components.ev_charging_pilot.core.engine import Notification

    async_mock_service(hass, "notify", "mobile_app_phone")
    center.notifier.price_buttons = (0.39, 0.49)
    await center.notifier.async_send(
        Notification("external", "normal", "Fremdladung", "Preis?",
                     actions=("ext_price:auto-202610171200",)), "notify.mobile_app_phone")
    hass.bus.async_fire("mobile_app_notification_action", {
        "action": f"{ACTION_EXT_PRICE}|auto-202610171200|0.49"})
    await hass.async_block_till_done()
    charge = center.monitor.data.external[0]
    assert charge.price_eur_kwh == 0.49
    assert charge.total_cost == 4.9
    assert any(e["code"] == "EXTERNAL_PRICE_SET" for e in center.events)
    # Typed in the panel dialog (numeric keypad).
    await hass.services.async_call(DOMAIN, "set_external_price",
                                   {"id": "auto-202610171200", "price": "0,55"}, blocking=True)
    assert center.monitor.data.external[0].price_eur_kwh == 0.55
    with pytest.raises(ServiceValidationError, match="nicht erkannt"):
        await hass.services.async_call(DOMAIN, "set_external_price",
                                       {"id": "auto-202610171200", "price": "abc"},
                                       blocking=True)
    assert center.monitor.data.external[0].price_eur_kwh == 0.55


async def test_price_push_test_round_trip(hass, entry, halo):
    from custom_components.ev_charging_pilot.const import ACTION_EXT_PRICE

    with pytest.raises(ServiceValidationError, match="Push-Ziel"):
        await _setup(hass, entry)
        await hass.services.async_call(DOMAIN, "test_price_push", {}, blocking=True)
    await hass.config_entries.async_unload(entry.entry_id)

    entry = MockConfigEntry(domain=DOMAIN, version=2, options={"mode": "dry_run"},
                            data={**entry.data, CONF_NOTIFY_SERVICE: "notify.mobile_app_phone"})
    pushes = async_mock_service(hass, "notify", "mobile_app_phone")
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "test_price_push", {}, blocking=True)
    await hass.async_block_till_done()
    center = entry.runtime_data
    push = pushes[-1].data["data"]
    test_id = center.price_push_test["id"]
    assert push["url"] == f"/ev-pilot?external_price={test_id}"
    assert [a["action"] for a in push["actions"]] == [
        f"{ACTION_EXT_PRICE}|{test_id}|{p}" for p in (0.39, 0.49, 0.59, 0.69)]
    hass.bus.async_fire("mobile_app_notification_action", {"action": push["actions"][1]["action"]})
    await hass.async_block_till_done()
    assert center.price_push_test["price_eur_kwh"] == 0.49
    # The panel dialog answers the test the same way.
    await hass.services.async_call(DOMAIN, "set_external_price",
                                   {"id": test_id, "price": "0,52"}, blocking=True)
    assert center.price_push_test["price_eur_kwh"] == 0.52
    assert center.monitor.data.external == []


async def test_admin_only_services_refuse_normal_users(hass, entry, halo, hass_read_only_user):
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    await _setup(hass, entry)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, "send_report_mail", {}, blocking=True,
                                       context=Context(user_id=hass_read_only_user.id))
    # Everyday services stay open for everyone.
    await hass.services.async_call(DOMAIN, "cancel_one_shot", {}, blocking=True,
                                   context=Context(user_id=hass_read_only_user.id))


async def test_mail_addresses_are_hidden_from_non_admins(hass, entry, halo, hass_ws_client,
                                                         hass_read_only_access_token):
    entry = MockConfigEntry(domain=DOMAIN, version=2, data=dict(entry.data),
                            options={"mode": "dry_run", "mail_to_1": "melanie@example.org",
                                     "mail_password": "geheim"})
    await _setup(hass, entry)
    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json({"id": 1, "type": f"{DOMAIN}/get_settings"})
    values = (await client.receive_json())["result"]["values"]
    assert values["mail_to_1"] == "•••"
    assert values["mail_password"] == ""


async def test_session_list_and_detail(hass, entry, halo, hass_ws_client):
    from custom_components.ev_charging_pilot.core.sessions import ChargeSession

    await _setup(hass, entry)
    center = entry.runtime_data
    start = dt_util.utcnow() - timedelta(hours=1)
    center.monitor.add_session(ChargeSession(
        session_id="s1", started_at=start, ended_at=start + timedelta(minutes=3),
        reason="schedule", grid_energy_kwh=0.4,
        trace=[[0, 9000, 8500, 80.0], [60, 9100, 8600, 80.5], [120, 9050, None, 81.0]]))
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": f"{DOMAIN}/get_sessions"})
    msg = await client.receive_json()
    assert msg["success"], msg
    assert "trace" not in msg["result"]["items"][0]  # the curve only comes with the detail
    await client.send_json({"id": 2, "type": f"{DOMAIN}/get_session_detail", "session_id": "s1"})
    msg = await client.receive_json()
    assert msg["success"], msg
    assert msg["result"]["trace_source"] == "session"
    assert len(msg["result"]["trace"]) == 3
    assert isinstance(msg["result"]["events"], list)
    await client.send_json({"id": 3, "type": f"{DOMAIN}/get_session_detail", "session_id": "nope"})
    msg = await client.receive_json()
    assert not msg["success"] and msg["error"]["code"] == "not_found"


async def test_trip_list_and_detail(hass, entry, halo, hass_ws_client):
    from custom_components.ev_charging_pilot.core.trips import Trip

    await _setup(hass, entry)
    center = entry.runtime_data
    start = dt_util.utcnow() - timedelta(hours=1)
    center.monitor.add_trip(Trip(
        trip_id="t1", started_at=start, ended_at=start + timedelta(minutes=18),
        odometer_start_km=9118.43, odometer_end_km=9132.83, distance_km=14.4,
        duration_min=17.6, average_speed_kmh=49.1, vehicle_energy_used_kwh=3.03,
        recovered_energy_kwh=0.11, auxiliary_energy_kwh=0.2, consumption_kwh_100km=20.24,
        outside_temp_avg_c=12.5, season="autumn", soc_start_pct=76, soc_end_pct=60,
        trace=[[0, 0.0, 0, 76.0], [15, 60.0, -21000, 75.5]]))
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": f"{DOMAIN}/get_trips"})
    msg = await client.receive_json()
    assert msg["success"] and "trace" not in msg["result"]["items"][0]
    await client.send_json({"id": 2, "type": f"{DOMAIN}/get_journeys"})
    msg = await client.receive_json()
    journey = msg["result"]["items"][0]
    assert msg["success"] and journey["distance_km"] == 14.4
    assert [leg["trip_id"] for leg in journey["legs"]] == ["t1"]
    assert "trace" not in journey["legs"][0]
    await client.send_json({"id": 3, "type": f"{DOMAIN}/get_trip_detail", "trip_id": "t1"})
    msg = await client.receive_json()
    assert msg["success"], msg
    detail = msg["result"]
    assert detail["trace_source"] == "trip" and len(detail["trace"]) == 2
    # 2.92 kWh net / 0.88 charge efficiency at the configured home price.
    assert detail["grid_energy_kwh"] == round(2.92 / 0.88, 3)
    assert detail["cost_eur"] == round(2.92 / 0.88 * detail["home_price_eur_kwh"], 2)
    await client.send_json({"id": 4, "type": f"{DOMAIN}/get_trip_detail", "trip_id": "x"})
    msg = await client.receive_json()
    assert not msg["success"] and msg["error"]["code"] == "not_found"


async def test_temperature_history(hass, entry, halo, hass_ws_client):
    await _setup(hass, entry)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": f"{DOMAIN}/get_temperature_history", "hours": 6})
    msg = await client.receive_json()
    assert msg["success"], msg
    # No recorder and no OVMS mapped in this test: an empty curve, never an error.
    assert msg["result"]["step_s"] == 60 and msg["result"]["points"] == []


async def test_delete_trip_service(hass, entry, halo):
    from custom_components.ev_charging_pilot.core.trips import Trip

    await _setup(hass, entry)
    center = entry.runtime_data
    start = dt_util.utcnow() - timedelta(days=2)
    center.monitor.add_trip(Trip(
        trip_id="t-short", started_at=start, ended_at=start + timedelta(minutes=3),
        odometer_start_km=9103.07, odometer_end_km=9103.13, distance_km=0.06, duration_min=3.4,
        average_speed_kmh=None, vehicle_energy_used_kwh=0.083, recovered_energy_kwh=0.0,
        auxiliary_energy_kwh=0.0, consumption_kwh_100km=None, outside_temp_avg_c=13.0,
        season="autumn", soc_start_pct=69, soc_end_pct=69))
    await hass.services.async_call(DOMAIN, "delete_trip", {"id": "t-short"}, blocking=True)
    assert center.monitor.data.trips == []
    with pytest.raises(ServiceValidationError, match="nicht gefunden"):
        await hass.services.async_call(DOMAIN, "delete_trip", {"id": "t-short"}, blocking=True)
