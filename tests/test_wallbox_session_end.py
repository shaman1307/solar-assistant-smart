"""Session end when charging power drops to zero (read-only wallbox poll)."""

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


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)


def _dt(y, m, d, h, mi, s=0):
    return datetime(y, m, d, h, mi, s, tzinfo=WARSAW)


def _parse_iso(ts: str):
    return datetime.fromisoformat(ts)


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


def _idle_payload(session_kwh: float, **kw):
    return _poll_payload(
        is_charging=False,
        power_kw=0.0,
        device_state="connect",
        session_kwh=session_kwh,
        **kw,
    )


def _two_idle_polls(session_kwh: float, first_at: datetime, gap_s: int = 120):
    apply_wallbox_poll(_idle_payload(session_kwh), now=first_at)
    apply_wallbox_poll(
        _idle_payload(session_kwh),
        now=first_at + timedelta(seconds=gap_s),
    )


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
    assert last_completed_wallbox_session() is None


def test_power_stop_finalizes_after_two_idle_polls(sqlite_db):
    start = _dt(2026, 12, 16, 22, 0, 1)
    mid = _dt(2026, 12, 17, 0, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=12.0, session_duration="02:00:00"),
        now=mid,
    )
    energy_before = sum_measured_energy_between(start, mid)
    assert energy_before == pytest.approx(12.0, abs=0.3)

    end = _dt(2026, 12, 17, 0, 8)
    _two_idle_polls(12.0, end)
    total = sum_measured_energy_between(start, end + timedelta(minutes=5))
    assert total == pytest.approx(12.0, abs=0.2)
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["energy_kwh"] == pytest.approx(12.0, abs=0.05)
    assert done["source"] == "power_stop"


def test_single_idle_poll_does_not_finalize_without_legacy_flag(sqlite_db):
    start = _dt(2026, 12, 16, 22, 0)
    stop = _dt(2026, 12, 17, 0, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=10.0, session_duration="02:00:00"),
        now=stop,
    )
    apply_wallbox_poll(_idle_payload(10.0), now=stop + timedelta(minutes=2))
    assert last_completed_wallbox_session() is None


def test_dp25_change_does_not_end_session(sqlite_db):
    start = _dt(2026, 12, 16, 22, 0)
    stop = _dt(2026, 12, 17, 0, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=14.0, session_duration="02:00:00"),
        now=stop,
    )
    apply_wallbox_poll(
        _idle_payload(
            14.0,
            charge_energy_once_raw=1430,
            charge_energy_once_kwh=14.3,
        ),
        now=stop + timedelta(minutes=2),
    )
    apply_wallbox_poll(
        _idle_payload(14.0, charge_energy_once_raw=1430),
        now=stop + timedelta(minutes=4),
    )
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["energy_kwh"] == pytest.approx(14.0, abs=0.1)


def test_pause_resumes_same_session(sqlite_db):
    start = _dt(2026, 12, 10, 20, 0)
    pause = _dt(2026, 12, 10, 21, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=8.0, session_duration="01:00:00"),
        now=pause,
    )
    apply_wallbox_poll(_idle_payload(8.0), now=pause + timedelta(minutes=2))
    assert last_completed_wallbox_session() is None
    resume = pause + timedelta(minutes=5)
    apply_wallbox_poll(
        _poll_payload(session_kwh=8.5, session_duration="01:05:00"),
        now=resume,
    )
    end = _dt(2026, 12, 10, 22, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=11.0, session_duration="02:00:00"),
        now=end,
    )
    _two_idle_polls(11.0, end + timedelta(minutes=2))
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["energy_kwh"] == pytest.approx(11.0, abs=0.15)


def test_finalize_idempotent_after_restart(sqlite_db):
    from src.sqlite_store import get_meta_value

    start = _dt(2026, 12, 10, 20, 0)
    end = _dt(2026, 12, 10, 21, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=5.0, session_duration="01:00:00"),
        now=end,
    )
    _two_idle_polls(5.0, end.replace(minute=5))
    raw = get_meta_value("feyree_poll_state")
    state = json.loads(raw)
    energy_once = sum_measured_energy_between(start, end)

    apply_wallbox_poll(_idle_payload(5.0), now=end.replace(minute=10))
    apply_wallbox_poll(_idle_payload(5.0), now=end.replace(minute=12))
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
        _poll_payload(session_kwh=3.5, session_duration="00:45:00"),
        now=_dt(2026, 12, 12, 0, 10),
    )
    _two_idle_polls(3.5, _dt(2026, 12, 12, 0, 15))
    y = sum(get_measured_energy_q15("2026-12-11"))
    t = sum(get_measured_energy_q15("2026-12-12"))
    assert y + t == pytest.approx(3.5, abs=0.25)


def test_energy_based_end_trims_tail(sqlite_db):
    start = _dt(2026, 12, 10, 20, 0)
    stop = _dt(2026, 12, 10, 22, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=14.0, session_duration="02:00:00"),
        now=stop,
    )
    _two_idle_polls(14.0, stop + timedelta(minutes=5))
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["end_time_method"] in ("energy", "last_charging_poll", "idle_poll")
    total = sum_measured_energy_between(start, stop + timedelta(hours=1))
    assert total == pytest.approx(14.0, abs=0.25)


