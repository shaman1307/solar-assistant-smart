"""Measured EV charging energy (q15 kWh) from wallbox telemetry."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta
from typing import Any

from .influxdb import WARSAW, now_warsaw
from .sqlite_store import (
    get_meta_value,
    load_ev_measured_q15,
    prune_ev_measured_before,
    save_ev_measured_q15,
    set_meta_value,
)

log = logging.getLogger(__name__)
_lock = threading.Lock()

Q15_PER_DAY = 96
HISTORY_RETENTION_DAYS = 35
Q15_MINUTES = 15
_POLL_STATE_META_KEY = "feyree_poll_state"
_SESSION_DROP_KWH = 0.3

CHARGING_DP_STATES = frozenset({"charing"})


def q15_index_from_datetime(dt: datetime) -> int:
    return min((dt.hour * 60 + dt.minute) // Q15_MINUTES, Q15_PER_DAY - 1)


def current_q15_index(now: datetime | None = None) -> int:
    return q15_index_from_datetime(now or now_warsaw())


def empty_q15() -> list[float]:
    return [0.0] * Q15_PER_DAY


def empty_covered() -> list[bool]:
    return [False] * Q15_PER_DAY


def _default_day_payload() -> dict[str, Any]:
    return {
        "energy_kwh_q15": empty_q15(),
        "power_kw_q15": empty_q15(),
        "covered_q15": empty_covered(),
    }


def _load_day_payload(date_str: str) -> dict[str, Any]:
    stored = load_ev_measured_q15(date_str)
    if not stored:
        return _default_day_payload()
    out = _default_day_payload()
    out["energy_kwh_q15"] = _pad_floats(stored.get("energy_kwh_q15"), Q15_PER_DAY)
    out["power_kw_q15"] = _pad_floats(stored.get("power_kw_q15"), Q15_PER_DAY)
    out["covered_q15"] = _pad_bools(stored.get("covered_q15"), Q15_PER_DAY)
    return out


def _pad_floats(values: Any, size: int) -> list[float]:
    raw = list(values or [])
    while len(raw) < size:
        raw.append(0.0)
    return [round(float(v or 0.0), 6) for v in raw[:size]]


def _pad_bools(values: Any, size: int) -> list[bool]:
    raw = list(values or [])
    while len(raw) < size:
        raw.append(False)
    return [bool(v) for v in raw[:size]]


def _save_day_payload(date_str: str, payload: dict[str, Any]) -> None:
    save_ev_measured_q15(date_str, payload)


def get_measured_energy_q15(date_str: str) -> list[float]:
    return list(_load_day_payload(date_str)["energy_kwh_q15"])


def get_measured_power_kw_q15(date_str: str) -> list[float]:
    return list(_load_day_payload(date_str)["power_kw_q15"])


def get_covered_q15(date_str: str) -> list[bool]:
    return list(_load_day_payload(date_str)["covered_q15"])


def parse_ctime_duration(value: Any) -> timedelta | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    parts = text.split(":")
    try:
        if len(parts) == 3:
            h, m, s = (int(parts[0]), int(parts[1]), int(parts[2]))
        elif len(parts) == 2:
            h, m, s = (0, int(parts[0]), int(parts[1]))
        else:
            return None
        return timedelta(hours=h, minutes=m, seconds=s)
    except (ValueError, TypeError):
        return None


def _q15_slot_start(dt: datetime, slot: int) -> datetime:
    base = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return base + timedelta(minutes=slot * Q15_MINUTES)


def _floor_q15(dt: datetime) -> datetime:
    minute = (dt.minute // Q15_MINUTES) * Q15_MINUTES
    return dt.replace(minute=minute, second=0, microsecond=0)


def _ceil_q15(dt: datetime) -> datetime:
    floored = _floor_q15(dt)
    if floored == dt.replace(second=0, microsecond=0) and dt.microsecond == 0 and dt.second == 0:
        return floored
    return floored + timedelta(minutes=Q15_MINUTES)


def _sum_energy_in_range(t_start: datetime, t_end: datetime) -> float:
    """Sum full q15 bucket energies overlapping [t_start, t_end)."""
    if t_end <= t_start:
        return 0.0
    total = 0.0
    cur = _floor_q15(t_start)
    while cur < t_end:
        nxt = cur + timedelta(minutes=Q15_MINUTES)
        if cur < t_end and nxt > t_start:
            date_str = cur.strftime("%Y-%m-%d")
            slot = q15_index_from_datetime(cur)
            total += get_measured_energy_q15(date_str)[slot]
        cur = nxt
    return total


def distribute_energy_over_range(
    t_start: datetime,
    t_end: datetime,
    total_kwh: float,
    *,
    power_kw: float | None = None,
    mark_covered: bool = True,
) -> bool:
    if t_end <= t_start:
        return False
    if total_kwh < 0:
        total_kwh = 0.0
    span_s = (t_end - t_start).total_seconds()
    if span_s <= 0:
        return False

    day_cache: dict[str, dict[str, Any]] = {}
    cur = _floor_q15(t_start)
    changed = False
    while cur < t_end:
        nxt = cur + timedelta(minutes=Q15_MINUTES)
        overlap_start = max(t_start, cur)
        overlap_end = min(t_end, nxt)
        overlap_s = (overlap_end - overlap_start).total_seconds()
        if overlap_s <= 0:
            cur = nxt
            continue
        frac = overlap_s / span_s
        kwh = total_kwh * frac
        date_str = overlap_start.strftime("%Y-%m-%d")
        slot = q15_index_from_datetime(overlap_start)
        payload = day_cache.get(date_str)
        if payload is None:
            payload = _load_day_payload(date_str)
            day_cache[date_str] = payload
        payload["energy_kwh_q15"][slot] = round(
            payload["energy_kwh_q15"][slot] + kwh, 6,
        )
        if power_kw is not None and power_kw > 0:
            payload["power_kw_q15"][slot] = round(
                max(payload["power_kw_q15"][slot], power_kw), 3,
            )
        if mark_covered:
            payload["covered_q15"][slot] = True
        changed = True
        cur = nxt

    for date_str, payload in day_cache.items():
        _save_day_payload(date_str, payload)
    return changed


def mark_covered_range(
    t_start: datetime,
    t_end: datetime,
    *,
    idle_authoritative: bool = True,
) -> bool:
    """Mark q15 slots as poll-covered (idle = authoritative zero load)."""
    if t_end <= t_start:
        return False
    day_cache: dict[str, dict[str, Any]] = {}
    cur = _floor_q15(t_start)
    changed = False
    while cur < t_end:
        date_str = cur.strftime("%Y-%m-%d")
        slot = q15_index_from_datetime(cur)
        payload = day_cache.get(date_str)
        if payload is None:
            payload = _load_day_payload(date_str)
            day_cache[date_str] = payload
        if idle_authoritative and not payload["covered_q15"][slot]:
            payload["covered_q15"][slot] = True
            changed = True
        elif idle_authoritative:
            payload["covered_q15"][slot] = True
        cur += timedelta(minutes=Q15_MINUTES)
    for date_str, payload in day_cache.items():
        _save_day_payload(date_str, payload)
    return changed


def _load_poll_state() -> dict[str, Any]:
    raw = get_meta_value(_POLL_STATE_META_KEY)
    if not raw:
        return {"last_poll_at": None, "last_session_kwh": None, "session_epoch": 0}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"last_poll_at": None, "last_session_kwh": None, "session_epoch": 0}
    return {
        "last_poll_at": data.get("last_poll_at"),
        "last_session_kwh": data.get("last_session_kwh"),
        "session_epoch": int(data.get("session_epoch") or 0),
    }


def _save_poll_state(state: dict[str, Any]) -> None:
    set_meta_value(_POLL_STATE_META_KEY, json.dumps(state, separators=(",", ":")))


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def resolved_ev_energy_q15(
    date_str: str,
    planned_q15: list[float],
) -> list[float]:
    """Measured where poll-covered; manual plan elsewhere (gaps are not zero)."""
    measured = get_measured_energy_q15(date_str)
    covered = get_covered_q15(date_str)
    out: list[float] = []
    for i in range(Q15_PER_DAY):
        if covered[i]:
            out.append(measured[i])
        else:
            p = planned_q15[i] if i < len(planned_q15) else 0.0
            out.append(round(float(p), 6))
    return out


def measured_day_has_coverage(date_str: str) -> bool:
    return any(get_covered_q15(date_str))


def apply_wallbox_poll(
    parsed: dict[str, Any],
    now: datetime | None = None,
    *,
    gap_seconds: float = 180.0,
) -> bool:
    """Record session counter deltas / backfill; returns True if buckets changed."""
    now = now or now_warsaw()
    if now.tzinfo is None:
        now = now.replace(tzinfo=WARSAW)

    is_charging = bool(parsed.get("is_charging"))
    session_kwh = float(parsed.get("session_kwh") or 0.0)
    power_kw = float(parsed.get("power_kw") or 0.0)
    duration = parse_ctime_duration(parsed.get("session_duration"))

    with _lock:
        state = _load_poll_state()
        last_at = _parse_iso(state.get("last_poll_at"))
        last_sess = state.get("last_session_kwh")
        last_sess_f = float(last_sess) if last_sess is not None else None

        session_reset = (
            last_sess_f is not None and session_kwh < last_sess_f - _SESSION_DROP_KWH
        )
        gap = last_at is not None and (now - last_at).total_seconds() > gap_seconds

        changed = False

        if session_reset:
            state["session_epoch"] = int(state.get("session_epoch") or 0) + 1
            last_at = None
            last_sess_f = None

        if last_at is None or gap or session_reset:
            if is_charging and session_kwh > 0.01 and duration is not None:
                session_start = now - duration
                already = _sum_energy_in_range(session_start, now)
                missing = max(0.0, session_kwh - already)
                if missing > 0.01:
                    changed |= distribute_energy_over_range(
                        session_start,
                        now,
                        missing,
                        power_kw=power_kw or None,
                    )
                else:
                    changed |= mark_covered_range(session_start, now)
            elif last_at is not None:
                changed |= mark_covered_range(last_at, now)
        else:
            if is_charging and last_sess_f is not None:
                delta = session_kwh - last_sess_f
                if delta > 0.0005:
                    changed |= distribute_energy_over_range(
                        last_at,
                        now,
                        delta,
                        power_kw=power_kw or None,
                    )
                else:
                    changed |= mark_covered_range(last_at, now)
            elif not is_charging:
                changed |= mark_covered_range(last_at, now)
            else:
                if power_kw > 0 and last_at is not None:
                    hours = (now - last_at).total_seconds() / 3600.0
                    if hours > 0:
                        changed |= distribute_energy_over_range(
                            last_at, now, power_kw * hours, power_kw=power_kw,
                        )

        state["last_poll_at"] = now.isoformat()
        state["last_session_kwh"] = round(session_kwh, 4)
        _save_poll_state(state)
    return changed


def record_charging_sample(
    *,
    kw: float,
    hours: float,
    now: datetime | None = None,
) -> bool:
    """Legacy kW×h helper for tests."""
    now = now or now_warsaw()
    if hours <= 0 or kw <= 0:
        return False
    end = now
    start = now - timedelta(hours=hours)
    return distribute_energy_over_range(start, end, kw * hours, power_kw=kw)


def prune_measured_history(cfg: dict) -> None:
    del cfg
    today = now_warsaw().date()
    cutoff = (today - timedelta(days=HISTORY_RETENTION_DAYS)).strftime("%Y-%m-%d")
    prune_ev_measured_before(cutoff)


def measured_has_energy(date_str: str, *, min_kwh: float = 0.01) -> bool:
    return sum(get_measured_energy_q15(date_str)) >= min_kwh


def live_snapshot() -> dict[str, Any] | None:
    from . import feyree_wallbox as fb

    return fb.get_last_live_state()