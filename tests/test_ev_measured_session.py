"""EV measured energy: coverage gaps, backfill, long polls, session reset."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src import ev_charging as ev
from src.ev_measured import (
    apply_wallbox_poll,
    distribute_energy_over_range,
    get_covered_q15,
    get_measured_energy_q15,
    mark_covered_range,
    parse_ctime_duration,
    resolved_ev_energy_q15,
)
from src.sqlite_store import save_ev_measured_q15

WARSAW = ZoneInfo("Europe/Warsaw")


def _dt(y, m, d, h, mi, s=0):
    return datetime(y, m, d, h, mi, s, tzinfo=WARSAW)


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)


def test_parse_ctime():
    from datetime import timedelta

    assert parse_ctime_duration("02:22:00") == timedelta(hours=2, minutes=22)


def test_gap_fallback_uses_planned_before_coverage(sqlite_db, monkeypatch):
    monkeypatch.setattr(
        ev,
        "now_warsaw",
        lambda: _dt(2026, 12, 12, 14, 30),
    )
    cfg = {"ev": {"max_power_kw": 11.0}}
    today = "2026-12-12"
    ev.set_session(today, {
        "night": {"enabled": True, "start": "00:00", "end": "04:00", "power_kw": 6},
        "extra": {"enabled": False, "start": "13:00", "end": "15:00", "power_kw": 5},
        "day": {"enabled": False, "start": "22:00", "end": "00:00", "power_kw": 5},
    }, cfg)

    payload = {
        "energy_kwh_q15": [0.0] * 96,
        "power_kw_q15": [0.0] * 96,
        "covered_q15": [False] * 96,
    }
    for slot in range(9, 16):
        payload["energy_kwh_q15"][slot] = 1.5
        payload["covered_q15"][slot] = True
    save_ev_measured_q15(today, payload)

    eff = ev.build_effective_ev_q15(today, cfg)
    planned = ev.build_ev_q15(ev.get_session(today, cfg))
    assert eff[0] == pytest.approx(planned[0], abs=1e-6)
    assert eff[8] == pytest.approx(planned[8], abs=1e-6)
    assert eff[10] == pytest.approx(1.5, abs=1e-6)


def test_backfill_across_midnight(sqlite_db, monkeypatch):
    monkeypatch.setattr("src.sqlite_store.set_meta_value", lambda *a, **k: None)
    monkeypatch.setattr("src.sqlite_store.get_meta_value", lambda *a, **k: None)

    poll_at = _dt(2026, 12, 12, 2, 16)
    apply_wallbox_poll(
        {
            "is_charging": True,
            "session_kwh": 16.0,
            "power_kw": 6.5,
            "session_duration": "02:22:00",
        },
        now=poll_at,
    )
    yday = get_measured_energy_q15("2026-12-11")
    today = get_measured_energy_q15("2026-12-12")
    assert sum(yday[92:96]) + sum(today[0:10]) > 14.0
    assert any(get_covered_q15("2026-12-11")[92:])
    assert any(get_covered_q15("2026-12-12")[:10])


def test_long_poll_uses_session_kwh_delta(sqlite_db):
    import json

    from src.sqlite_store import set_meta_value

    t0 = _dt(2026, 12, 12, 0, 0)
    t1 = _dt(2026, 12, 12, 0, 5)
    set_meta_value(
        "feyree_poll_state",
        json.dumps({
            "last_poll_at": t0.isoformat(),
            "last_session_kwh": 10.0,
            "session_epoch": 1,
        }),
    )
    save_ev_measured_q15("2026-12-12", {
        "energy_kwh_q15": [10.0] + [0.0] * 95,
        "power_kw_q15": [6.0] + [0.0] * 95,
        "covered_q15": [True] + [False] * 95,
    })
    apply_wallbox_poll(
        {
            "is_charging": True,
            "session_kwh": 10.5,
            "power_kw": 6.0,
            "session_duration": "00:05:00",
        },
        now=t1,
        gap_seconds=400,
    )
    energy = get_measured_energy_q15("2026-12-12")
    assert energy[0] == pytest.approx(10.5, abs=0.08)


def test_dp112_glitch_does_not_clear_session_energy(sqlite_db):
    import json

    from src.sqlite_store import set_meta_value

    t0 = _dt(2026, 12, 12, 10, 0)
    save_ev_measured_q15("2026-12-12", {
        "energy_kwh_q15": [0.0] * 40 + [5.0] + [0.0] * 55,
        "power_kw_q15": [0.0] * 96,
        "covered_q15": [False] * 40 + [True] + [False] * 55,
    })
    set_meta_value(
        "feyree_poll_state",
        json.dumps({
            "last_poll_at": t0.isoformat(),
            "last_session_kwh": 20.0,
            "session_epoch": 1,
            "session_start_at": t0.isoformat(),
            "last_seen_dp25_raw": 2899,
            "last_seen_log_signature": "junk",
        }),
    )
    apply_wallbox_poll(
        {
            "is_charging": True,
            "session_kwh": 0.4,
            "power_kw": 7.0,
            "session_duration": "02:30:00",
            "charge_energy_once_raw": 2899,
            "charge_log": {
                "start_time_raw": "00-01-01 01:00:15",
                "energy_raw": "  0.0kWh",
                "serial": "U01",
            },
        },
        now=_dt(2026, 12, 12, 10, 5),
    )
    energy = get_measured_energy_q15("2026-12-12")
    assert energy[40] == pytest.approx(5.0, abs=0.01)


def test_resolved_ev_energy_merges_plan_on_gaps(sqlite_db):
    planned = [0.0] * 96
    planned[4] = 1.25
    save_ev_measured_q15("2026-06-01", {
        "energy_kwh_q15": [0.0] * 96,
        "power_kw_q15": [0.0] * 96,
        "covered_q15": [True] + [False] * 95,
    })
    merged = resolved_ev_energy_q15("2026-06-01", planned)
    assert merged[0] == pytest.approx(0.0)
    assert merged[4] == pytest.approx(1.25)


def test_production_legacy_rows_first_backfill_no_double_count(sqlite_db):
    """Reproduce Dec 12 deploy: legacy PR #6 buckets must not receive add-on energy."""
    poll_at = _dt(2026, 12, 12, 2, 47, 53)
    save_ev_measured_q15("2026-12-12", {
        "energy_kwh_q15": [
            0.0 if i not in (9, 10, 11) else {9: 1.509, 10: 1.774, 11: 0.177}[i]
            for i in range(96)
        ],
        "power_kw_q15": [0.0] * 96,
    })

    apply_wallbox_poll(
        {
            "is_charging": True,
            "session_kwh": 20.4,
            "power_kw": 7.0,
            "session_duration": "02:54:10",
        },
        now=poll_at,
    )
    energy = get_measured_energy_q15("2026-12-12")
    assert energy[9] == pytest.approx(1.509, abs=0.001)
    assert energy[10] == pytest.approx(1.774, abs=0.001)
    assert energy[11] == pytest.approx(0.177, abs=0.001)
    yday = get_measured_energy_q15("2026-12-11")
    filled = sum(energy[0:9]) + sum(yday) + 1.509 + 1.774 + 0.177
    assert filled == pytest.approx(20.4, abs=0.15)
    assert energy[0] == pytest.approx(energy[1], rel=0.05)

    # Idempotent repeat poll must not inflate legacy buckets again.
    apply_wallbox_poll(
        {
            "is_charging": True,
            "session_kwh": 20.45,
            "power_kw": 7.0,
            "session_duration": "02:54:30",
        },
        now=poll_at.replace(minute=48),
        gap_seconds=400,
    )
    energy2 = get_measured_energy_q15("2026-12-12")
    assert energy2[9] == pytest.approx(1.509, abs=0.001)
    assert energy2[10] == pytest.approx(1.774, abs=0.001)


