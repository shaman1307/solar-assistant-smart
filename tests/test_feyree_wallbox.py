"""Feyree read-only wallbox integration (mocked tinytuya)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from src import feyree_wallbox as fb
from src import ev_charging as ev
from src.ev_measured import get_measured_energy_q15


class _FakeDevice:
    instances: list["_FakeDevice"] = []
    fail_next = False
    session_raw = 151

    def __init__(self, device_id, ip, local_key, version=3.5, **_kw):
        self.device_id = device_id
        self.ip = ip
        self.local_key = local_key
        self.version = version
        _FakeDevice.instances.append(self)

    def status(self):
        if _FakeDevice.fail_next:
            raise OSError("timeout")
        raw = _FakeDevice.session_raw
        _FakeDevice.session_raw += 2
        return {
            "dps": {
                "101": "charing",
                "109": 71,
                "112": raw,
                "110": 266,
                "120": "02:09:26",
            }
        }


def _cfg(tmp_path: Path, secret_file: Path) -> dict:
    return {
        "ev": {
            "max_power_kw": 11.0,
            "wallbox": {
                "enabled": True,
                "poll_interval_s": 30,
                "device_id": "bf155fa1deb77f1dd2afnq",
                "secret_file": str(secret_file),
            },
        },
    }


def _write_secret(path: Path, **overrides) -> None:
    data = {
        "device_id": "bf155fa1deb77f1dd2afnq",
        "local_key": "test-local-key",
    }
    data.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _prime_lan_meta(ip: str = "192.168.8.132", version: str = "3.5") -> None:
    from src.sqlite_store import set_meta_value

    set_meta_value("feyree_device_ip", ip)
    set_meta_value("feyree_device_version", version)


def test_parse_status_charging():
    parsed = fb.parse_status_payload({"101": "charing", "109": 71, "112": 151})
    assert parsed["is_charging"] is True
    assert parsed["power_kw"] == pytest.approx(7.1, abs=0.01)
    assert parsed["session_kwh"] == pytest.approx(15.1, abs=0.01)


def test_poll_records_energy_and_refresh_flag(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)

    secret = tmp_path / "feyree_secret.json"
    _write_secret(secret)
    cfg = _cfg(tmp_path, secret)
    _prime_lan_meta()

    _FakeDevice.instances.clear()
    _FakeDevice.fail_next = False
    _FakeDevice.session_raw = 151
    monkeypatch.setattr(fb, "_device_factory", lambda **kw: _FakeDevice(**kw))
    monkeypatch.setattr(fb, "_scan_devices", lambda: {})

    now = datetime(2026, 12, 11, 10, 15, 0)
    monkeypatch.setattr(fb, "now_warsaw", lambda: now)
    monkeypatch.setattr("src.ev_measured.now_warsaw", lambda: now)

    first = fb.poll_wallbox_once(cfg)
    assert first["ok"] is True
    assert first["live"]["is_charging"] is True

    later = datetime(2026, 12, 11, 10, 16, 30)
    monkeypatch.setattr(fb, "now_warsaw", lambda: later)
    monkeypatch.setattr("src.ev_measured.now_warsaw", lambda: later)

    second = fb.poll_wallbox_once(cfg)
    assert second["ok"] is True
    assert second.get("energy_recorded") is True
    q15 = get_measured_energy_q15("2026-12-11")
    assert sum(q15) > 0.05


def test_ip_rescan_on_read_failure(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)

    secret = tmp_path / "feyree_secret.json"
    _write_secret(secret, ip="192.168.8.1")
    cfg = _cfg(tmp_path, secret)

    calls: list[str] = []

    class _Flaky(_FakeDevice):
        def status(self):
            calls.append(self.ip)
            if self.ip == "192.168.8.1":
                raise OSError("no route")
            return super().status()

    monkeypatch.setattr(
        fb,
        "_device_factory",
        lambda **kw: _Flaky(**kw),
    )
    monkeypatch.setattr(
        fb,
        "_scan_devices",
        lambda: {
            "x": {
                "gwId": "bf155fa1deb77f1dd2afnq",
                "ip": "192.168.8.132",
                "version": "3.4",
            },
        },
    )
    monkeypatch.setattr(fb, "now_warsaw", lambda: datetime(2026, 12, 11, 12, 0))
    monkeypatch.setattr(fb, "_rescan_allowed", lambda _c: True)

    result = fb.poll_wallbox_once(cfg)
    assert result["ok"] is True
    assert "192.168.8.132" in calls


def test_build_effective_ev_q15_prefers_covered_measured(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)

    cfg = {"ev": {"max_power_kw": 11.0}}
    today = "2026-12-11"
    monkeypatch.setattr(
        ev,
        "now_warsaw",
        lambda: datetime(2026, 12, 11, 14, 30),
    )

    from src.sqlite_store import save_ev_measured_q15

    payload = {
        "energy_kwh_q15": [0.0] * 96,
        "power_kw_q15": [0.0] * 96,
        "covered_q15": [False] * 96,
    }
    payload["energy_kwh_q15"][40] = 1.75
    payload["covered_q15"][40] = True
    save_ev_measured_q15(today, payload)
    ev.set_session(today, {
        "night": {"enabled": True, "start": "00:00", "end": "04:00", "power_kw": 5},
        "extra": {"enabled": False, "start": "13:00", "end": "15:00", "power_kw": 5},
        "day": {"enabled": False, "start": "22:00", "end": "00:00", "power_kw": 5},
    }, cfg)

    eff = ev.build_effective_ev_q15(today, cfg)
    planned = ev.build_ev_q15(ev.get_session(today, cfg))
    slot = (14 * 60 + 30) // 15
    assert eff[40] == pytest.approx(1.75, abs=1e-6)
    assert eff[slot] >= planned[slot]


def test_ev_history_prefers_measured_over_planned_session(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)

    cfg = {"ev": {"max_power_kw": 11.0}}
    hist_day = "2026-12-04"
    monkeypatch.setattr(ev, "now_warsaw", lambda: datetime(2026, 12, 11, 12, 0))
    hist_session = ev.normalize_session({
        "night": {"enabled": True, "start": "00:00", "end": "04:00", "power_kw": 5},
        "extra": {"enabled": False, "start": "13:00", "end": "15:00", "power_kw": 5},
        "day": {"enabled": False, "start": "22:00", "end": "00:00", "power_kw": 5},
    }, cfg)
    store = ev.load_store()
    store.update({"version": 2, "anchor_date": "2026-12-11", "history": {hist_day: hist_session}})
    ev.save_store(store)

    from src.sqlite_store import save_ev_measured_q15

    energy = [0.0] * 96
    energy[10] = 3.5
    covered = [False] * 96
    covered[10] = True
    save_ev_measured_q15(hist_day, {
        "energy_kwh_q15": energy,
        "power_kw_q15": energy,
        "covered_q15": covered,
    })

    q15 = ev.ev_energy_q15_for_history(hist_day, "2026-12-11", cfg)
    assert q15[10] == pytest.approx(3.5)
    assert sum(get_measured_energy_q15(hist_day)) == pytest.approx(3.5)


def test_lan_scan_caches_protocol_version(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)

    secret = tmp_path / "feyree_secret.json"
    _write_secret(secret, ip="192.168.8.1")
    cfg = _cfg(tmp_path, secret)

    calls: list[float] = []

    class _VersionDevice(_FakeDevice):
        def status(self):
            calls.append(self.version)
            if self.ip == "192.168.8.1":
                raise OSError("wrong host")
            return super().status()

    monkeypatch.setattr(fb, "_device_factory", lambda **kw: _VersionDevice(**kw))
    monkeypatch.setattr(
        fb,
        "_scan_devices",
        lambda: {
            "x": {
                "gwId": "bf155fa1deb77f1dd2afnq",
                "ip": "192.168.8.132",
                "version": "3.4",
            },
        },
    )
    monkeypatch.setattr(fb, "now_warsaw", lambda: datetime(2026, 12, 11, 12, 0))
    monkeypatch.setattr(fb, "_rescan_allowed", lambda _c: True)

    result = fb.poll_wallbox_once(cfg)
    assert result["ok"] is True
    from src.sqlite_store import get_meta_value

    assert get_meta_value("feyree_device_version") == "3.4"
    assert 3.4 in calls


def test_protocol_fallback_when_cached_version_fails(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)
    from src.sqlite_store import set_meta_value

    set_meta_value("feyree_device_ip", "192.168.8.132")
    set_meta_value("feyree_device_version", "3.5")

    secret = tmp_path / "feyree_secret.json"
    _write_secret(secret)
    cfg = _cfg(tmp_path, secret)
    tried: list[float] = []

    class _PickVersion(_FakeDevice):
        def status(self):
            tried.append(self.version)
            if self.version == 3.5:
                raise OSError("wrong proto")
            return super().status()

    monkeypatch.setattr(fb, "_device_factory", lambda **kw: _PickVersion(**kw))
    monkeypatch.setattr(fb, "_scan_devices", lambda: {})
    monkeypatch.setattr(fb, "now_warsaw", lambda: datetime(2026, 12, 11, 12, 0))

    assert fb.poll_wallbox_once(cfg)["ok"] is True
    assert tried[0] == 3.5
    assert 3.4 in tried


def test_legacy_secret_extra_keys_ignored_and_file_not_rewritten(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)

    secret = tmp_path / "feyree_secret.json"
    before = {
        "device_id": "bf155fa1deb77f1dd2afnq",
        "local_key": "test-local-key",
        "ip": "192.168.8.132",
        "version": "3.5",
        "product_id": "legacy-extra",
        "name": "EV charger",
    }
    secret.write_text(json.dumps(before), encoding="utf-8")
    cfg = _cfg(tmp_path, secret)

    monkeypatch.setattr(fb, "_device_factory", lambda **kw: _FakeDevice(**kw))
    monkeypatch.setattr(fb, "_scan_devices", lambda: {})
    monkeypatch.setattr(fb, "now_warsaw", lambda: datetime(2026, 12, 11, 12, 0))

    assert fb.poll_wallbox_once(cfg)["ok"] is True
    after = json.loads(secret.read_text(encoding="utf-8"))
    assert after == before


def test_config_device_id_overrides_secret_file(tmp_path, monkeypatch):
    db_path = tmp_path / "solar_smart.db"
    monkeypatch.setattr("src.sqlite_store._DB_PATH", db_path)
    monkeypatch.setattr("src.sqlite_store._conn", None)

    secret = tmp_path / "feyree_secret.json"
    _write_secret(secret, device_id="file-only-id")
    cfg = _cfg(tmp_path, secret)
    cfg["ev"]["wallbox"]["device_id"] = "cfg-wins-id"
    _prime_lan_meta()

    scanned_for: list[str] = []

    def _scan():
        scanned_for.append("scan")
        return {
            "x": {"gwId": "cfg-wins-id", "ip": "192.168.8.132", "version": "3.5"},
        }

    monkeypatch.setattr(fb, "_device_factory", lambda **kw: _FakeDevice(**kw))
    monkeypatch.setattr(fb, "_scan_devices", _scan)
    monkeypatch.setattr(fb, "now_warsaw", lambda: datetime(2026, 12, 11, 12, 0))
    monkeypatch.setattr(fb, "_rescan_allowed", lambda _c: True)
    from src.sqlite_store import set_meta_value

    set_meta_value("feyree_device_ip", "")
    set_meta_value("feyree_device_version", "")

    assert fb.poll_wallbox_once(cfg)["ok"] is True
    assert fb._device_id(cfg, fb.load_secrets(cfg) or {}) == "cfg-wins-id"


def test_minimal_secret_load_accepts_extra_keys(tmp_path):
    secret = tmp_path / "feyree_secret.json"
    secret.write_text(
        json.dumps({
            "device_id": "bf155fa1deb77f1dd2afnq",
            "local_key": "key16charsxxxxxx",
            "category": "cz",
            "product_id": "ignored",
        }),
        encoding="utf-8",
    )
    cfg = _cfg(tmp_path, secret)
    loaded = fb.load_secrets(cfg)
    assert loaded is not None
    assert loaded["local_key"] == "key16charsxxxxxx"
    assert "product_id" not in loaded
    assert "category" not in loaded
    assert loaded.get("_legacy_ip") is None


def test_wallbox_disabled_without_secrets(tmp_path):
    cfg = {
        "ev": {
            "wallbox": {
                "enabled": True,
                "secret_file": str(tmp_path / "missing.json"),
            },
        },
    }
    result = fb.poll_wallbox_once(cfg)
    assert result["ok"] is False
    assert result.get("error") == "secrets_not_configured"