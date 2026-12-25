"""At 00:00 the optimizer places next-morning charge; EA still shows 24 hours."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from src.grid_config import merge_grid_defaults
from src.plan_orchestrator import assemble_ea_plan_rows, run_horizon_smart_plans
from src.simulation_config import (
    PLAN_HORIZON_HOURS,
    merge_battery_defaults,
    merge_simulation_defaults,
    plan_min_soc_kwh,
)

WARSAW = ZoneInfo("Europe/Warsaw")
DAY = "2026-12-24"
TOMORROW = "2026-12-25"

# Winter profiles close to the Pi archive: tiny PV, house load, SOC near the floor.
PV_TODAY = [0.0] * 8 + [0.05, 0.12, 0.18, 0.20, 0.18, 0.12, 0.08, 0.04, 0.02] + [0.0] * 7
LOAD_TODAY = [
    0.40, 0.32, 0.30, 0.28, 0.28, 0.32, 0.45, 0.70,
    0.85, 0.80, 0.75, 0.72, 0.70, 0.68, 0.72, 0.80,
    0.90, 0.95, 0.88, 0.80, 0.70, 0.60, 0.50, 0.45,
]
PV_TOMORROW = [0.0] * 8 + [0.08, 0.20, 0.30, 0.35, 0.30, 0.22, 0.12, 0.06, 0.02] + [0.0] * 7
LOAD_TOMORROW = list(LOAD_TODAY)


def _cfg() -> dict:
    cfg = {
        "battery": {
            "capacity_kwh": 47.6,
            "min_soc_pct": 10,
            "max_charge_power_kw": 5.0,
            "max_discharge_power_kw": 8.0,
        },
        "inverter": {"ac_capacity_kw": 8.0},
        "simulation": {
            "min_soc_pct": 16,
            "horizon_hours": 24,
            "epsilon_kwh": 0.05,
            "losses_pct": {
                "grid_to_battery": 7.5,
                "battery_to_load_or_grid": 7.5,
                "pv_to_battery": 7.5,
                "pv_to_grid": 7.5,
                "pv_to_load": 7.5,
            },
        },
        "grid": {
            "feed_in_price_pln": 0.2,
            "grid_export_threshold_pln_kwh": 0.62,
            "g12": {
                "tariff_name": "G12",
                "tariff_preset": "G12",
                "peak_price_pln_kwh": 1.2444,
                "offpeak_price_pln_kwh": 0.6229,
                "peak_energy_only_pln_kwh": 0.7182,
                "offpeak_energy_only_pln_kwh": 0.4678,
            },
        },
        "timer_schedule": {"min_block_minutes": 30, "min_hourly_transfer_kwh": 2.0},
    }
    merge_grid_defaults(cfg)
    merge_simulation_defaults(cfg)
    merge_battery_defaults(cfg)
    return cfg


def _hour_grid_charge_kwh(plan: dict | None, hour: int) -> float:
    slots = ((plan or {}).get("q15_by_hour") or {}).get(hour) or []
    return sum(float(s.get("grid_charge_kw") or 0.0) for s in slots) / 4.0


def _horizon_plans(*, plan_from_hour: int, need_tomorrow_hours: int):
    cfg = _cfg()
    soc = plan_min_soc_kwh(cfg) + 1.0
    return cfg, run_horizon_smart_plans(
        today_str=DAY,
        tomorrow_str=TOMORROW,
        pv_merged=PV_TODAY,
        load_merged=LOAD_TODAY,
        pv_tomorrow=PV_TOMORROW,
        load_tomorrow=LOAD_TOMORROW,
        cfg=cfg,
        rce_today_full=[0.25] * 96,
        rce_tomorrow_full=[0.25] * 96,
        committed_hour=None,
        committed_end_soc=None,
        plan_from_hour=plan_from_hour,
        hour_steps=PLAN_HORIZON_HOURS,
        need_tomorrow_hours=need_tomorrow_hours,
        soc_kwh=soc,
        day_start_soc=soc,
        epsilon=0.05,
    )


def test_midnight_optimizer_skips_tonight_charge_for_next_morning():
    """00:00 plan must not fill 22:00-24:00; next peak is 06:00 tomorrow."""
    _cfg_unused, (today, _tomorrow) = _horizon_plans(
        plan_from_hour=0, need_tomorrow_hours=0,
    )
    assert today is not None
    assert _hour_grid_charge_kwh(today, 4) + _hour_grid_charge_kwh(today, 5) > 1.0
    assert _hour_grid_charge_kwh(today, 22) < 0.05
    assert _hour_grid_charge_kwh(today, 23) < 0.05


def test_morning_window_places_charge_before_next_peak():
    """When the 24h window includes tomorrow 05:00, charge sits there, not tonight."""
    _cfg_unused, (today, tomorrow) = _horizon_plans(
        plan_from_hour=6, need_tomorrow_hours=6,
    )
    assert today is not None and tomorrow is not None
    assert _hour_grid_charge_kwh(today, 22) < 0.05
    assert _hour_grid_charge_kwh(today, 23) < 0.05
    assert _hour_grid_charge_kwh(tomorrow, 5) > 0.5


def test_midnight_ea_rows_stay_on_the_24h_window():
    """Displayed Energy Arbitrage rows stay 24 hours even when controls run further."""
    cfg, (today, tomorrow) = _horizon_plans(
        plan_from_hour=0, need_tomorrow_hours=0,
    )
    now = datetime(2026, 12, 24, 0, 0, tzinfo=WARSAW)
    rows, _export = assemble_ea_plan_rows(
        smart_today=today,
        smart_tomorrow=tomorrow,
        committed_hour=None,
        committed_end_soc=None,
        plan_from_hour=0,
        hour_steps=PLAN_HORIZON_HOURS,
        today_str=DAY,
        tomorrow_str=TOMORROW,
        today_date=now.date(),
        now=now,
        pv_merged=PV_TODAY,
        load_merged=LOAD_TODAY,
        pv_tomorrow=PV_TOMORROW,
        load_tomorrow=LOAD_TOMORROW,
        forecast_pv_q15=None,
        forecast_load_q15=None,
        series_10min=None,
        live_metrics={},
        quarters_by_date={DAY: [0.25] * 96, TOMORROW: [0.25] * 96},
        cfg=cfg,
        params={"epsilon_kwh": 0.05},
        rules={},
        epsilon=0.05,
        battery_cap=47.6,
        plan_start_soc_kwh=plan_min_soc_kwh(cfg) + 1.0,
        initial_soc_pct=18.1,
        today_timer_ov={},
        tomorrow_timer_ov={},
        merged_pv_q15_today=None,
        merged_load_q15_today=None,
        merged_pv_q15_tomorrow=None,
        merged_load_q15_tomorrow=None,
    )
    assert len(rows) == 24
    assert all(r.get("plan_date") == DAY for r in rows)
    evening = [r for r in rows if int(r.get("hour") or -1) in (22, 23)]
    assert evening
    for row in evening:
        assert "Charging from Grid" not in str(row.get("action") or "")
        timer = str(row.get("timer_schedule") or "")
        assert "Chg" not in timer