def test_no_false_end_while_charging(sqlite_db):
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
    from src.sqlite_store import get_meta_value

    old_end = _dt(2026, 12, 15, 22, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=10.0, session_duration="02:00:00"),
        now=old_end,
    )
    _two_idle_polls(10.0, old_end.replace(minute=5))
    assert last_completed_wallbox_session() is not None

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


PROD_JUNK_CHARGE_LOG = {
    "start_time_raw": "00-01-01 01:00:15",
    "user_id": "F2EA58BD",
    "charging_time": "00:00:14",
    "energy_raw": "  0.0kWh",
    "serial": "U01M02L",
}


def test_junk_log_does_not_shorten_power_stop_end(sqlite_db):
    end = _dt(2026, 12, 10, 21, 30)
    apply_wallbox_poll(
        _poll_payload(
            session_kwh=10.5,
            session_duration="01:30:00",
            charge_log=dict(PROD_JUNK_CHARGE_LOG),
        ),
        now=end,
    )
    _two_idle_polls(10.5, end.replace(minute=10), gap_s=120)
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["end_time_method"] in ("energy", "last_charging_poll", "idle_poll")
    assert "00:00:14" not in done["ended_at"]


def test_new_session_with_long_ctime_when_dp25_unchanged_after_finalize(sqlite_db):
    from src.sqlite_store import get_meta_value

    end_old = _dt(2026, 12, 15, 22, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=10.0, session_duration="02:00:00"),
        now=end_old,
    )
    _two_idle_polls(
        10.0,
        end_old.replace(minute=10),
        gap_s=120,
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


def test_prod_open_session_legacy_awaiting_finalizes_first_idle_poll(sqlite_db):
    """Mimic PR #12 deploy state: open session, charging stopped, awaiting record."""
    from src.sqlite_store import get_meta_value, set_meta_value

    start = _dt(2026, 12, 16, 22, 0)
    last_chg = _dt(2026, 12, 17, 4, 0, 0)
    apply_wallbox_poll(
        _poll_payload(session_kwh=40.0, session_duration="06:00:00"),
        now=last_chg,
    )
    base = json.loads(get_meta_value("feyree_poll_state"))
    base.update(
        {
            "session_start_at": start.isoformat(),
            "last_charging_poll_at": last_chg.isoformat(),
            "last_session_kwh": 42.5,
            "awaiting_completed_record_since": (last_chg + timedelta(seconds=29)).isoformat(),
            "last_finalized_signature": None,
            "last_completed_session": None,
        },
    )
    set_meta_value("feyree_poll_state", json.dumps(base))

    deploy_poll = _dt(2026, 12, 17, 8, 4)
    apply_wallbox_poll(
        _idle_payload(
            42.5,
            charge_energy_once_raw=2899,
            charge_log=dict(PROD_JUNK_CHARGE_LOG),
        ),
        now=deploy_poll,
    )
    done = last_completed_wallbox_session()
    assert done is not None
    assert done["energy_kwh"] == pytest.approx(42.5, abs=0.15)
    assert done["source"] == "power_stop"
    state = json.loads(get_meta_value("feyree_poll_state"))
    assert state.get("session_start_at") is None
    assert state.get("awaiting_completed_record_since") is None


def test_round_session_end_to_nearest_five_minutes():
    from src.ev_measured import round_session_end_time

    start = _dt(2026, 12, 16, 22, 0)
    raw = datetime(2026, 12, 17, 3, 58, 29, 958539, tzinfo=WARSAW)
    assert round_session_end_time(start, raw) == _dt(2026, 12, 17, 4, 0)


def test_round_session_end_never_on_or_before_start():
    from src.ev_measured import round_session_end_time

    start = _dt(2026, 12, 17, 3, 59, 45)
    raw = _dt(2026, 12, 17, 4, 0, 5)
    rounded = round_session_end_time(start, raw)
    assert rounded > start
    assert rounded.minute % 5 == 0
    assert rounded.second == 0


def test_finalize_stores_rounded_end_and_session_total_kwh(sqlite_db):
    start = _dt(2026, 12, 16, 22, 0)
    last_chg = datetime(2026, 12, 17, 3, 58, 29, 958539, tzinfo=WARSAW)
    apply_wallbox_poll(
        _poll_payload(session_kwh=42.5, session_duration="05:58:29"),
        now=last_chg,
    )
    _two_idle_polls(42.5, _dt(2026, 12, 17, 4, 0, 30))
    done = last_completed_wallbox_session()
    assert done is not None
    ended = _parse_iso(done["ended_at"])
    assert ended == _dt(2026, 12, 17, 4, 0)
    assert done["energy_kwh"] == pytest.approx(42.5, abs=0.01)
    assert sum_measured_energy_between(start, ended) == pytest.approx(42.5, abs=0.2)