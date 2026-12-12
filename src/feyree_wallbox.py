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

from .ev_measured import CHARGING_DP_STATES, record_charging_sample
from .influxdb import now_warsaw
from .sqlite_store import get_meta_value, set_meta_value

log = logging.getLogger(__name__)

_SCALE_DIVISOR = 10.0
_DEFAULT_DEVICE_ID = "bf155fa1deb77f1dd2afnq"
_DEFAULT_SECRET_PATH = Path.home() / ".solar-smart" / "feyree_secret.json"
_DEFAULT_POLL_S = 45
_DEFAULT_RESCAN_COOLDOWN_S = 300
_META_IP_KEY = "feyree_device_ip"
_META_VERSION_KEY = "feyree_device_version"
_VERSION_FALLBACKS = (3.5, 3.4, 3.3)

_lock = threading.Lock()
_last_live: dict[str, Any] | None = None
_last_poll_at: datetime | None = None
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
    return max(15, min(v, 120))


def _secret_path(cfg: dict) -> Path:
    wb = _wallbox_cfg(cfg) or {}
    raw = str(wb.get("secret_file") or _DEFAULT_SECRET_PATH).strip()
    return Path(os.path.expanduser(raw))


def _device_id(cfg: dict, secrets: dict[str, Any]) -> str:
    wb = _wallbox_cfg(cfg) or {}
    return str(secrets.get("device_id") or wb.get("device_id") or _DEFAULT_DEVICE_ID)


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
    """Order: SQLite cache, secret file, then common Tuya LAN versions."""
    out: list[float] = []
    for candidate in (
        _cached_protocol_version(),
        _parse_version(secrets.get("version")),
        *_VERSION_FALLBACKS,
    ):
        if candidate is not None and candidate not in out:
            out.append(candidate)
    return out or list(_VERSION_FALLBACKS)


def load_secrets(cfg: dict) -> dict[str, Any] | None:
    """Local key from env or secret file. Never log the key."""
    env_key = os.environ.get("FEYREE_LOCAL_KEY", "").strip()
    if env_key:
        path = _secret_path(cfg)
        file_data: dict[str, Any] = {}
        if path.is_file():
            try:
                file_data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                file_data = {}
        return {
            "local_key": env_key,
            "device_id": file_data.get("device_id"),
            "ip": file_data.get("ip"),
            "version": file_data.get("version"),
        }
    path = _secret_path(cfg)
    if not path.is_file():
        log.debug("Feyree wallbox secret file missing: %s", path)
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Feyree secret file unreadable: %s", exc)
        return None
    key = str(data.get("local_key") or "").strip()
    if not key:
        log.warning("Feyree secret file has no local_key")
        return None
    return data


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
        "raw_dps": {str(k): v for k, v in payload.items()},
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


def _persist_lan_cache(
    ip: str,
    version: float | None,
    secrets_path: Path,
    secrets: dict[str, Any],
) -> None:
    set_meta_value(_META_IP_KEY, ip)
    secrets["ip"] = ip
    if version is not None:
        set_meta_value(_META_VERSION_KEY, str(version))
        secrets["version"] = version
    try:
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        secrets_path.write_text(
            json.dumps(secrets, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        log.debug("Could not write cached LAN discovery to secret file: %s", exc)


def _remember_protocol_version(
    version: float,
    secrets_path: Path,
    secrets: dict[str, Any],
) -> None:
    if _cached_protocol_version() == version and secrets.get("version") == version:
        return
    set_meta_value(_META_VERSION_KEY, str(version))
    secrets["version"] = version
    try:
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        secrets_path.write_text(
            json.dumps(secrets, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        log.debug("Could not write protocol version to secret file: %s", exc)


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
    secrets_path: Path,
) -> tuple[dict[str, Any], float]:
    last_exc: Exception | None = None
    for version in _protocol_version_candidates(secrets):
        try:
            dps = _read_status(
                device_id=device_id, ip=ip, local_key=local_key, version=version,
            )
            _remember_protocol_version(version, secrets_path, secrets)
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

    secret_path = _secret_path(cfg)
    candidates: list[str] = []
    for raw in (secrets.get("ip"), _cached_ip(), wb.get("ip")):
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
        _persist_lan_cache(
            str(found["ip"]),
            found.get("version"),
            secret_path,
            secrets,
        )
        return str(found["ip"]), True
    return (candidates[0] if candidates else None), True


def _integrate_power(
    *,
    is_charging: bool,
    power_kw: float | None,
    now: datetime,
) -> bool:
    global _last_poll_at
    changed = False
    if _last_poll_at is not None and is_charging and power_kw and power_kw > 0:
        delta_h = (now - _last_poll_at).total_seconds() / 3600.0
        if 0 < delta_h < 0.5:
            if record_charging_sample(kw=power_kw, hours=delta_h, now=now):
                changed = True
    _last_poll_at = now
    return changed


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
    secret_path = _secret_path(cfg)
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
                secrets_path=secret_path,
            )
            parsed = parse_status_payload(dps)
            global _last_success_ip_at
            _last_success_ip_at = time.time()
            _persist_lan_cache(ip, _version, secret_path, secrets)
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
                        secrets_path=secret_path,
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

    energy_changed = _integrate_power(
        is_charging=bool(parsed.get("is_charging")),
        power_kw=parsed.get("power_kw"),
        now=now,
    )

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
    live = get_last_live_state()
    return {
        "enabled": True,
        "configured": load_secrets(cfg) is not None,
        "poll_interval_s": poll_interval_s(cfg),
        "device_id": _device_id(cfg, load_secrets(cfg) or {}),
        "cached_ip": _cached_ip(),
        "cached_protocol_version": _cached_protocol_version(),
        "live": live,
        "today_measured_kwh": measured_kwh,
        "today_measured_q15_kwh": get_measured_energy_q15(today),
        "today_measured_q15_kw": get_measured_power_kw_q15(today),
    }