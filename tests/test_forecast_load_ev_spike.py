"""Forecast Consumption must not spike when wallbox measures 7 kW EV charging."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src import ev_charging as ev
from src.forecast_cache import Q15_PER_DAY, _apply_load_effective, refresh_effective_metrics
from src.sqlite_store import save_ev_measured_q15

WARSAW = ZoneInfo("Europe/Warsaw")


def _dt(y, m, d, h, mi, s=0):
    return datetime(y, m, d, h, mi, s, tzinfo=WARSAW)


def _chart_kw_from_q15_kwh(energy_kwh: float) -> float:
    return round(energy_kwh * 4.0, 3)


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)


def test_overlapping_manual_ev_slots_capped_at_max_power(cfg_ev):
    session = ev.default_session()
    session["night"]["enabled"] = True
    session["night"]["start"] = "21:00"
    session["night"]["end"] = "23:00"
    session["night"]["power_kw"] = 7.0
    session["day"]["enabled"] = True
    session["day"]["start"] = "22:00"
    session["day"]["end"] = "00:00"
    session["day"]["power_kw"] = 11.0
    q15 = ev.build_ev_q15(session, cfg_ev)
    slot = 22 * 4
    assert _chart_kw_from_q15_kwh(q15[slot]) <= 11.0 + 0.01


@pytest.fixture
def cfg_ev():
    return {"ev": {"max_power_kw": 11.0}}


def test_apply_load_effective_seven_kw_not_stacked_on_unnetted_weekday(sqlite_db, cfg_ev, monkeypatch):
    """Reproduce ~18 kW: weekday base still carries prior EV + 7 kW measured added again."""
    today = "2026-12-16"
    monkeypatch.setattr(
        ev,
        "now_warsaw",
        lambda: _dt(2026, 12, 16, 23, 20),
    )

    energy = [0.125] * Q15_PER_DAY
    for slot in range(85, 92):
        energy[slot] = 1.75
    save_ev_measured_q15(today, {
        "energy_kwh_q15": energy,
        "power_kw_q15": [7.0] * Q15_PER_DAY,
        "covered_q15": [i < 92 for i in range(Q15_PER_DAY)],
    })

    session = ev.default_session()
    session["day"]["enabled"] = True
    session["day"]["start"] = "22:00"
    session["day"]["end"] = "00:00"
    session["day"]["power_kw"] = 11.0
    planned = ev.build_ev_q15(session, cfg_ev)
    ev_q15 = ev.build_effective_ev_q15(today, cfg_ev)

    base = [0.125] * Q15_PER_DAY
    for slot in range(85, 92):
        base[slot] = 2.0

    metric = {
        "base_q15": list(base),
        "base_hourly": ev.q15_to_hourly(base),
    }
    _apply_load_effective(
        metric,
        ev_q15,
        planned_ev_q15=planned,
        cfg=cfg_ev,
        date_str=today,
        today_str=today,
    )
    eff = metric["effective_q15"]
    for slot in range(85, 92):
        kw = _chart_kw_from_q15_kwh(eff[slot])
        assert kw < 10.0, f"slot {slot} effective {kw} kW"
    assert eff[86] == pytest.approx(0.125 + 1.75, abs=0.05)


def test_refresh_effective_house_base_flat_during_measured_ev(sqlite_db, cfg_ev, monkeypatch, tmp_path):
    from src.forecast_cache import _empty_day, load_day_cache, save_day_cache

    today = "2026-12-16"
    monkeypatch.setattr(
        "src.forecast_cache.now_warsaw",
        lambda: _dt(2026, 12, 16, 23, 20),
    )
    monkeypatch.setattr("src.forecast_cache._CACHE_PATH", tmp_path / "fc.json")

    save_ev_measured_q15(today, {
        "energy_kwh_q15": [1.75 if 85 <= i <= 91 else 0.125 for i in range(Q15_PER_DAY)],
        "power_kw_q15": [7.0] * Q15_PER_DAY,
        "covered_q15": [i <= 91 for i in range(Q15_PER_DAY)],
    })

    cfg = {"ev": {"max_power_kw": 11.0}}
    ev.set_session(today, {
        "night": {"enabled": False, "start": "00:00", "end": "04:00", "power_kw": 5},
        "extra": {"enabled": False, "start": "13:00", "end": "15:00", "power_kw": 5},
        "day": {"enabled": True, "start": "22:00", "end": "00:00", "power_kw": 11},
    }, cfg)

    inflated = [0.125] * Q15_PER_DAY
    for slot in range(85, 92):
        inflated[slot] = 2.0
    day = _empty_day()
    day["load"]["base_q15"] = inflated
    day["load"]["base_hourly"] = ev.q15_to_hourly(inflated)
    day["load"]["base_source"] = "weekday_samples_trimmed_v1"
    day["load"]["total_base"] = 3.0
    day["pv"]["base_hourly"] = [0.5] * 24
    day["pv"]["total_base"] = 12.0
    save_day_cache({"days": {today: day}, "computed_at": None})

    refresh_effective_metrics(cfg, [today])
    load = load_day_cache()["days"][today]["load"]
    assert max(load["base_q15"]) == pytest.approx(2.0, abs=0.01)
    for slot in range(85, 92):
        assert _chart_kw_from_q15_kwh(load["effective_q15"][slot]) < 10.0