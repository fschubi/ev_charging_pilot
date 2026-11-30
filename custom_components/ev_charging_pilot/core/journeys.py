"""Journeys: stored trips ("legs") grouped the way the car counts "since start".

The smart 453 resets its "ab Start" values once the ignition was off for more
than four hours. Trips stay stored as they are; a journey is only a view over
consecutive ones, so the rule can change at any time and covers old trips too.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from .trips import MIN_CONSUMPTION_KM, Trip, net_energy

# Reconstructed from the odometer at home: times and places are unknown.
RECONSTRUCTED_PREFIX = "p-"
# A SOC rise this large while parked means the car was charged in between.
CHARGED_SOC_RISE_PCT = 3.0
_QUALITY_RANK = {"GOOD": 0, "ESTIMATED": 1, "PARTIAL": 2}


def group_trips(trips: Iterable[Trip], max_stop: timedelta) -> list[list[Trip]]:
    """Oldest first. A stop of at most ``max_stop`` continues the journey; 0 = off."""
    journeys: list[list[Trip]] = []
    for trip in sorted(trips, key=lambda t: t.started_at):
        previous = journeys[-1][-1] if journeys else None
        if previous is not None and max_stop > timedelta(0) \
                and not previous.trip_id.startswith(RECONSTRUCTED_PREFIX) \
                and not trip.trip_id.startswith(RECONSTRUCTED_PREFIX) \
                and trip.started_at - previous.ended_at <= max_stop:
            journeys[-1].append(trip)
        else:
            journeys.append([trip])
    return journeys


def _total(values: Iterable[float | None], digits: int) -> float | None:
    known = [v for v in values if v is not None]
    return round(sum(known), digits) if known else None


def _weighted(pairs: list[tuple[float, float]], digits: int) -> float | None:
    """Mean of (value, weight); without any weight the plain mean."""
    if not pairs:
        return None
    weight = sum(w for _, w in pairs)
    if weight <= 0:
        return round(sum(v for v, _ in pairs) / len(pairs), digits)
    return round(sum(v * w for v, w in pairs) / weight, digits)


def journey_summary(legs: list[Trip]) -> dict[str, Any]:
    """One row for a journey. Minutes are driving time, stops are listed apart."""
    first, last = legs[0], legs[-1]
    distance = _total((t.distance_km for t in legs), 2)
    duration = round(sum(t.duration_min for t in legs), 1)
    stops = sum(max(0.0, (b.started_at - a.ended_at).total_seconds())
                for a, b in zip(legs, legs[1:], strict=False))
    driven = sum(t.distance_km or 0 for t in legs)

    # Consumption only over legs that measured energy, over their own kilometres.
    measured = [t for t in legs if t.vehicle_energy_used_kwh is not None and t.distance_km]
    measured_km = sum(t.distance_km for t in measured)
    net = net_energy(_total((t.vehicle_energy_used_kwh for t in measured), 4),
                     _total((t.recovered_energy_kwh for t in measured), 4))

    # Estimate against reality leg by leg: charging or heating between the legs
    # moves the display without a metre driven.
    compared = [t for t in legs if t.range_used_km is not None and t.distance_km]
    range_used = sum(t.range_used_km for t in compared)
    range_km = sum(t.distance_km for t in compared)

    socs_start = [t.soc_start_pct for t in legs if t.soc_start_pct is not None]
    socs_end = [t.soc_end_pct for t in legs if t.soc_end_pct is not None]
    styled = [t for t in legs if t.style]

    return {
        "journey_id": f"j-{first.trip_id}",
        "started_at": first.started_at.isoformat(),
        "ended_at": last.ended_at.isoformat(),
        "distance_km": distance,
        "duration_min": duration,
        "stop_min": round(stops / 60, 1),
        "average_speed_kmh": round(driven / (duration / 60), 1)
        if driven and duration > 0 else None,
        "vehicle_energy_used_kwh": _total((t.vehicle_energy_used_kwh for t in legs), 4),
        "recovered_energy_kwh": _total((t.recovered_energy_kwh for t in legs), 4),
        "auxiliary_energy_kwh": _total((t.auxiliary_energy_kwh for t in legs), 4),
        "consumption_kwh_100km": round(net / measured_km * 100, 2)
        if net is not None and measured_km >= MIN_CONSUMPTION_KM else None,
        "outside_temp_avg_c": _weighted(
            [(t.outside_temp_avg_c, t.distance_km or 0) for t in legs
             if t.outside_temp_avg_c is not None], 1),
        "soc_start_pct": socs_start[0] if socs_start else None,
        "soc_end_pct": socs_end[-1] if socs_end else None,
        "charged_between": any(
            a.soc_end_pct is not None and b.soc_start_pct is not None
            and b.soc_start_pct - a.soc_end_pct >= CHARGED_SOC_RISE_PCT
            for a, b in zip(legs, legs[1:], strict=False)),
        "range_start_km": first.range_start_km,
        "range_end_km": last.range_end_km,
        "range_accuracy_pct": round(range_km / range_used * 100, 1)
        if range_used >= 1 and range_km >= MIN_CONSUMPTION_KM else None,
        "style_score": _weighted([(t.style["score"], t.duration_min) for t in styled], 0),
        "quality": max((t.quality for t in legs), key=lambda q: _QUALITY_RANK.get(q, 2)),
    }
