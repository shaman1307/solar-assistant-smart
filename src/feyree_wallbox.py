"""Read-only Feyree EV wallbox via Tuya LAN (tinytuya). No writes/commands."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .ev_measured import CHARGING_DP_STATES, apply_wallbox_poll
from .wallbox_charging_log import charge_log_from_dps, scaled_dp25
from .influxdb import now_warsaw
from .sqlite_store import get_meta_value, set_meta_value

log = logging.getLogger(__name__)

_SCALE_DIVISOR = 10.0
_DEFAULT_DEVICE_ID = "bf155fa1deb77f1dd2afnq"
_DEFAULT_SECRET_PATH = Path.home() / ".solar-smart" / "feyree_secret.json"
_DEFAULT_POLL_S = 45
CHARGE_RECORD_CHECK_INTERVAL_S = 900
_DEFAULT_RESCAN_COOLDOWN_S = 300
_META_IP_KEY = "feyree_device_ip"
_META_VERSION_KEY = "feyree_device_version"
_VERSION_FALLBACKS = (3.5, 3.4, 3.3)

_lock = threading.Lock()
_last_live: dict[str, Any] | None = None
_last_success_ip_at: float | None = None

# Test hooks
_device_factory: Callable[..., Any] | None = None
_scan_devices: Callable[[], dict[str, Any]] | None = None


def get_last_live_state() -> dict[str, Any] | None:
    if _last_live is None:
        return None
    return dict(_last_live)


def _wallbox_cfg(cfg: dict) -> dict[str, Any] | None:
    wb = (cfg.get("ev") or {}).get("wallbox")
    if not isinstance(wb, dict) or not wb.get("enabled"):
        return None
    return wb


def wallbox_enabled(cfg: dict) -> bool:
    return _wallbox_cfg(cfg) is not None


def poll_interval_s(cfg: dict) -> int:
    wb = _wallbox_cfg(cfg) or {}
    try:
        v = int(wb.get("poll_interval_s") or _DEFAULT_POLL_S)
    except (TypeError, ValueError):
        v = _DEFAULT_POLL_S
    return max(15, min(v, 3600))


def charge_record_check_interval_s(cfg: dict) -> int:
    """Minimum LAN interval for dp25 + charging-log (session-end) checks."""
    del cfg
    return CHARGE_RECORD_CHECK_INTERVAL_S


def needs_charge_record_poll_job(cfg: dict) -> bool:
    """Extra read-only job when main poll interval is slower than 15 minutes."""
    return poll_interval_s(cfg) > CHARGE_RECORD_CHECK_INTERVAL_S


def _secret_path(cfg: dict) -> Path:
    wb = _wallbox_cfg(cfg) or {}
    raw = str(wb.get("secret_file") or _DEFAULT_SECRET_PATH).strip()
    return Path(os.path.expanduser(raw))


def _device_id(cfg: dict, secrets: dict[str, Any]) -> str:
    wb = _wallbox_cfg(cfg) or {}
    cfg_id = str(wb.get("device_id") or "").strip()
    if cfg_id:
        return cfg_id
    file_id = str(secrets.get("device_id") or "").strip()
    if file_id:
        return file_id
    return _DEFAULT_DEVICE_ID


def _parse_version(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _cached_protocol_version() -> float | None:
    return _parse_version(get_meta_value(_META_VERSION_KEY))


def _protocol_version_candidates(secrets: dict[str, Any]) -> list[float]:
    """Order: SQLite meta cache, legacy file version, then 3.5 / 3.4 / 3.3."""
    out: list[float] = []
    for candidate in (
        _cached_protocol_version(),
        secrets.get("_legacy_version"),
        *_VERSION_FALLBACKS,
    ):
        if candidate is not None and candidate not in out:
            out.append(candidate)
    return out or list(_VERSION_FALLBACKS)


def _normalize_secret_payload(data: dict[str, Any], *, local_key: str) -> dict[str, Any]:
    """Required keys only; extra JSON keys are ignored (legacy ip/version read silently)."""
    out: dict[str, Any] = {"local_key": local_key}
    dev = data.get("device_id")
    if dev is not None and str(dev).strip():
        out["device_id"] = str(dev).strip()
    legacy_ip = data.get("ip")
    if legacy_ip and str(legacy_ip).strip():
        out["_legacy_ip"] = str(legacy_ip).strip()
    legacy_ver = _parse_version(data.get("version"))
    if legacy_ver is not None:
        out["_legacy_version"] = legacy_ver
    return out


def load_secrets(cfg: dict) -> dict[str, Any] | None:
    """Local key from env or secret JSON ``{device_id, local_key}``. Never log the key."""
    path = _secret_path(cfg)
    file_data: dict[str, Any] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                file_data = raw
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Feyree secret file unreadable: %s", exc)
            return None

    env_key = os.environ.get("FEYREE_LOCAL_KEY", "").strip()
    key = env_key or str(file_data.get("local_key") or "").strip()
    if not key:
        if not path.is_file():
            log.debug("Feyree wallbox secret file missing: %s", path)
        else:
            log.warning("Feyree secret file has no local_key")
        return None
    return _normalize_secret_payload(file_data, local_key=key)


def _scaled_int(raw: Any, *, scale: int = 1) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw) / (_SCALE_DIVISOR ** scale)
    except (TypeError, ValueError):
        return None


def parse_status_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Map raw tinytuya DPS dict to normalized wallbox state."""
    state = payload.get("101") or payload.get("DeviceState")
    if isinstance(state, bytes):
        state = state.decode("utf-8", errors="replace")
    state_str = str(state) if state is not None else ""

    kw = _scaled_int(payload.get("109"), scale=1)
    kwh_session = _scaled_int(payload.get("112"), scale=1)
    temp_c = _scaled_int(payload.get("110"), scale=1)

    currents = {
        "a": _scaled_int(payload.get("105"), scale=1),
        "b": _scaled_int(payload.get("106"), scale=1),
        "c": _scaled_int(payload.get("107"), scale=1),
    }
    voltages = {
        "a": _scaled_int(payload.get("102"), scale=1),
        "b": _scaled_int(payload.get("103"), scale=1),
        "c": _scaled_int(payload.get("104"), scale=1),
    }

    is_charging = state_str in CHARGING_DP_STATES or (
        kw is not None and kw > 0.2 and state_str in ("charing", "wait_charing")
    )

    raw_dps = {str(k): v for k, v in payload.items()}
    charge_log = charge_log_from_dps(payload)
    dp25_raw = payload.get("25")
    once_kwh = scaled_dp25(dp25_raw)

    return {
        "device_state": state_str,
        "is_charging": bool(is_charging),
        "power_kw": round(kw, 2) if kw is not None else None,
        "session_kwh": round(kwh_session, 2) if kwh_session is not None else None,
        "session_duration": payload.get("120") or payload.get("Ctime"),
        "phase": payload.get("108"),
        "temperature_c": round(temp_c, 1) if temp_c is not None else None,
        "currents_a": currents,
        "voltages_v": voltages,
        "charge_energy_once_raw": int(float(dp25_raw)) if dp25_raw is not None else None,
        "charge_energy_once_kwh": once_kwh,
        "charge_log": charge_log,
        "charge_log_page": charge_log.get("page"),
        "raw_dps": raw_dps,
    }


