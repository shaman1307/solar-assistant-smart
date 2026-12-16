"""Session end is driven by charge_energy_once (dp25) and charging-log DPs, not dp112."""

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


def test_completed_record_with_explicit_end_time(sqlite_db):
    start = _dt(2026, 12, 10, 18, 0)
    recorded_end = _dt(2026, 12, 10, 19, 30)
    apply_wallbox_poll(
        _poll_payload(session_kwh=8.0, session_duration="01:30:00"),
        now=recorded_end,
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=800,
            charge_log={
                "start_time_raw": "2026-12-10 18:00:00",
                "end_time_raw": "2026-12-10 19:30:00",
                "charging_time": "01:30:00",
                "energy_raw": "  8.0kWh",
                "serial": "END1",
            },
        ),
        now=recorded_end.replace(minute=35),
    )
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["end_time_method"] == "record"
    assert done["ended_at"].startswith("2026-12-10T19:30")


def test_energy_based_end_trims_tail_after_computed_end(sqlite_db):
    start = _dt(2026, 12, 10, 20, 0)
    stop = _dt(2026, 12, 10, 22, 0)
    tail = _dt(2026, 12, 10, 22, 30)
    apply_wallbox_poll(
        _poll_payload(session_kwh=14.0, session_duration="02:00:00"),
        now=stop,
    )
    energy = get_measured_energy_q15("2026-12-10")
    assert sum(energy) > 10.0
    apply_wallbox_poll(
        _poll_payload(
            is_charging=True,
            session_kwh=14.5,
            session_duration="02:30:00",
            charge_energy_once_raw=2899,
        ),
        now=tail,
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=1430,
        ),
        now=tail.replace(minute=35),
    )
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["end_time_method"] in ("energy", "duration", "record")
    total = sum_measured_energy_between(start, tail)
    assert total == pytest.approx(14.3, abs=0.25)


def test_record_appears_long_after_charging_stopped(sqlite_db):
    start = _dt(2026, 12, 16, 22, 0, 1)
    stop = _dt(2026, 12, 17, 0, 5)
    apply_wallbox_poll(
        _poll_payload(session_kwh=13.5, session_duration="02:05:00"),
        now=stop,
    )
    for offset in (15, 30, 45):
        apply_wallbox_poll(
            _poll_payload(
                is_charging=False,
                session_kwh=0.0,
                session_duration="00:00:00",
                device_state="finish",
                charge_energy_once_raw=2899,
            ),
            now=stop + timedelta(minutes=offset),
        )
        assert last_completed_wallbox_session() is None

    late = stop + timedelta(minutes=50)
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=1430,
            charge_log={
                "start_time_raw": "2026-12-16 22:00:01",
                "charging_time": "02:05:00",
                "energy_raw": "  14.3kWh",
                "serial": "LATE",
            },
        ),
        now=late,
    )
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["energy_kwh"] == pytest.approx(14.3, abs=0.05)


def test_no_false_end_while_dp25_and_log_unchanged(sqlite_db):
    start = _dt(2026, 12, 16, 22, 0)
    for i in range(6):
        apply_wallbox_poll(
            _poll_payload(
                session_kwh=5.0 + i * 0.5,
                session_duration="01:30:00",
            ),
            now=start + timedelta(hours=1, minutes=i * 10),
        )
    assert last_completed_wallbox_session() is None


def test_new_session_tracked_after_finalize_even_with_long_ctime_first_poll(sqlite_db):
    """15 min (or longer) poll gap: first charging poll may already show >20 min Ctime."""
    import json
    from src.sqlite_store import get_meta_value

    old_start = _dt(2026, 12, 15, 20, 0)
    old_end = _dt(2026, 12, 15, 22, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=10.0, session_duration="02:00:00"),
        now=old_end,
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=1000,
        ),
        now=old_end.replace(minute=5),
    )
    completed = last_completed_wallbox_session()
    assert completed is not None

    first_poll = _dt(2026, 12, 16, 22, 30)
    apply_wallbox_poll(
        _poll_payload(
            session_kwh=3.5,
            session_duration="00:30:00",
            charge_energy_once_raw=1000,
        ),
        now=first_poll,
    )
    state = json.loads(get_meta_value("feyree_poll_state"))
    tracked = state.get("session_start_at")
    assert tracked is not None
    assert _parse_iso(tracked) == _dt(2026, 12, 16, 22, 0)


def _parse_iso(ts: str):
    from datetime import datetime
    return datetime.fromisoformat(ts)


PROD_JUNK_CHARGE_LOG = {
    "start_time_raw": "00-01-01 01:00:15",
    "user_id": "F2EA58BD",
    "charging_time": "00:00:14",
    "energy_raw": "  0.0kWh",
    "serial": "U01M02L",
}


def test_dp25_finalize_uses_energy_walk_not_junk_log_duration(sqlite_db):
    start = _dt(2026, 12, 10, 20, 0)
    end = _dt(2026, 12, 10, 21, 30)
    apply_wallbox_poll(
        _poll_payload(
            session_kwh=10.5,
            session_duration="01:30:00",
            charge_log=dict(PROD_JUNK_CHARGE_LOG),
        ),
        now=end,
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=1050,
            charge_log=dict(PROD_JUNK_CHARGE_LOG),
        ),
        now=end.replace(minute=10),
    )
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["end_time_method"] in ("energy", "last_charging_poll")
    assert "00:00:14" not in done["ended_at"]
    assert done["ended_at"] != "2026-12-10T20:00:14+01:00"


def test_new_session_with_long_ctime_when_dp25_unchanged_after_finalize(sqlite_db):
    import json
    from src.sqlite_store import get_meta_value

    end_old = _dt(2026, 12, 15, 22, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=10.0, session_duration="02:00:00"),
        now=end_old,
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=1000,
            charge_log=dict(PROD_JUNK_CHARGE_LOG),
        ),
        now=end_old.replace(minute=10),
    )
    assert last_completed_wallbox_session() is not None

    first_new_poll = _dt(2026, 12, 16, 22, 45)
    apply_wallbox_poll(
        _poll_payload(
            session_kwh=3.0,
            session_duration="02:30:00",
            charge_energy_once_raw=1000,
            charge_log=dict(PROD_JUNK_CHARGE_LOG),
        ),
        now=first_new_poll,
    )
    state = json.loads(get_meta_value("feyree_poll_state"))
    assert state.get("session_start_at") is not None
    assert _parse_iso(state["session_start_at"]) == _dt(2026, 12, 16, 20, 15)


def test_record_check_runs_while_idle_not_charging(sqlite_db):
    """Completed-session detection must run when dp101 is not charing."""
    start = _dt(2026, 12, 16, 22, 0, 1)
    stop = _dt(2026, 12, 17, 0, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=10.0, session_duration="02:00:00"),
        now=stop,
    )
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            device_state="finish",
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=2899,
        ),
        now=stop + timedelta(minutes=15),
    )
    assert last_completed_wallbox_session() is None
    apply_wallbox_poll(
        _poll_payload(
            is_charging=False,
            device_state="connect",
            session_kwh=0.0,
            session_duration="00:00:00",
            charge_energy_once_raw=1000,
        ),
        now=stop + timedelta(minutes=30),
    )
    assert last_completed_wallbox_session() is not None