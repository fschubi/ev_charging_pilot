"""Legs grouped into journeys like the car's "ab Start" (stop of at most 4 h)."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.ev_charging_pilot.core.journeys import group_trips, journey_summary
from custom_components.ev_charging_pilot.core.settings import (
    OPT_JOURNEY_STOP_H,
    Settings,
)
from custom_components.ev_charging_pilot.core.trips import Trip

TZ = ZoneInfo("Europe/Berlin")
FOUR_HOURS = timedelta(hours=4)


def leg(start: str, minutes: float, km: float | None, *, prefix="t", used=None, recd=None,
        soc=(None, None), temp=None, range_km=(None, None), style=None, quality="GOOD"):
    began = datetime.fromisoformat(f"2026-11-{start}").replace(tzinfo=TZ)
    return Trip(
        trip_id=f"{prefix}-{began:%d-%H%M}", started_at=began,
        ended_at=began + timedelta(minutes=minutes), odometer_start_km=None,
        odometer_end_km=None, distance_km=km, duration_min=minutes, average_speed_kmh=None,
        vehicle_energy_used_kwh=used, recovered_energy_kwh=recd, auxiliary_energy_kwh=None,
        consumption_kwh_100km=None, outside_temp_avg_c=temp, season="autumn",
        soc_start_pct=soc[0], soc_end_pct=soc[1], quality=quality,
        range_start_km=range_km[0], range_end_km=range_km[1],
        style={"score": style} if style is not None else None)


def saturday():
    # Field data 28.11.2026: stops of 11 and 2 minutes.
    return [leg("28 07:15", 17, 15.3), leg("28 07:44", 16, 16.0), leg("28 08:02", 6, 2.2)]


def test_short_stops_are_one_journey_long_ones_are_not():
    friday = [leg("27 10:01", 8, 2.9), leg("27 10:23", 7, 2.9), leg("27 21:24", 40, 8.0)]
    groups = group_trips(saturday() + friday, FOUR_HOURS)
    assert [len(g) for g in groups] == [2, 1, 3]


def test_limit_counts_from_switching_off():
    first = leg("28 08:00", 60, 20)
    assert len(group_trips([first, leg("28 13:00", 10, 5)], FOUR_HOURS)) == 1
    assert len(group_trips([first, leg("28 13:01", 10, 5)], FOUR_HOURS)) == 2


def test_zero_keeps_every_leg():
    assert len(group_trips(saturday(), timedelta(0))) == 3


def test_reconstructed_trips_stay_alone():
    trips = [leg("28 07:00", 10, 5), leg("28 07:30", 0, 28, prefix="p"), leg("28 08:00", 10, 5)]
    assert [len(g) for g in group_trips(trips, FOUR_HOURS)] == [1, 1, 1]


def test_summary_adds_up_driving_only():
    legs = [
        leg("28 07:00", 20, 15, used=3.0, recd=0.4, soc=(80, 68), temp=2.0,
            range_km=(90, 72), style=60),
        leg("28 07:50", 10, 5, used=1.0, recd=0.2, soc=(68, 64), temp=6.0,
            range_km=(72, 68), style=90, quality="ESTIMATED"),
    ]
    s = journey_summary(legs)
    assert s["journey_id"] == "j-t-28-0700"
    assert s["distance_km"] == 20 and s["duration_min"] == 30 and s["stop_min"] == 30
    assert s["average_speed_kmh"] == 40
    assert s["consumption_kwh_100km"] == round((4.0 - 0.6) / 20 * 100, 2)
    assert s["outside_temp_avg_c"] == 3.0
    assert (s["soc_start_pct"], s["soc_end_pct"], s["charged_between"]) == (80, 64, False)
    assert s["range_accuracy_pct"] == round(20 / 22 * 100, 1)
    assert s["style_score"] == 70 and s["quality"] == "ESTIMATED"


def test_summary_marks_charging_and_ignores_legs_without_energy():
    legs = [leg("28 07:00", 20, 15, used=3.0, soc=(50, 38)),
            leg("28 09:00", 20, 15, soc=(90, 80))]
    s = journey_summary(legs)
    assert s["charged_between"] is True
    # The leg without energy adds kilometres, not to the consumption.
    assert s["distance_km"] == 30 and s["consumption_kwh_100km"] == 20.0
    assert s["style_score"] is None and s["range_accuracy_pct"] is None


def test_default_is_the_cars_four_hours():
    assert Settings.from_options({}).journey_stop_h == 4
    assert Settings.from_options({OPT_JOURNEY_STOP_H: 0}).journey_stop_h == 0


def test_period_counts_journeys_where_they_began_and_export_marks_them():
    from custom_components.ev_charging_pilot.core.monitor import Monitor
    from custom_components.ev_charging_pilot.export import rows

    monitor, settings = Monitor(TZ), Settings.from_options({})
    # One journey over the month boundary, two on one day.
    for trip in [leg("30 23:00", 30, 10), *saturday()]:
        monitor.add_trip(trip)
    late = leg("30 23:50", 20, 4)
    late.started_at = datetime(2026, 12, 1, 0, 10, tzinfo=TZ)
    late.ended_at = late.started_at + timedelta(minutes=20)
    late.trip_id = "t-dec"
    monitor.add_trip(late)
    november = monitor.month(2026, 11, settings, datetime(2026, 12, 2).date())
    december = monitor.month(2026, 12, settings, datetime(2026, 12, 2).date())
    assert (november["trips"], november["legs"]) == (2, 4)
    assert (december["trips"], december["legs"]) == (0, 1)
    ids = {r["trip_id"]: r["journey_id"] for r in rows(monitor, settings, "trips", None, None)}
    assert ids["t-dec"] == ids["t-30-2300"] == "j-t-30-2300"
    assert len(set(ids.values())) == 2
