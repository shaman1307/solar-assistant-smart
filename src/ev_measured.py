"""Measured EV charging energy (q15 kWh) from wallbox telemetry."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta
from typing import Any

from .influxdb import WARSAW, now_warsaw
from .wallbox_charging_log import enrich_parsed_wallbox, log_dp_changes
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
_LEGACY_ENERGY_EPS = 1e-6
_POLL_STATE_META_KEY = "feyree_poll_state"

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


def _apply_legacy_covered_mask(
    energy: list[float],
    covered: list[bool],
) -> list[bool]:
    """PR #6 rows without covered_q15: honour existing bucket energy."""
    out = list(covered)
    has_stored_mask = any(out)
    first_energy: int | None = None
    for i in range(Q15_PER_DAY):
        if energy[i] > _LEGACY_ENERGY_EPS:
            out[i] = True
            if first_energy is None:
                first_energy = i
    if not has_stored_mask and first_energy is not None:
        for i in range(first_energy, Q15_PER_DAY):
            out[i] = True
    return out


def _load_day_payload(date_str: str) -> dict[str, Any]:
    stored = load_ev_measured_q15(date_str)
    if not stored:
        return _default_day_payload()
    out = _default_day_payload()
    out["energy_kwh_q15"] = _pad_floats(stored.get("energy_kwh_q15"), Q15_PER_DAY)
    out["power_kw_q15"] = _pad_floats(stored.get("power_kw_q15"), Q15_PER_DAY)
    stored_covered = _pad_bools(stored.get("covered_q15"), Q15_PER_DAY)
    out["covered_q15"] = _apply_legacy_covered_mask(
        out["energy_kwh_q15"], stored_covered,
    )
    return out


def _save_day_payload(date_str: str, payload: dict[str, Any]) -> None:
    save_ev_measured_q15(date_str, payload)


def get_measured_energy_q15(date_str: str) -> list[float]:
    return list(_load_day_payload(date_str)["energy_kwh_q15"])


def get_measured_power_kw_q15(date_str: str) -> list[float]:
    return list(_load_day_payload(date_str)["power_kw_q15"])


def get_covered_q15(date_str: str) -> list[bool]:
    return list(_load_day_payload(date_str)["covered_q15"])


def is_slot_effectively_covered(date_str: str, slot: int) -> bool:
    payload = _load_day_payload(date_str)
    return bool(payload["covered_q15"][slot])


def _slot_has_recorded_energy(date_str: str, slot: int) -> bool:
    payload = _load_day_payload(date_str)
    return payload["energy_kwh_q15"][slot] > _LEGACY_ENERGY_EPS


def _slot_blocks_backfill(date_str: str, slot: int) -> bool:
    """Covered with measured energy — do not backfill on top (legacy tail flags are not enough)."""
    payload = _load_day_payload(date_str)
    return bool(payload["covered_q15"][slot]) and payload["energy_kwh_q15"][slot] > _LEGACY_ENERGY_EPS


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


