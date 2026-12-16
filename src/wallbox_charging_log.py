"""Parse Feyree charging-log DPs (LAN read-only) for completed-session detection."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from .influxdb import WARSAW

log = logging.getLogger(__name__)

DP25_SCALE = 100.0
SESSION_START_TOLERANCE = timedelta(minutes=25)
IDLE_NEW_SESSION_GAP = timedelta(minutes=45)
RECORD_WAIT_TIMEOUT = timedelta(hours=4)
END_DURATION_CROSSCHECK = timedelta(minutes=20)


def scaled_dp25(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        return round(float(raw) / DP25_SCALE, 4)
    except (TypeError, ValueError):
        return None


def parse_energy_kwh_string(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().lower().replace("kwh", "").replace("kw·h", "")
    m = re.search(r"[-+]?\d*\.?\d+", text)
    if not m:
        return None
    try:
        return round(float(m.group(0)), 4)
    except ValueError:
        return None


def parse_log_start_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.startswith("00-01-01"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=WARSAW)
        except ValueError:
            continue
    return None


def parse_log_end_datetime(
    value: Any,
    *,
    session_start: datetime | None = None,
) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    full = parse_log_start_datetime(text)
    if full is not None:
        return full
    dur = parse_ctime_delta(text)
    if dur is not None and session_start is not None:
        return session_start + dur
    return None


def charge_log_from_dps(dps: dict[str, Any]) -> dict[str, Any]:
    """Normalize charging-log fields from raw status DPS."""
    end_raw = dps.get("133") or dps.get("EndTime")
    return {
        "start_time_raw": dps.get("127") or dps.get("StartTime"),
        "end_time_raw": end_raw,
        "user_id": str(dps.get("128") or dps.get("UserID") or "").strip(),
        "charging_time": dps.get("129") or dps.get("ChargingTime"),
        "energy_raw": dps.get("130") or dps.get("Energy"),
        "serial": str(dps.get("131") or dps.get("SerialNo") or "").strip(),
        "page": dps.get("121"),
    }


def enrich_parsed_wallbox(parsed: dict[str, Any]) -> dict[str, Any]:
    """Add charge_energy_once and charge_log to a poll payload."""
    out = dict(parsed)
    raw = parsed.get("raw_dps") or {}
    if parsed.get("charge_log") is not None and parsed.get("charge_energy_once_raw") is not None:
        return out
    dp25 = raw.get("25") if raw else parsed.get("charge_energy_once_raw")
    once_kwh = scaled_dp25(dp25)
    log_rec = dict(parsed["charge_log"]) if parsed.get("charge_log") else (
        charge_log_from_dps(raw) if raw else {}
    )
    if dp25 is not None:
        out["charge_energy_once_raw"] = int(float(dp25))
    if once_kwh is not None:
        out["charge_energy_once_kwh"] = once_kwh
    out["charge_log"] = log_rec
    out.setdefault("charge_log_page", log_rec.get("page"))
    return out


def log_record_signature(record: dict[str, Any]) -> str:
    return "|".join([
        str(record.get("start_time_raw") or ""),
        str(record.get("user_id") or ""),
        str(record.get("charging_time") or ""),
        str(record.get("energy_raw") or ""),
        str(record.get("serial") or ""),
    ])


def is_junk_log_record(record: dict[str, Any]) -> bool:
    start_raw = str(record.get("start_time_raw") or "")
    if start_raw.startswith("00-01-01"):
        return True
    e = parse_energy_kwh_string(record.get("energy_raw"))
    if e is not None and e <= 0.01:
        if not start_raw or start_raw.startswith("00"):
            return True
    return False


def log_record_trusted_for_session(
    record: dict[str, Any] | None,
    session_start: datetime,
) -> bool:
    """Non-junk log row whose start time matches the tracked session."""
    if not record or is_junk_log_record(record):
        return False
    rec_start = parse_log_start_datetime(record.get("start_time_raw"))
    if rec_start is None:
        return False
    return (
        abs((rec_start - session_start).total_seconds())
        <= SESSION_START_TOLERANCE.total_seconds()
    )


def record_energy_kwh(
    record: dict[str, Any],
    *,
    charge_energy_once_kwh: float | None,
) -> float | None:
    from_log = parse_energy_kwh_string(record.get("energy_raw"))
    if from_log is not None and from_log > 0.01:
        return from_log
    if charge_energy_once_kwh is not None and charge_energy_once_kwh > 0.01:
        return charge_energy_once_kwh
    return None


def log_record_matches_session(
    record: dict[str, Any],
    *,
    session_start: datetime,
    session_end: datetime | None = None,
    reference_end: datetime | None = None,
) -> bool:
    if is_junk_log_record(record):
        return False
    rec_start = parse_log_start_datetime(record.get("start_time_raw"))
    if rec_start is None:
        return False
    if abs((rec_start - session_start).total_seconds()) > SESSION_START_TOLERANCE.total_seconds():
        return False
    ref_end = reference_end or session_end
    if ref_end is not None:
        dur = parse_ctime_delta(record.get("charging_time"))
        if dur is not None:
            expected = ref_end - session_start
            if abs((dur - expected).total_seconds()) > SESSION_START_TOLERANCE.total_seconds():
                return False
    energy = parse_energy_kwh_string(record.get("energy_raw"))
    if energy is None or energy <= 0.01:
        return False
    return True


def parse_ctime_delta(value: Any) -> timedelta | None:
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


_WATCH_DP_KEYS = (
    "25", "101", "112", "120", "121", "127", "128", "129", "130", "131",
)


def watch_values_from_parsed(parsed: dict[str, Any]) -> dict[str, Any]:
    raw = parsed.get("raw_dps") or {}
    out: dict[str, Any] = {}
    for key in _WATCH_DP_KEYS:
        val = raw.get(key)
        if val is None and key == "25":
            val = parsed.get("charge_energy_once_raw")
        if val is None and key == "101":
            val = parsed.get("device_state")
        if val is None and key == "112":
            sk = parsed.get("session_kwh")
            val = round(sk * 10) if sk is not None else None
        if val is None and key == "120":
            val = parsed.get("session_duration")
        if val is None and key == "121":
            val = parsed.get("charge_log_page")
        log_rec = parsed.get("charge_log") or {}
        mapping = {
            "127": "start_time_raw",
            "128": "user_id",
            "129": "charging_time",
            "130": "energy_raw",
            "131": "serial",
        }
        if key in mapping and val is None:
            val = log_rec.get(mapping[key])
        if val is not None:
            out[key] = val
    return out


def log_dp_changes(state: dict[str, Any], parsed: dict[str, Any]) -> None:
    current = watch_values_from_parsed(parsed)
    prev = state.get("last_logged_dps") or {}
    for key, val in current.items():
        if prev.get(key) != val:
            log.info("Feyree wallbox DP %s changed to %r", key, val)
    if current:
        state["last_logged_dps"] = current