"""Session end is driven by charge_energy_once (dp25) and charging-log DPs, not dp112."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.ev_measured import (
    apply_wallbox_poll,
    get_measured_energy_q15,
    last_completed_wallbox_session,
    sum_measured_energy_between,
)

WARSAW = ZoneInfo("Europe/Warsaw")


def _dt(y, m, d, h, mi, s=0):
    return datetime(y, m, d, h, mi, s, tzinfo=WARSAW)


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)


def _poll_payload(**kw):
    base = {
        "is_charging": True,
        "power_kw": 7.0,
        "charge_energy_once_raw": 2899,
        "charge_log": {
            "start_time_raw": "00-01-01 01:00:15",
            "user_id": "X",
            "charging_time": "00:00:14",
            "energy_raw": "  0.0kWh",
            "serial": "U01",
        },
    }
    base.update(kw)
    return base


def test_first_poll_with_existing_dp25_does_not_end_session(sqlite_db):
    start = _dt(2026, 12, 16, 22, 0, 1)
    apply_wallbox_poll(
        _poll_payload(
            session_kwh=1.8,
            session_duration="00:15:00",
            charge_energy_once_raw=2899,
        ),
        now=start.replace(minute=15),
    )
    completed = last_completed_wallbox_session()
    assert completed is None


def test_dp25_change_finalizes_session_sum(sqlite_db):
    start = _dt(2026, 12, 16, 22, 0, 1)
    mid = _dt(2026, 12, 17, 0, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=12.0, session_duration="02:00:00"),
        now=mid,
    )
    energy_before = sum_measured_energy_between(start, mid)
    assert energy_before == pytest.approx(12.0, abs=0.3)

    end = _dt(2026, 12, 17, 0, 8)
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=1430,
            charge_energy_once_kwh=14.3,
        ),
        now=end,
    )
    total = sum_measured_energy_between(start, end)
    assert total == pytest.approx(14.3, abs=0.15)
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["energy_kwh"] == pytest.approx(14.3, abs=0.01)
    assert done["source"] == "charge_energy_once"


def test_log_record_match_finalizes(sqlite_db):
    start = _dt(2026, 12, 10, 22, 0, 0)
    end = _dt(2026, 12, 10, 23, 30)
    apply_wallbox_poll(
        _poll_payload(
            session_kwh=9.0,
            session_duration="01:30:00",
            charge_energy_once_raw=2899,
        ),
        now=end,
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=900,
            charge_log={
                "start_time_raw": "2026-12-10 22:00:00",
                "charging_time": "01:30:00",
                "energy_raw": "  9.0kWh",
                "serial": "U02",
            },
        ),
        now=end.replace(minute=31),
    )
    assert sum_measured_energy_between(start, end) == pytest.approx(9.0, abs=0.15)


def test_finalize_idempotent_after_restart(sqlite_db):
    import json
    from src.sqlite_store import get_meta_value

    start = _dt(2026, 12, 10, 20, 0)
    end = _dt(2026, 12, 10, 21, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=5.0, session_duration="01:00:00"),
        now=end,
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=500,
        ),
        now=end.replace(minute=5),
    )
    raw = get_meta_value("feyree_poll_state")
    state = json.loads(raw)
    energy_once = sum_measured_energy_between(start, end)

    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=500,
        ),
        now=end.replace(minute=10),
    )
    assert sum_measured_energy_between(start, end) == pytest.approx(energy_once, abs=0.02)
    assert json.loads(get_meta_value("feyree_poll_state"))["last_finalized_signature"] == state[
        "last_finalized_signature"
    ]


def test_midnight_finalize_splits_days(sqlite_db):
    start = _dt(2026, 12, 11, 23, 30)
    apply_wallbox_poll(
        _poll_payload(session_kwh=2.0, session_duration="00:30:00"),
        now=_dt(2026, 12, 12, 0, 0),
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=350,
            charge_log={
                "start_time_raw": "2026-12-11 23:30:00",
                "charging_time": "00:45:00",
                "energy_raw": "  3.5kWh",
                "serial": "MID",
            },
        ),
        now=_dt(2026, 12, 12, 0, 15),
    )
    y = sum(get_measured_energy_q15("2026-12-11"))
    t = sum(get_measured_energy_q15("2026-12-12"))
    assert y + t == pytest.approx(3.5, abs=0.2)