@dataclass
class _PollOutcome:
    ok: bool
    parsed: dict[str, Any] | None = None
    error: str | None = None
    used_ip: str | None = None
    rescan_used: bool = False


def _create_device(
    *,
    device_id: str,
    ip: str,
    local_key: str,
    version: float,
):
    if _device_factory is not None:
        return _device_factory(
            device_id=device_id, ip=ip, local_key=local_key, version=version,
        )
    import tinytuya

    dev = tinytuya.Device(device_id, ip, local_key, version=version)
    return dev


def _lan_scan(device_id: str) -> dict[str, Any] | None:
    if _scan_devices is not None:
        found = _scan_devices()
    else:
        import tinytuya

        found = tinytuya.deviceScan(False)
    if not isinstance(found, dict):
        return None
    for key, meta in found.items():
        if not isinstance(meta, dict):
            continue
        dev_id = str(meta.get("gwId") or meta.get("id") or key or "")
        if dev_id == device_id:
            ip = meta.get("ip") or key
            if ip:
                return {
                    "ip": str(ip),
                    "version": _parse_version(meta.get("version")),
                }
    return None


def _cached_ip() -> str | None:
    ip = get_meta_value(_META_IP_KEY)
    return str(ip).strip() if ip else None


def _persist_lan_cache(ip: str, version: float | None) -> None:
    set_meta_value(_META_IP_KEY, ip)
    if version is not None:
        set_meta_value(_META_VERSION_KEY, str(version))