def test_poll_delta_fills_partly_covered_slot(sqlite_db):
    """dp112 deltas must land in [prev_poll, now] even when the slot is already covered."""
    import json

    from src.sqlite_store import set_meta_value

    session_start = _dt(2026, 12, 11, 23, 54, 23)
    t_prev = _dt(2026, 12, 12, 3, 15, 58)
    t_now = _dt(2026, 12, 12, 3, 22, 0)
    yday = [0.0] * 96
    yday[95] = 0.65
    save_ev_measured_q15("2026-12-11", {
        "energy_kwh_q15": yday,
        "power_kw_q15": [0.0] * 96,
        "covered_q15": [False] * 95 + [True],
    })
    save_ev_measured_q15("2026-12-12", {
        "energy_kwh_q15": [1.75] * 13 + [1.5] + [0.0] * 82,
        "power_kw_q15": [7.0] * 96,
        "covered_q15": [True] * 14 + [False] * 82,
    })
    set_meta_value(
        "feyree_poll_state",
        json.dumps({
            "last_poll_at": t_prev.isoformat(),
            "last_session_kwh": 23.6,
            "session_epoch": 1,
            "backfill_session_start": session_start.isoformat(),
        }),
    )

    apply_wallbox_poll(
        {
            "is_charging": True,
            "session_kwh": 24.3,
            "power_kw": 7.0,
            "session_duration": "03:27:37",
        },
        now=t_now,
        gap_seconds=9999,
    )
    energy = get_measured_energy_q15("2026-12-12")
    assert energy[13] > 1.5 + 0.35


