"""Normalize ev.wallbox settings from Configuration tab / sa-config.yaml."""

from __future__ import annotations

from typing import Any

_DEFAULT_DEVICE_ID = "bf155fa1deb77f1dd2afnq"
_DEFAULT_SECRET_FILE = "~/.solar-smart/feyree_secret.json"
_DEFAULT_POLL_S = 45
_DEFAULT_RESCAN_S = 300


def normalize_wallbox_config(cfg: dict[str, Any]) -> None:
    ev = cfg.setdefault("ev", {})
    raw = ev.get("wallbox")
    if raw is None:
        return
    if not isinstance(raw, dict):
        ev.pop("wallbox", None)
        return

    enabled = bool(raw.get("enabled", False))
    try:
        poll_s = int(raw.get("poll_interval_s") or _DEFAULT_POLL_S)
    except (TypeError, ValueError):
        poll_s = _DEFAULT_POLL_S
    poll_s = max(15, min(poll_s, 120))

    try:
        rescan_s = int(raw.get("rescan_cooldown_s") or _DEFAULT_RESCAN_S)
    except (TypeError, ValueError):
        rescan_s = _DEFAULT_RESCAN_S
    rescan_s = max(60, min(rescan_s, 3600))

    device_id = str(raw.get("device_id") or _DEFAULT_DEVICE_ID).strip() or _DEFAULT_DEVICE_ID
    secret_file = str(raw.get("secret_file") or _DEFAULT_SECRET_FILE).strip() or _DEFAULT_SECRET_FILE
    protocol = str(raw.get("protocol_version") or "3.5").strip() or "3.5"

    ev["wallbox"] = {
        "enabled": enabled,
        "poll_interval_s": poll_s,
        "rescan_cooldown_s": rescan_s,
        "device_id": device_id,
        "secret_file": secret_file,
        "protocol_version": protocol,
    }