def _remember_protocol_version(version: float) -> None:
    if _cached_protocol_version() == version:
        return
    set_meta_value(_META_VERSION_KEY, str(version))


def _rescan_allowed(cooldown_s: int) -> bool:
    raw = get_meta_value("feyree_last_rescan_ts")
    if not raw:
        return True
    try:
        last = float(raw)
    except ValueError:
        return True
    return (time.time() - last) >= cooldown_s


def _mark_rescan() -> None:
    set_meta_value("feyree_last_rescan_ts", str(time.time()))


def _read_status(
    *,
    device_id: str,
    ip: str,
    local_key: str,
    version: float,
) -> dict[str, Any]:
    dev = _create_device(
        device_id=device_id, ip=ip, local_key=local_key, version=version,
    )
    # Read-only: status() only — never set_value / set_status / turn_on / turn_off.
    payload = dev.status()
    if not isinstance(payload, dict):
        raise RuntimeError(f"unexpected status payload type: {type(payload).__name__}")
    if payload.get("Error"):
        raise RuntimeError(str(payload.get("Error")))
    dps = payload.get("dps")
    if isinstance(dps, dict) and dps:
        return dps
    if "101" in payload or "109" in payload:
        return payload
    raise RuntimeError("empty DPS in status response")


def _read_status_with_version_fallback(
    *,
    device_id: str,
    ip: str,
    local_key: str,
    secrets: dict[str, Any],
) -> tuple[dict[str, Any], float]:
    last_exc: Exception | None = None
    for version in _protocol_version_candidates(secrets):
        try:
            dps = _read_status(
                device_id=device_id, ip=ip, local_key=local_key, version=version,
            )
            _remember_protocol_version(version)
            return dps, version
        except Exception as exc:
            last_exc = exc
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("no protocol version candidates")


def _resolve_ip(
    cfg: dict,
    *,
    device_id: str,
    secrets: dict[str, Any],
    force_rescan: bool = False,
) -> tuple[str | None, bool]:
    wb = _wallbox_cfg(cfg) or {}
    try:
        cooldown = int(wb.get("rescan_cooldown_s") or _DEFAULT_RESCAN_COOLDOWN_S)
    except (TypeError, ValueError):
        cooldown = _DEFAULT_RESCAN_COOLDOWN_S

    candidates: list[str] = []
    for raw in (_cached_ip(), secrets.get("_legacy_ip"), wb.get("ip")):
        if raw and str(raw).strip() and str(raw).strip() not in candidates:
            candidates.append(str(raw).strip())

    if not force_rescan:
        for ip in candidates:
            return ip, False

    if not _rescan_allowed(cooldown):
        return (candidates[0] if candidates else None), False

    _mark_rescan()
    found = _lan_scan(device_id)
    if found and found.get("ip"):
        _persist_lan_cache(str(found["ip"]), found.get("version"))
        return str(found["ip"]), True
    return (candidates[0] if candidates else None), True