def test_production_dec12_timeline_no_dip_and_session_sum(sqlite_db):
    """Restart, interval 300→120, failed poll, restart; slots stay ~1.75 kWh and sum matches dp112."""
    import json

    from src.sqlite_store import set_meta_value

    session_start = _dt(2026, 12, 11, 23, 54, 23)
    rate_kw = 7.0

    def session_kwh_at(t: datetime) -> float:
        return round(rate_kw * (t - session_start).total_seconds() / 3600.0, 4)

    def ctime_at(t: datetime) -> str:
        d = t - session_start
        sec = int(d.total_seconds())
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    last_t = _dt(2026, 12, 12, 2, 52, 37)

    yday_energy = [0.0] * 96
    yday_energy[95] = 0.65
    save_ev_measured_q15("2026-12-11", {
        "energy_kwh_q15": yday_energy,
        "power_kw_q15": [0.0] * 96,
        "covered_q15": [False] * 95 + [True],
    })
    today_sum = session_kwh_at(last_t) - 0.65
    full_slots = int(today_sum // 1.75)
    remainder = round(today_sum - full_slots * 1.75, 6)
    today_energy = [1.75] * full_slots + [remainder] + [0.0] * (96 - full_slots - 1)
    covered = [True] * (full_slots + 1) + [False] * (96 - full_slots - 1)
    save_ev_measured_q15("2026-12-12", {
        "energy_kwh_q15": today_energy,
        "power_kw_q15": [7.0] * 96,
        "covered_q15": covered,
    })
    set_meta_value(
        "feyree_poll_state",
        json.dumps({
            "last_poll_at": last_t.isoformat(),
            "last_session_kwh": session_kwh_at(last_t),
            "session_epoch": 1,
            "backfill_session_start": session_start.isoformat(),
            "backfill_epoch": 1,
            "backfill_completed_through": last_t.isoformat(),
        }),
    )

    poll_times = [
        _dt(2026, 12, 12, 2, 57, 37),
        _dt(2026, 12, 12, 3, 2, 37),
        _dt(2026, 12, 12, 3, 7, 37),
        _dt(2026, 12, 12, 3, 15, 58),
        _dt(2026, 12, 12, 3, 17, 58),
        _dt(2026, 12, 12, 3, 20, 8),
    ]
  # 03:11:58 failed — skipped

    prev_kwh = session_kwh_at(last_t)
    for t in poll_times:
        sk = session_kwh_at(t)
        apply_wallbox_poll(
            {
                "is_charging": True,
                "session_kwh": sk,
                "power_kw": rate_kw,
                "session_duration": ctime_at(t),
            },
            now=t,
            gap_seconds=9999,
        )
        prev_kwh = sk

    final_t = poll_times[-1]
    final_sk = session_kwh_at(final_t)
    energy = get_measured_energy_q15("2026-12-12")
    assert energy[11] == pytest.approx(1.75, abs=0.12)
    assert energy[12] == pytest.approx(1.75, abs=0.12)
    assert sum(energy) == pytest.approx(final_sk - 0.65, abs=0.25)
    from src.ev_measured import sum_measured_energy_between

    assert sum_measured_energy_between(session_start, final_t) == pytest.approx(
        final_sk, abs=0.25,
    )
    resolved = resolved_ev_energy_q15(
        "2026-12-12",
        [0.0] * 96,
        now=final_t,
        live_power_kw=rate_kw,
        extrapolate_in_progress=True,
    )
    assert resolved[13] == pytest.approx(1.75, abs=0.15)


def test_reconcile_catches_up_after_partly_filled_covered_slot(sqlite_db):
    import json

    from src.sqlite_store import set_meta_value

    session_start = _dt(2026, 12, 11, 23, 54, 23)
    t_prev = _dt(2026, 12, 12, 3, 15, 58)
    t1 = _dt(2026, 12, 12, 3, 22, 0)
    t2 = _dt(2026, 12, 12, 3, 24, 0)
    yday = [0.0] * 96
    yday[95] = 0.65
    save_ev_measured_q15("2026-12-11", {
        "energy_kwh_q15": yday,
        "power_kw_q15": [0.0] * 96,
        "covered_q15": [False] * 95 + [True],
    })
    save_ev_measured_q15("2026-12-12", {
        "energy_kwh_q15": [1.65] * 13 + [1.5] + [0.0] * 82,
        "power_kw_q15": [7.0] * 96,
        "covered_q15": [True] * 14 + [False] * 82,
    })
    set_meta_value(
        "feyree_poll_state",
        json.dumps({
            "last_poll_at": t_prev.isoformat(),
            "last_session_kwh": 23.6,
            "session_epoch": 1,
            "backfill_session_start": session_start.isoformat(),
        }),
    )

    apply_wallbox_poll(
        {"is_charging": True, "session_kwh": 24.3, "power_kw": 7.0, "session_duration": "03:27:37"},
        now=t1,
        gap_seconds=9999,
    )
    apply_wallbox_poll(
        {"is_charging": True, "session_kwh": 24.6, "power_kw": 7.0, "session_duration": "03:29:37"},
        now=t2,
        gap_seconds=9999,
    )
    from src.ev_measured import sum_measured_energy_between

    assert sum_measured_energy_between(session_start, t2) == pytest.approx(24.6, abs=0.2)
    assert get_measured_energy_q15("2026-12-12")[13] > 1.5 + 0.2


def test_normalize_poll_interval_3600():
    from src.wallbox_config import normalize_wallbox_config

    cfg = {"ev": {"wallbox": {"enabled": True, "poll_interval_s": 1500}}}
    normalize_wallbox_config(cfg)
    assert cfg["ev"]["wallbox"]["poll_interval_s"] == 1500