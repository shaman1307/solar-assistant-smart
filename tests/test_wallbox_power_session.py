"""Wallbox sessions follow polled power; energy is the counter increment."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.ev_measured import (
    apply_wallbox_poll,
    get_measured_energy_q15,
    last_completed_wallbox_session,
    sum_measured_energy_between,
)
from src.feyree_wallbox import parse_status_payload
from src.sqlite_store import get_meta_value, set_meta_value

WARSAW = ZoneInfo("Europe/Warsaw")


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)


def _dt(h, mi, s=0, day=25):
    return datetime(2026, 12, day, h, mi, s, tzinfo=WARSAW)


def _poll(*, power_kw: float, session_kwh: float, duration: str = "06:00:00"):
    return {
        "is_charging": power_kw > 0,
        "power_kw": power_kw,
        "session_kwh": session_kwh,
        "session_duration": duration,
        "device_state": "charing" if power_kw > 0 else "connect",
    }


def test_parse_status_charging_follows_power_not_device_state():
    idle = parse_status_payload({"101": "charing", "109": 0, "112": 428})
    assert idle["is_charging"] is False
    charging = parse_status_payload({"101": "charing", "109": 71, "112": 430})
    assert charging["is_charging"] is True


def test_counter_increment_written_only_while_power_positive(sqlite_db):
    apply_wallbox_poll(_poll(power_kw=0.0, session_kwh=42.8), now=_dt(21, 58))
    apply_wallbox_poll(_poll(power_kw=7.1, session_kwh=42.8), now=_dt(22, 0))
    apply_wallbox_poll(_poll(power_kw=7.1, session_kwh=43.0), now=_dt(22, 2))

    energy = get_measured_energy_q15("2026-12-25")
    assert sum(energy[64:88]) == pytest.approx(0.0, abs=0.001)
    assert sum_measured_energy_between(_dt(22, 0), _dt(22, 2)) == pytest.approx(0.2, abs=0.02)
    state = json.loads(get_meta_value("feyree_poll_state"))
    assert state["session_start_at"] == _dt(22, 0).isoformat()


def test_leftover_session_counter_is_not_spread_back_to_ctime_start(sqlite_db):
    """Cable stayed plugged; wallbox counter still holds the morning total."""
    apply_wallbox_poll(
        _poll(power_kw=0.0, session_kwh=42.8, duration="00:00:00"),
        now=_dt(16, 0),
    )
    apply_wallbox_poll(
        _poll(power_kw=7.1, session_kwh=42.8, duration="06:00:00"),
        now=_dt(22, 0),
    )
    energy = get_measured_energy_q15("2026-12-25")
    assert sum(energy[64:88]) == pytest.approx(0.0, abs=0.001)
    assert sum(energy[88:92]) == pytest.approx(0.0, abs=0.001)


def test_first_zero_power_poll_ends_session(sqlite_db):
    apply_wallbox_poll(_poll(power_kw=7.0, session_kwh=10.0), now=_dt(22, 0))
    apply_wallbox_poll(_poll(power_kw=7.0, session_kwh=10.4), now=_dt(22, 2))
    apply_wallbox_poll(_poll(power_kw=0.0, session_kwh=10.4), now=_dt(22, 4))

    done = last_completed_wallbox_session()
    assert done is not None
    assert done["ended_at"] == _dt(22, 4).isoformat()
    assert done["energy_kwh"] == pytest.approx(0.4, abs=0.02)
    state = json.loads(get_meta_value("feyree_poll_state"))
    assert state.get("session_start_at") is None


def test_power_resume_after_zero_starts_new_session(sqlite_db):
    apply_wallbox_poll(_poll(power_kw=7.0, session_kwh=5.0), now=_dt(3, 50))
    apply_wallbox_poll(_poll(power_kw=7.0, session_kwh=5.3), now=_dt(3, 52))
    apply_wallbox_poll(_poll(power_kw=0.0, session_kwh=5.3), now=_dt(4, 0))
    first = last_completed_wallbox_session()
    assert first is not None
    assert first["session_start_at"] == _dt(3, 50).isoformat()

    apply_wallbox_poll(_poll(power_kw=7.1, session_kwh=5.3), now=_dt(22, 0))
    apply_wallbox_poll(_poll(power_kw=7.1, session_kwh=5.5), now=_dt(22, 2))
    state = json.loads(get_meta_value("feyree_poll_state"))
    assert state["session_start_at"] == _dt(22, 0).isoformat()
    assert sum(get_measured_energy_q15("2026-12-25")[16:88]) == pytest.approx(0.0, abs=0.001)
    assert sum_measured_energy_between(_dt(22, 0), _dt(22, 2)) == pytest.approx(0.2, abs=0.02)


def test_idle_counter_does_not_write_energy_when_power_zero(sqlite_db):
    set_meta_value(
        "feyree_poll_state",
        json.dumps({
            "last_poll_at": _dt(16, 0).isoformat(),
            "last_session_kwh": 42.8,
            "session_epoch": 1,
        }),
    )
    apply_wallbox_poll(_poll(power_kw=0.0, session_kwh=42.8), now=_dt(16, 2))
    assert sum(get_measured_energy_q15("2026-12-25")) == pytest.approx(0.0, abs=0.001)