def _floor_q15(dt: datetime) -> datetime:
    minute = (dt.minute // Q15_MINUTES) * Q15_MINUTES
    return dt.replace(minute=minute, second=0, microsecond=0)


def _slot_bounds(dt: datetime) -> tuple[datetime, datetime]:
    start = _floor_q15(dt)
    return start, start + timedelta(minutes=Q15_MINUTES)


def _uncovered_segments(t_start: datetime, t_end: datetime) -> list[tuple[datetime, datetime]]:
    if t_end <= t_start:
        return []
    segments: list[tuple[datetime, datetime]] = []
    cursor = t_start
    while cursor < t_end:
        slot_start, slot_end = _slot_bounds(cursor)
        overlap_start = max(t_start, cursor)
        overlap_end = min(t_end, slot_end)
        if overlap_end > overlap_start:
            date_str = overlap_start.strftime("%Y-%m-%d")
            slot = q15_index_from_datetime(overlap_start)
            if not _slot_blocks_backfill(date_str, slot):
                segments.append((overlap_start, overlap_end))
        cursor = overlap_end if overlap_end > cursor else slot_end
    return segments


def _uncovered_seconds(t_start: datetime, t_end: datetime) -> float:
    return sum((end - start).total_seconds() for start, end in _uncovered_segments(t_start, t_end))


def sum_covered_energy_between(t_start: datetime, t_end: datetime) -> float:
    if t_end <= t_start:
        return 0.0
    total = 0.0
    cursor = t_start
    while cursor < t_end:
        slot_start, slot_end = _slot_bounds(cursor)
        overlap_start = max(t_start, cursor)
        overlap_end = min(t_end, slot_end)
        if overlap_end > overlap_start:
            date_str = overlap_start.strftime("%Y-%m-%d")
            slot = q15_index_from_datetime(overlap_start)
            if is_slot_effectively_covered(date_str, slot):
                total += get_measured_energy_q15(date_str)[slot]
        cursor = overlap_end if overlap_end > cursor else slot_end
    return total


def sum_measured_energy_between(t_start: datetime, t_end: datetime) -> float:
    """Sum stored q15 bucket energy for slots overlapping [t_start, t_end)."""
    if t_end <= t_start:
        return 0.0
    total = 0.0
    cursor = t_start
    seen: set[tuple[str, int]] = set()
    while cursor < t_end:
        slot_start, slot_end = _slot_bounds(cursor)
        date_str = cursor.strftime("%Y-%m-%d")
        slot = q15_index_from_datetime(cursor)
        key = (date_str, slot)
        if key not in seen and slot_end > t_start and slot_start < t_end:
            seen.add(key)
            total += get_measured_energy_q15(date_str)[slot]
        cursor = slot_end
    return total


def _iter_slots_touching_range(
    t_start: datetime,
    t_end: datetime,
) -> list[tuple[str, int, datetime, datetime]]:
    """(date_str, slot, overlap_start, overlap_end) for each q15 slot touched."""
    if t_end <= t_start:
        return []
    out: list[tuple[str, int, datetime, datetime]] = []
    cursor = _floor_q15(t_start)
    end_floor = _floor_q15(t_end)
    if t_end > end_floor + timedelta(minutes=Q15_MINUTES):
        end_cursor = end_floor + timedelta(minutes=Q15_MINUTES)
    else:
        end_cursor = end_floor
    while cursor <= end_cursor and cursor < t_end:
        slot_start, slot_end = _slot_bounds(cursor)
        overlap_start = max(t_start, slot_start)
        overlap_end = min(t_end, slot_end)
        if overlap_end > overlap_start:
            date_str = overlap_start.strftime("%Y-%m-%d")
            slot = q15_index_from_datetime(overlap_start)
            out.append((date_str, slot, overlap_start, overlap_end))
        cursor += timedelta(minutes=Q15_MINUTES)
    return out


def distribute_energy_on_uncovered(
    t_start: datetime,
    t_end: datetime,
    total_kwh: float,
    *,
    power_kw: float | None = None,
    mark_covered: bool = True,
) -> bool:
    """Spread *total_kwh* by time only across uncovered parts of [t_start, t_end)."""
    if total_kwh <= 0 or t_end <= t_start:
        return False
    segments = _uncovered_segments(t_start, t_end)
    total_uncovered_s = sum((end - start).total_seconds() for start, end in segments)
    if total_uncovered_s <= 0:
        return False

    day_cache: dict[str, dict[str, Any]] = {}
    changed = False
    for seg_start, seg_end in segments:
        seg_s = (seg_end - seg_start).total_seconds()
        if seg_s <= 0:
            continue
        seg_kwh = total_kwh * (seg_s / total_uncovered_s)
        cur = _floor_q15(seg_start)
        while cur < seg_end:
            nxt = cur + timedelta(minutes=Q15_MINUTES)
            overlap_start = max(seg_start, cur)
            overlap_end = min(seg_end, nxt)
            overlap_s = (overlap_end - overlap_start).total_seconds()
            if overlap_s <= 0:
                cur = nxt
                continue
            frac = overlap_s / seg_s
            kwh = seg_kwh * frac
            date_str = overlap_start.strftime("%Y-%m-%d")
            slot = q15_index_from_datetime(overlap_start)
            if _slot_blocks_backfill(date_str, slot):
                cur = nxt
                continue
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


def _trim_measured_after_session_end(
    session_start: datetime,
    session_end: datetime,
    *,
    through: datetime,
) -> bool:
    """Zero EV q15 energy strictly after *session_end* up to *through* (session tail correction)."""
    if through <= session_end:
        return False
    day_cache: dict[str, dict[str, Any]] = {}
    changed = False
    cursor = _floor_q15(session_end)
    if cursor < session_end:
        cursor += timedelta(minutes=Q15_MINUTES)
    while cursor <= through:
        slot_start, slot_end = _slot_bounds(cursor)
        if slot_start < session_end:
            cursor += timedelta(minutes=Q15_MINUTES)
            continue
        date_str = cursor.strftime("%Y-%m-%d")
        slot = q15_index_from_datetime(cursor)
        if not _reconcile_slot_allowed(date_str, slot, session_start):
            cursor += timedelta(minutes=Q15_MINUTES)
            continue
        payload = day_cache.get(date_str)
        if payload is None:
            payload = _load_day_payload(date_str)
            day_cache[date_str] = payload
        if payload["energy_kwh_q15"][slot] != 0.0:
            payload["energy_kwh_q15"][slot] = 0.0
            payload["power_kw_q15"][slot] = 0.0
            changed = True
        cursor += timedelta(minutes=Q15_MINUTES)
    for date_str, payload in day_cache.items():
        _save_day_payload(date_str, payload)
    return changed


def session_end_from_slot_energy(
    session_start: datetime,
    target_kwh: float,
    *,
    max_end: datetime | None = None,
) -> datetime | None:
    """Walk measured q15 slots forward until cumulative energy reaches *target_kwh*."""
    if target_kwh <= 0:
        return None
    max_end = max_end or (session_start + timedelta(hours=36))
    cumulative = 0.0
    for _date, _slot, overlap_start, overlap_end in _iter_slots_touching_range(
        session_start, max_end,
    ):
        overlap_s = (overlap_end - overlap_start).total_seconds()
        if overlap_s <= 0:
            continue
        payload = _load_day_payload(_date)
        slot_e = payload["energy_kwh_q15"][_slot]
        slot_p = payload["power_kw_q15"][_slot]
        slot_start, slot_end = _slot_bounds(overlap_start)
        slot_total_s = (slot_end - slot_start).total_seconds()
        if slot_e > _LEGACY_ENERGY_EPS and slot_total_s > 0:
            portion = slot_e * (overlap_s / slot_total_s)
        elif slot_p > 0:
            portion = slot_p * (overlap_s / 3600.0)
        else:
            portion = 0.0
        if portion > 0 and cumulative + portion >= target_kwh - 1e-5:
            frac = min(1.0, (target_kwh - cumulative) / portion)
            return overlap_start + timedelta(seconds=overlap_s * frac)
        cumulative += portion
    return None


_POWER_STOP_IDLE_POLLS = 2
_SESSION_END_ROUND_SECONDS = 300  # 5 minutes


def round_session_end_time(
    session_start: datetime,
    session_end: datetime,
) -> datetime:
    """Round session end to the nearest 5-minute wall-clock time (never <= start)."""
    tz = session_end.tzinfo or session_start.tzinfo or WARSAW
    if session_end.tzinfo is None:
        session_end = session_end.replace(tzinfo=tz)
    if session_start.tzinfo is None:
        session_start = session_start.replace(tzinfo=tz)

    step = _SESSION_END_ROUND_SECONDS
    rounded_ts = round(session_end.timestamp() / step) * step
    rounded = datetime.fromtimestamp(rounded_ts, tz=tz)
    if rounded <= session_start:
        start_ts = session_start.timestamp()
        ceiled_ts = (int(start_ts) // step + 1) * step
        rounded = datetime.fromtimestamp(ceiled_ts, tz=tz)
    return rounded


def resolve_session_end_on_power_stop(
    session_start: datetime,
    target_kwh: float,
    *,
    observed_at: datetime,
    last_charging_at: datetime | None = None,
    first_idle_at: datetime | None = None,
) -> tuple[datetime, str]:
    """Estimate session end when charging power drops to zero."""
    max_end = first_idle_at or observed_at
    if last_charging_at is not None:
        max_end = max(max_end, last_charging_at)
    end_energy = session_end_from_slot_energy(
        session_start,
        target_kwh,
        max_end=max_end + timedelta(minutes=5),
    )
    if end_energy is not None:
        return end_energy, "energy"
    if last_charging_at is not None and last_charging_at > session_start:
        return last_charging_at, "last_charging_poll"
    return (first_idle_at or observed_at), "idle_poll"


def finalize_session_to_target(
    session_start: datetime,
    session_end: datetime,
    target_kwh: float,
    *,
    power_kw: float | None = None,
    trim_through: datetime | None = None,
) -> bool:
    """Adjust q15 buckets in [session_start, session_end) to sum *target_kwh* (never clear)."""
    if target_kwh <= 0 or session_end <= session_start:
        return False
    stored = sum_measured_energy_between(session_start, session_end)
    changed = False
    if stored <= 1e-6:
        changed = distribute_energy_uniform_interval(
            session_start, session_end, target_kwh, power_kw=power_kw,
        )
    elif abs(stored - target_kwh) <= 0.02:
        changed = mark_covered_range(session_start, session_end)
    elif stored > target_kwh + 0.02:
        scale = target_kwh / stored
        day_cache: dict[str, dict[str, Any]] = {}
        for date_str, slot, _, _ in _iter_slots_touching_range(session_start, session_end):
            if not _reconcile_slot_allowed(date_str, slot, session_start):
                continue
            payload = day_cache.get(date_str)
            if payload is None:
                payload = _load_day_payload(date_str)
                day_cache[date_str] = payload
            old = payload["energy_kwh_q15"][slot]
            if old <= _LEGACY_ENERGY_EPS:
                continue
            payload["energy_kwh_q15"][slot] = round(old * scale, 6)
            payload["covered_q15"][slot] = True
            changed = True
        for date_str, payload in day_cache.items():
            _save_day_payload(date_str, payload)
    else:
        missing = target_kwh - stored
        changed = _reconcile_session_energy(
            session_start, session_end, target_kwh,
            power_kw=power_kw,
        ) or distribute_energy_on_uncovered(
            session_start, session_end, missing, power_kw=power_kw,
        )
    if trim_through is not None:
        changed |= _trim_measured_after_session_end(
            session_start, session_end, through=trim_through,
        )
    return changed


def distribute_energy_uniform_interval(
    t_start: datetime,
    t_end: datetime,
    total_kwh: float,
    *,
    power_kw: float | None = None,
    mark_covered: bool = True,
) -> bool:
    """Spread *total_kwh* evenly over wall-clock time across every q15 slice in [t_start, t_end)."""
    if total_kwh <= 0 or t_end <= t_start:
        return False
    total_s = (t_end - t_start).total_seconds()
    if total_s <= 0:
        return False

    day_cache: dict[str, dict[str, Any]] = {}
    changed = False
    for date_str, slot, overlap_start, overlap_end in _iter_slots_touching_range(
        t_start, t_end,
    ):
        overlap_s = (overlap_end - overlap_start).total_seconds()
        if overlap_s <= 0:
            continue
        kwh = total_kwh * (overlap_s / total_s)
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

    for date_str, payload in day_cache.items():
        _save_day_payload(date_str, payload)
    return changed


def distribute_energy_over_range(
    t_start: datetime,
    t_end: datetime,
    total_kwh: float,
    *,
    power_kw: float | None = None,
    mark_covered: bool = True,
) -> bool:
    return distribute_energy_uniform_interval(
        t_start, t_end, total_kwh, power_kw=power_kw, mark_covered=mark_covered,
    )


def mark_covered_range(
    t_start: datetime,
    t_end: datetime,
    *,
    idle_authoritative: bool = True,
) -> bool:
    if t_end <= t_start:
        return False
    day_cache: dict[str, dict[str, Any]] = {}
    cursor = t_start
    changed = False
    while cursor < t_end:
        slot_start, slot_end = _slot_bounds(cursor)
        overlap_end = min(t_end, slot_end)
        date_str = cursor.strftime("%Y-%m-%d")
        slot = q15_index_from_datetime(cursor)
        payload = day_cache.get(date_str)
        if payload is None:
            payload = _load_day_payload(date_str)
            day_cache[date_str] = payload
        if idle_authoritative and not payload["covered_q15"][slot]:
            payload["covered_q15"][slot] = True
            changed = True
        cursor = overlap_end if overlap_end > cursor else slot_end
    for date_str, payload in day_cache.items():
        _save_day_payload(date_str, payload)
    return changed


def _load_poll_state() -> dict[str, Any]:
    raw = get_meta_value(_POLL_STATE_META_KEY)
    if not raw:
        return _empty_poll_state()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return _empty_poll_state()
    out = _empty_poll_state()
    out.update({
        k: data.get(k)
        for k in out
        if k in data
    })
    out["session_epoch"] = int(data.get("session_epoch") or 0)
    return out


def _empty_poll_state() -> dict[str, Any]:
    return {
        "last_poll_at": None,
        "last_session_kwh": None,
        "session_epoch": 0,
        "session_start_at": None,
        "backfill_epoch": None,
        "backfill_session_start": None,
        "backfill_completed_through": None,
        "last_seen_dp25_raw": None,
        "last_finalized_signature": None,
        "last_completed_session": None,
        "last_logged_dps": {},
        "last_charging_poll_at": None,
        "consecutive_idle_polls": 0,
        "power_stop_target_kwh": None,
        "first_idle_poll_at": None,
        # legacy keys ignored after power-stop finalize (migration uses awaiting_* once)
        "awaiting_completed_record_since": None,
    }


def last_completed_wallbox_session() -> dict[str, Any] | None:
    with _lock:
        raw = _load_poll_state().get("last_completed_session")
    if not isinstance(raw, dict):
        return None
    return dict(raw)


def _save_poll_state(state: dict[str, Any]) -> None:
    set_meta_value(_POLL_STATE_META_KEY, json.dumps(state, separators=(",", ":")))


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _backfill_already_done(
    state: dict[str, Any],
    *,
    session_epoch: int,
    session_start: datetime,
    through: datetime,
) -> bool:
    if int(state.get("backfill_epoch") or -1) != session_epoch:
        return False
    if state.get("backfill_session_start") != session_start.isoformat():
        return False
    done_through = _parse_iso(state.get("backfill_completed_through"))
    if done_through is None:
        return False
    return done_through >= through - timedelta(seconds=1)


def _run_session_backfill(
    state: dict[str, Any],
    *,
    session_start: datetime,
    now: datetime,
    session_kwh: float,
    power_kw: float | None,
    session_epoch: int,
) -> bool:
    """One-off session-start fill: uncovered time only (PR #8), idempotent via poll state."""
    if _backfill_already_done(
        state, session_epoch=session_epoch, session_start=session_start, through=now,
    ):
        return False

    stored = sum_measured_energy_between(session_start, now)
    missing = max(0.0, session_kwh - stored)
    changed = False
    if missing > 0.01 and _uncovered_seconds(session_start, now) > 0:
        changed = distribute_energy_on_uncovered(
            session_start, now, missing, power_kw=power_kw,
        )
    elif missing <= 0.01:
        changed = mark_covered_range(session_start, now)

    state["backfill_epoch"] = session_epoch
    state["backfill_session_start"] = session_start.isoformat()
    state["backfill_completed_through"] = now.isoformat()
    return changed


def _reconcile_slot_allowed(
    date_str: str,
    slot: int,
    session_start: datetime,
) -> bool:
    """Do not extend energy on days before the session began."""
    start_date = session_start.strftime("%Y-%m-%d")
    if date_str < start_date:
        return False
    if date_str > start_date:
        return True
    return slot >= q15_index_from_datetime(session_start)


def _reconcile_session_energy(
    session_start: datetime,
    now: datetime,
    session_kwh: float,
    *,
    power_kw: float | None,
) -> bool:
    """If stored session sum is below dp112, fill deficits without double-counting."""
    stored = sum_measured_energy_between(session_start, now)
    missing = session_kwh - stored
    if missing <= 0.01:
        return False

    total_session_s = (now - session_start).total_seconds()
    if total_session_s <= 0:
        return False

    deficits: list[tuple[str, int, float]] = []
    for date_str, slot, overlap_start, overlap_end in _iter_slots_touching_range(
        session_start, now,
    ):
        if not _reconcile_slot_allowed(date_str, slot, session_start):
            continue
        overlap_s = (overlap_end - overlap_start).total_seconds()
        expected = session_kwh * (overlap_s / total_session_s)
        actual = _load_day_payload(date_str)["energy_kwh_q15"][slot]
        deficit = expected - actual
        if deficit > 1e-4:
            deficits.append((date_str, slot, deficit))

    changed = False
    if deficits:
        total_deficit = sum(d for _, _, d in deficits)
        day_cache: dict[str, dict[str, Any]] = {}
        for date_str, slot, deficit in deficits:
            add_kwh = missing * (deficit / total_deficit)
            payload = day_cache.get(date_str)
            if payload is None:
                payload = _load_day_payload(date_str)
                day_cache[date_str] = payload
            payload["energy_kwh_q15"][slot] = round(
                payload["energy_kwh_q15"][slot] + add_kwh, 6,
            )
            if power_kw is not None and power_kw > 0:
                payload["power_kw_q15"][slot] = round(
                    max(payload["power_kw_q15"][slot], power_kw), 3,
                )
            payload["covered_q15"][slot] = True
            changed = True
        for date_str, payload in day_cache.items():
            _save_day_payload(date_str, payload)
    else:
        changed = distribute_energy_on_uncovered(
            session_start, now, missing, power_kw=power_kw,
        )
    return changed


def resolved_ev_energy_q15(
    date_str: str,
    planned_q15: list[float],
    *,
    now: datetime | None = None,
    live_power_kw: float | None = None,
    extrapolate_in_progress: bool = False,
) -> list[float]:
    now = now or now_warsaw()
    if now.tzinfo is None:
        now = now.replace(tzinfo=WARSAW)
    measured = get_measured_energy_q15(date_str)
    covered = get_covered_q15(date_str)
    out: list[float] = []
    today_str = now.strftime("%Y-%m-%d")
    current_slot = current_q15_index(now)
    slot_start, slot_end = _slot_bounds(now)
    for i in range(Q15_PER_DAY):
        if covered[i] or measured[i] > _LEGACY_ENERGY_EPS:
            val = measured[i]
            if (
                extrapolate_in_progress
                and date_str == today_str
                and i == current_slot
                and now < slot_end - timedelta(seconds=1)
            ):
                elapsed_s = (now - slot_start).total_seconds()
                remain_s = max(0.0, (slot_end - now).total_seconds())
                planned_kwh = planned_q15[i] if i < len(planned_q15) else 0.0
                plan_kw = (planned_kwh * 4.0) if planned_kwh > 0 else 0.0
                kw = live_power_kw if live_power_kw and live_power_kw > 0 else plan_kw
                if kw > 0 and remain_s > 0:
                    val = round(val + kw * (remain_s / 3600.0), 6)
            out.append(val)
        else:
            p = planned_q15[i] if i < len(planned_q15) else 0.0
            out.append(round(float(p), 6))
    return out


def measured_day_has_coverage(date_str: str) -> bool:
    return any(get_covered_q15(date_str))


def _maybe_begin_new_session(
    state: dict[str, Any],
    *,
    is_charging: bool,
    session_start: datetime | None,
    duration: timedelta | None,
    now: datetime,
) -> None:
    if not is_charging:
        return
    if session_start is None:
        session_start = now
    stored = _parse_iso(state.get("session_start_at"))
    if stored is None:
        completed = state.get("last_completed_session")
        prev_end = (
            _parse_iso(completed.get("ended_at"))
            if isinstance(completed, dict)
            else None
        )
        if (
            prev_end is not None
            and session_start < prev_end - timedelta(minutes=5)
        ):
            log.warning(
                "Feyree Ctime start %s before last finalized end %s; not tracking session",
                session_start.isoformat(),
                prev_end.isoformat(),
            )
            return
        state["session_start_at"] = session_start.isoformat()
        state["backfill_epoch"] = None
        state["backfill_session_start"] = None
        state["backfill_completed_through"] = None
        _clear_power_stop_pending(state)
        return
    drift_s = (session_start - stored).total_seconds()
    if drift_s > 600:
        log.warning(
            "Feyree Ctime suggests new session start without finalize; "
            "keeping tracked start %s (Ctime start %s)",
            stored.isoformat(),
            session_start.isoformat(),
        )
    elif drift_s < -60:
        log.warning(
            "Feyree Ctime regressed without finalize; keeping start %s",
            stored.isoformat(),
        )


def _clear_power_stop_pending(state: dict[str, Any]) -> None:
    state["consecutive_idle_polls"] = 0
    state["power_stop_target_kwh"] = None
    state["first_idle_poll_at"] = None
    state["awaiting_completed_record_since"] = None


def _idle_polls_required_to_finalize(state: dict[str, Any]) -> int:
    if state.get("awaiting_completed_record_since"):
        return 1
    return _POWER_STOP_IDLE_POLLS


def _finalize_wallbox_session(
    state: dict[str, Any],
    *,
    now: datetime,
    target_kwh: float,
    source: str,
    signature: str,
    power_kw: float | None,
    first_idle_at: datetime | None,
) -> bool:
    session_start = _parse_iso(state.get("session_start_at"))
    if session_start is None or target_kwh <= 0.01:
        return False
    if state.get("last_finalized_signature") == signature:
        return False
    session_end, end_method = resolve_session_end_on_power_stop(
        session_start,
        target_kwh,
        observed_at=now,
        last_charging_at=_parse_iso(state.get("last_charging_poll_at")),
        first_idle_at=first_idle_at,
    )
    if session_end <= session_start:
        session_end = now
        end_method = "energy"
    session_end = round_session_end_time(session_start, session_end)
    changed = finalize_session_to_target(
        session_start,
        session_end,
        target_kwh,
        power_kw=power_kw,
        trim_through=now,
    )
    log.info(
        "Feyree session finalized: end=%s method=%s energy=%.3f kWh source=%s",
        session_end.isoformat(),
        end_method,
        target_kwh,
        source,
    )
    completed = {
        "ended_at": session_end.isoformat(),
        "end_time_method": end_method,
        "energy_kwh": round(target_kwh, 4),
        "source": source,
        "session_start_at": session_start.isoformat(),
    }
    state["last_completed_session"] = completed
    state["last_finalized_signature"] = signature
    state["session_start_at"] = None
    _clear_power_stop_pending(state)
    state["backfill_epoch"] = None
    state["backfill_session_start"] = None
    state["backfill_completed_through"] = None
    state["session_epoch"] = int(state.get("session_epoch") or 0) + 1
    return changed


def _maybe_finalize_on_power_stop(
    state: dict[str, Any],
    *,
    now: datetime,
    is_charging: bool,
    session_kwh: float,
    last_sess_f: float | None,
    power_kw: float | None,
) -> bool:
    if is_charging:
        if int(state.get("consecutive_idle_polls") or 0) > 0:
            _clear_power_stop_pending(state)
        return False

    session_start = _parse_iso(state.get("session_start_at"))
    if session_start is None:
        return False

    last_charging = _parse_iso(state.get("last_charging_poll_at"))
    if last_charging is None and not state.get("awaiting_completed_record_since"):
        return False

    idle_polls = int(state.get("consecutive_idle_polls") or 0) + 1
    state["consecutive_idle_polls"] = idle_polls

    if state.get("power_stop_target_kwh") is None:
        stop_kwh = session_kwh
        if last_sess_f is not None and last_sess_f > stop_kwh:
            stop_kwh = last_sess_f
        state["power_stop_target_kwh"] = round(stop_kwh, 4)
        state["first_idle_poll_at"] = now.isoformat()

    required = _idle_polls_required_to_finalize(state)
    if idle_polls < required:
        return False

    target_kwh = float(state.get("power_stop_target_kwh") or 0.0)
    if target_kwh <= 0.01:
        return False

    signature = (
        f"power_stop:{session_start.isoformat()}:{round(target_kwh, 2)}"
    )
    first_idle = _parse_iso(state.get("first_idle_poll_at")) or now
    return _finalize_wallbox_session(
        state,
        now=now,
        target_kwh=target_kwh,
        source="power_stop",
        signature=signature,
        power_kw=power_kw,
        first_idle_at=first_idle,
    )


def _seed_wallbox_dp25_baseline(state: dict[str, Any], parsed: dict[str, Any]) -> None:
    if state.get("last_seen_dp25_raw") is None:
        raw25 = parsed.get("charge_energy_once_raw")
        if raw25 is not None:
            state["last_seen_dp25_raw"] = int(raw25)


def apply_wallbox_poll(
    parsed: dict[str, Any],
    now: datetime | None = None,
    *,
    gap_seconds: float = 180.0,
) -> bool:
    del gap_seconds
    now = now or now_warsaw()
    if now.tzinfo is None:
        now = now.replace(tzinfo=WARSAW)

    parsed = enrich_parsed_wallbox(parsed)
    is_charging = bool(parsed.get("is_charging"))
    session_kwh = float(parsed.get("session_kwh") or 0.0)
    power_kw = float(parsed.get("power_kw") or 0.0)
    duration = parse_ctime_duration(parsed.get("session_duration"))
    session_start = (now - duration) if is_charging and duration is not None else None

    with _lock:
        state = _load_poll_state()
        log_dp_changes(state, parsed)
        _seed_wallbox_dp25_baseline(state, parsed)

        last_at = _parse_iso(state.get("last_poll_at"))
        last_sess = state.get("last_session_kwh")
        last_sess_f = float(last_sess) if last_sess is not None else None
        session_epoch = int(state.get("session_epoch") or 0)
        changed = False

        _maybe_begin_new_session(
            state,
            is_charging=is_charging,
            session_start=session_start,
            duration=duration,
            now=now,
        )

        if parsed.get("charge_energy_once_raw") is not None:
            state["last_seen_dp25_raw"] = int(parsed["charge_energy_once_raw"])
        session_epoch = int(state.get("session_epoch") or session_epoch)
        tracked_start = _parse_iso(state.get("session_start_at")) or session_start

        has_prior_poll = last_at is not None and last_sess_f is not None

        if is_charging and has_prior_poll:
            delta = session_kwh - last_sess_f
            if delta > 0.0005:
                changed |= distribute_energy_uniform_interval(
                    last_at, now, delta, power_kw=power_kw or None,
                )
            else:
                if delta < -0.05:
                    log.info(
                        "Feyree dp112 decreased (%.3f -> %.3f kWh); not ending session",
                        last_sess_f,
                        session_kwh,
                    )
                changed |= mark_covered_range(last_at, now)
        elif is_charging and tracked_start is not None and session_kwh > 0.01:
            changed |= _run_session_backfill(
                state,
                session_start=tracked_start,
                now=now,
                session_kwh=session_kwh,
                power_kw=power_kw or None,
                session_epoch=session_epoch,
            )
        elif last_at is not None:
            changed |= mark_covered_range(last_at, now)

        if (
            is_charging
            and tracked_start is not None
            and session_kwh > 0.01
            and state.get("session_start_at")
        ):
            stored_sess = sum_measured_energy_between(tracked_start, now)
            if session_kwh > stored_sess + 0.01:
                changed |= _reconcile_session_energy(
                    tracked_start, now, session_kwh, power_kw=power_kw or None,
                )

        changed |= _maybe_finalize_on_power_stop(
            state,
            now=now,
            is_charging=is_charging,
            session_kwh=session_kwh,
            last_sess_f=last_sess_f,
            power_kw=power_kw or None,
        )
        session_epoch = int(state.get("session_epoch") or session_epoch)

        if is_charging:
            state["last_charging_poll_at"] = now.isoformat()

        state["last_poll_at"] = now.isoformat()
        state["last_session_kwh"] = round(session_kwh, 4)
        state["session_epoch"] = session_epoch
        _save_poll_state(state)
    return changed


def record_charging_sample(
    *,
    kw: float,
    hours: float,
    now: datetime | None = None,
) -> bool:
    now = now or now_warsaw()
    if hours <= 0 or kw <= 0:
        return False
    end = now
    start = now - timedelta(hours=hours)
    return distribute_energy_on_uncovered(start, end, kw * hours, power_kw=kw)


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