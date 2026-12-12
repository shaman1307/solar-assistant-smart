"""Measured EV charging energy (q15 kWh) from wallbox telemetry."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Any

from .influxdb import now_warsaw

Q15_PER_DAY = 96
HISTORY_RETENTION_DAYS = 35
from .sqlite_store import (
    load_ev_measured_q15,
    prune_ev_measured_before,
    save_ev_measured_q15,
)

log = logging.getLogger(__name__)
_lock = threading.Lock()

CHARGING_DP_STATES = frozenset({"charing"})


def q15_index_from_datetime(dt: datetime) -> int:
    return min((dt.hour * 60 + dt.minute) // 15, Q15_PER_DAY - 1)


def current_q15_index(now: datetime | None = None) -> int:
    return q15_index_from_datetime(now or now_warsaw())


def empty_q15() -> list[float]:
    return [0.0] * Q15_PER_DAY


def get_measured_energy_q15(date_str: str) -> list[float]:
    stored = load_ev_measured_q15(date_str)
    if not stored:
        return empty_q15()
    energy = list(stored.get("energy_kwh_q15") or [])
    while len(energy) < Q15_PER_DAY:
        energy.append(0.0)
    return [round(float(v or 0.0), 6) for v in energy[:Q15_PER_DAY]]


def get_measured_power_kw_q15(date_str: str) -> list[float]:
    stored = load_ev_measured_q15(date_str)
    if not stored:
        return empty_q15()
    power = list(stored.get("power_kw_q15") or [])
    while len(power) < Q15_PER_DAY:
        power.append(0.0)
    return [round(float(v or 0.0), 3) for v in power[:Q15_PER_DAY]]


def _integrate_energy(
    energy_q15: list[float],
    power_kw_q15: list[float],
    *,
    slot: int,
    kw: float,
    hours: float,
) -> None:
    if hours <= 0 or kw < 0:
        return
    kwh = kw * hours
    energy_q15[slot] = round(energy_q15[slot] + kwh, 6)
    power_kw_q15[slot] = round(max(power_kw_q15[slot], kw), 3)


def record_charging_sample(
    *,
    kw: float,
    hours: float,
    now: datetime | None = None,
) -> bool:
    """Add *kw* × *hours* to today's measured q15 buckets. Returns True if persisted."""
    if hours <= 0 or kw <= 0:
        return False
    now = now or now_warsaw()
    date_str = now.strftime("%Y-%m-%d")
    slot = q15_index_from_datetime(now)
    with _lock:
        energy = get_measured_energy_q15(date_str)
        power = get_measured_power_kw_q15(date_str)
        _integrate_energy(energy, power, slot=slot, kw=kw, hours=hours)
        save_ev_measured_q15(
            date_str,
            {
                "energy_kwh_q15": energy,
                "power_kw_q15": power,
            },
        )
    return True


def prune_measured_history(cfg: dict) -> None:
    today = now_warsaw().date()
    cutoff = (today - timedelta(days=HISTORY_RETENTION_DAYS)).strftime("%Y-%m-%d")
    prune_ev_measured_before(cutoff)


def measured_has_energy(date_str: str, *, min_kwh: float = 0.01) -> bool:
    return sum(get_measured_energy_q15(date_str)) >= min_kwh


def live_snapshot() -> dict[str, Any] | None:
    """In-memory last wallbox read (set by feyree_wallbox poll)."""
    from . import feyree_wallbox as fb

    return fb.get_last_live_state()