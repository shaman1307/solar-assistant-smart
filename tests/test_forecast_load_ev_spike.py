"""Regression: bad 22:15 q15 bucket after a new wallbox session (not weekday base stacking)."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.ev_measured import (
    Q15_PER_DAY,
    apply_wallbox_poll,
    get_measured_energy_q15,
    sum_measured_energy_between,
)

WARSAW = ZoneInfo("Europe/Warsaw")
SESSION_START = datetime(2026, 12, 16, 22, 0, 1, tzinfo=WARSAW)
RATE_KW = 7.0


def _dt(h, mi, s=0):
    return datetime(2026, 12, 16, h, mi, s, tzinfo=WARSAW)


def _session_kwh_at(t: datetime) -> float:
    return round(RATE_KW * (t - SESSION_START).total_seconds() / 3600.0, 4)


def _ctime(t: datetime) -> str:
    d = t - SESSION_START
    sec = int(d.total_seconds())
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)


def _seed_morning_session_leftover(sqlite_db):
    """Earlier same-day session left energy before 22:00 and legacy-style covered tail."""
    from src.sqlite_store import save_ev_measured_q15

    energy = [1.75 if 32 <= i <= 36 else 0.0 for i in range(Q15_PER_DAY)]
    save_ev_measured_q15("2026-12-16", {
        "energy_kwh_q15": energy,
        "power_kw_q15": [7.0] * Q15_PER_DAY,
        # No covered_q15 key → legacy mask marks slots 32..95 as covered.
    })


def _seed_idle_poll_state_after_prior_session():
    from src.sqlite_store import set_meta_value

    set_meta_value(
        "feyree_poll_state",
        json.dumps({
            "last_poll_at": _dt(21, 45).isoformat(),
            "last_session_kwh": 12.4,
            "session_epoch": 2,
            "backfill_session_start": _dt(18, 0).isoformat(),
            "backfill_epoch": 2,
            "backfill_completed_through": _dt(21, 40).isoformat(),
        }),
    )


def test_new_session_at_220001_no_2215_spike_and_sum_matches_dp112(sqlite_db):
    """
    Reproduce 2026-12-16 prod: prior session poll state + legacy covered tail;
    new session 22:00:01 at 7 kW must not pile ~4 kWh into the 22:15 slot.
    """
    _seed_morning_session_leftover(sqlite_db)
    _seed_idle_poll_state_after_prior_session()

    poll_times = [
        _dt(22, 0, 1),
        _dt(22, 7, 30),
        _dt(22, 15, 0),
        _dt(22, 22, 30),
        _dt(22, 30, 0),
        _dt(23, 0, 0),
        _dt(23, 32, 0),
    ]
    final_dp112 = _session_kwh_at(poll_times[-1])

    for t in poll_times:
        apply_wallbox_poll(
            {
                "is_charging": True,
                "session_kwh": _session_kwh_at(t),
                "power_kw": RATE_KW,
                "session_duration": _ctime(t),
                "charge_energy_once_raw": 2899,
                "charge_log": {
                    "start_time_raw": "00-01-01 01:00:15",
                    "energy_raw": "  0.0kWh",
                    "serial": "U01M02L",
                },
            },
            now=t,
        )

    energy = get_measured_energy_q15("2026-12-16")
    assert energy[89] == pytest.approx(1.75, abs=0.2), f"22:15 slot={energy[89]}"
    for slot in range(88, 94):
        if energy[slot] > 0.01:
            assert energy[slot] == pytest.approx(1.75, abs=0.25), f"slot {slot}={energy[slot]}"

    session_sum = sum_measured_energy_between(SESSION_START, poll_times[-1])
    assert session_sum == pytest.approx(final_dp112, abs=0.25)
    assert sum(energy[88:94]) < final_dp112 + 0.5


def test_backfill_does_not_dump_into_legacy_covered_empty_tail(sqlite_db):
    """Empty covered tail after morning energy must not receive entire backfill in one slot."""
    from src.sqlite_store import save_ev_measured_q15

    energy = [0.0] * 40 + [1.0] + [0.0] * 55
    save_ev_measured_q15("2026-12-16", {
        "energy_kwh_q15": energy,
        "power_kw_q15": [0.0] * Q15_PER_DAY,
    })

    apply_wallbox_poll(
        {
            "is_charging": True,
            "session_kwh": 0.9,
            "power_kw": 7.0,
            "session_duration": "00:12:00",
            "charge_energy_once_raw": 2899,
        },
        now=_dt(22, 12),
    )
    e = get_measured_energy_q15("2026-12-16")
    assert max(e[88:92]) < 2.5