def poll_wallbox_once(cfg: dict) -> dict[str, Any]:
    """Single read-only poll. Safe when disabled or misconfigured."""
    wb = _wallbox_cfg(cfg)
    if wb is None:
        return {"enabled": False, "ok": False}

    secrets = load_secrets(cfg)
    if secrets is None:
        return {
            "enabled": True,
            "ok": False,
            "error": "secrets_not_configured",
        }

    device_id = _device_id(cfg, secrets)
    local_key = str(secrets["local_key"])
    now = now_warsaw()

    outcome: _PollOutcome | None = None
    with _lock:
        ip, _ = _resolve_ip(cfg, device_id=device_id, secrets=secrets, force_rescan=False)
        if not ip:
            ip, _ = _resolve_ip(cfg, device_id=device_id, secrets=secrets, force_rescan=True)
        if not ip:
            return {"enabled": True, "ok": False, "error": "no_ip"}

        try:
            dps, _version = _read_status_with_version_fallback(
                device_id=device_id,
                ip=ip,
                local_key=local_key,
                secrets=secrets,
            )
            parsed = parse_status_payload(dps)
            global _last_success_ip_at
            _last_success_ip_at = time.time()
            _persist_lan_cache(ip, _version)
            outcome = _PollOutcome(ok=True, parsed=parsed, used_ip=ip)
        except Exception as exc:
            log.info("Feyree wallbox read failed at %s: %s", ip, exc)
            ip2, rescanned = _resolve_ip(
                cfg, device_id=device_id, secrets=secrets, force_rescan=True,
            )
            if ip2 and ip2 != ip:
                try:
                    dps, _version = _read_status_with_version_fallback(
                        device_id=device_id,
                        ip=ip2,
                        local_key=local_key,
                        secrets=secrets,
                    )
                    parsed = parse_status_payload(dps)
                    outcome = _PollOutcome(
                        ok=True, parsed=parsed, used_ip=ip2, rescan_used=rescanned,
                    )
                except Exception as exc2:
                    return {
                        "enabled": True,
                        "ok": False,
                        "error": str(exc2),
                        "ip": ip2,
                        "rescan": rescanned,
                    }
            if outcome is None:
                return {
                    "enabled": True,
                    "ok": False,
                    "error": str(exc),
                    "ip": ip,
                    "rescan": ip2 is not None and rescanned,
                }

    assert outcome and outcome.parsed is not None
    parsed = outcome.parsed
    parsed["polled_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
    parsed["ip"] = outcome.used_ip

    gap_s = float(max(poll_interval_s(cfg) * 2, 180))
    energy_changed = apply_wallbox_poll(parsed, now=now, gap_seconds=gap_s)

    global _last_live
    _last_live = parsed

    from .ev_measured import prune_measured_history

    prune_measured_history(cfg)

    return {
        "enabled": True,
        "ok": True,
        "live": parsed,
        "energy_recorded": energy_changed,
        "ip": outcome.used_ip,
        "rescan": outcome.rescan_used,
        "forecast_refresh": energy_changed,
    }


def wallbox_api_section(cfg: dict) -> dict[str, Any]:
    """Summary for /api/ev-charging (no secrets)."""
    wb = _wallbox_cfg(cfg)
    if wb is None:
        return {"enabled": False}
    today = now_warsaw().strftime("%Y-%m-%d")
    from .ev_measured import get_measured_energy_q15, get_measured_power_kw_q15

    measured_kwh = round(sum(get_measured_energy_q15(today)), 2)
    from .ev_measured import last_completed_wallbox_session

    live = get_last_live_state()
    return {
        "enabled": True,
        "configured": load_secrets(cfg) is not None,
        "poll_interval_s": poll_interval_s(cfg),
        "device_id": _device_id(cfg, load_secrets(cfg) or {}),
        "cached_ip": _cached_ip(),
        "cached_protocol_version": _cached_protocol_version(),
        "live": live,
        "last_completed_session": last_completed_wallbox_session(),
        "charge_record_check_interval_s": charge_record_check_interval_s(cfg),
        "today_measured_kwh": measured_kwh,
        "today_measured_q15_kwh": get_measured_energy_q15(today),
        "today_measured_q15_kw": get_measured_power_kw_q15(today),
    }