"""Wallbox config normalization and scheduler sync."""

from __future__ import annotations

from unittest.mock import MagicMock

from apscheduler.triggers.interval import IntervalTrigger

from src.scheduler import WALLBOX_JOB_ID, bind_scheduler, sync_wallbox_poll_job
from src.wallbox_config import normalize_wallbox_config


class _FakeScheduler:
    def __init__(self) -> None:
        self.jobs: dict[str, MagicMock] = {}

    def get_job(self, job_id: str):
        return self.jobs.get(job_id)

    def add_job(self, _func, *, trigger, id, **kwargs):
        job = MagicMock(trigger=trigger)
        job.reschedule = lambda *, trigger: setattr(job, "trigger", trigger) or job.modify()
        job.modify = lambda **kw: None
        self.jobs[id] = job

    def remove_job(self, job_id: str) -> None:
        self.jobs.pop(job_id, None)


def test_normalize_wallbox_drops_legacy_protocol_version():
    cfg = {
        "ev": {
            "wallbox": {
                "enabled": True,
                "protocol_version": "9.9",
                "poll_interval_s": 45,
            },
        },
    }
    normalize_wallbox_config(cfg)
    wb = cfg["ev"]["wallbox"]
    assert "protocol_version" not in wb


def test_normalize_wallbox_clamps_poll_interval():
    cfg = {
        "ev": {
            "wallbox": {
                "enabled": True,
                "poll_interval_s": 5,
                "device_id": "abc",
            },
        },
    }
    normalize_wallbox_config(cfg)
    wb = cfg["ev"]["wallbox"]
    assert wb["poll_interval_s"] == 15


def test_normalize_wallbox_allows_long_poll_interval():
    cfg = {"ev": {"wallbox": {"enabled": True, "poll_interval_s": 300}}}
    normalize_wallbox_config(cfg)
    assert cfg["ev"]["wallbox"]["poll_interval_s"] == 300


def test_sync_wallbox_job_removed_when_disabled():
    sched = _FakeScheduler()
    bind_scheduler(sched)  # type: ignore[arg-type]
    sync_wallbox_poll_job({"ev": {"wallbox": {"enabled": True, "poll_interval_s": 30}}})
    assert WALLBOX_JOB_ID in sched.jobs
    sync_wallbox_poll_job({"ev": {"wallbox": {"enabled": False, "poll_interval_s": 30}}})
    assert WALLBOX_JOB_ID not in sched.jobs


def test_sync_wallbox_reschedules_interval():
    sched = _FakeScheduler()
    bind_scheduler(sched)  # type: ignore[arg-type]
    sync_wallbox_poll_job({"ev": {"wallbox": {"enabled": True, "poll_interval_s": 30}}})
    sync_wallbox_poll_job({"ev": {"wallbox": {"enabled": True, "poll_interval_s": 60}}})
    job = sched.jobs[WALLBOX_JOB_ID]
    assert isinstance(job.trigger, IntervalTrigger)
    assert job.trigger.interval.total_seconds() == 60