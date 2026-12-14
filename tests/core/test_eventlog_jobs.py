"""Jobs (flaskspark.core.eventlog.jobs): schedules, runs and their figures from job.run events, a missing run reported
once and resolved by the next run, the command line."""
from __future__ import annotations

import time
from datetime import datetime

import pytest

from flaskspark.core import eventlog
from flaskspark.core.eventlog import Event, jobs, objects


@pytest.fixture()
def tables(app):
    from flaskspark.core import db
    from flaskspark.core.models import EventRow, MonitorLink, MonitorObject

    def clear():
        with db.for_module(db.CORE).session() as s:
            for model in (EventRow, MonitorLink, MonitorObject):
                s.execute(db.delete(model))

    clear()
    objects.invalidate()
    eventlog.store._last_prune = time.time()
    yield
    clear()


class FakeNotifier:
    def __init__(self):
        self.reported, self.resolved = [], []

    def report(self, event, url=None):
        self.reported.append(event)
        return eventlog.report(event, url=url)

    def resolve(self, source, key, summary=None, params=None, url=None):
        self.resolved.append(key)
        return eventlog.resolve(source, key, summary=summary, params=params, url=url)


def at(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").timestamp()


def run(subject: str, started: float, duration: float = 60.0, severity=eventlog.LOG, key=None, source="homelab"):
    return eventlog.report(Event(source=source, type=jobs.RUN_TYPE, subject=subject, severity=severity, key=key,
                                 title="Run", ts=started + duration, area="homelab",
                                 data={"started": started, "duration": duration})).event


def test_schedules_are_read_and_written_back():
    assert jobs.parse("") is None
    assert jobs.parse("every 5m").every == 300 and jobs.parse("Every 2 h").text() == "every 2h"
    assert jobs.parse("03:20").times == ((3, 20),)
    assert jobs.parse("15:20, 3:20").text() == "03:20, 15:20"
    assert jobs.parse("mon-fri 08:00").text() == "mon-fri 08:00"
    assert jobs.parse("sat,sun 10:00").days == (5, 6) and jobs.parse("sat,sun 10:00").text() == "sat,sun 10:00"
    assert jobs.parse("fri-mon 22:00").days == (0, 4, 5, 6)
    for bad in ("every 0m", "every 9000h", "25:00", "noon", "xyz 08:00", "every"):
        with pytest.raises(jobs.ScheduleError):
            jobs.parse(bad)


def test_the_last_due_time_of_a_daily_schedule():
    schedule = jobs.parse("mon-fri 08:00")
    friday_evening = at("2026-12-11 20:00")
    assert jobs.parse("03:20").last_due(at("2026-12-13 03:19")) == at("2026-12-12 03:20")
    assert schedule.last_due(at("2026-12-13 09:00")) == at("2026-12-11 08:00")  # Sunday: Friday's
    assert schedule.last_due(friday_evening) == at("2026-12-11 08:00")


def test_the_overview_counts_runs_and_failures(tables):
    now = time.time()
    run("backup", now - 3000, 40)
    run("backup", now - 2000, 60)
    run("backup", now - 1000, 600, severity=eventlog.WARNING, key="backup:run")
    run("backup", now - 500, 600, severity=eventlog.WARNING, key="backup:run")  # the same problem: counted twice
    run("sync", now - 100, 5)
    eventlog.report(Event(source="homelab", type="job.run", subject="", title="no subject"))
    found = {j.subject: j for j in jobs.overview(now)}
    assert sorted(found) == ["backup", "sync"]
    backup = found["backup"]
    assert (backup.runs, backup.failures, backup.avg_duration, backup.max_duration) == (4, 2, 50.0, 60.0)
    assert not backup.last.ok and backup.last_ok.duration == 60 and backup.area == "homelab"
    assert [r.duration for r in jobs.runs("homelab", "backup")] == [600, 60, 40]


def test_a_missing_run_is_reported_once_and_resolved_by_the_next(tables):
    notifier = FakeNotifier()
    configured = at("2026-12-10 12:00")
    jobs.set_schedule("homelab", "update", "03:20", grace_minutes=60, label="Homelab-Update", by="test",
                      now=configured)
    run("update", at("2026-12-11 03:20"), 600)
    assert jobs.tick(notifier, now=at("2026-12-11 04:30")) == {"missing": 0, "resolved": 0}
    assert jobs.tick(notifier, now=at("2026-12-12 04:10")) == {"missing": 0, "resolved": 0}  # still in its grace
    assert jobs.tick(notifier, now=at("2026-12-12 04:21")) == {"missing": 1, "resolved": 0}
    assert jobs.tick(notifier, now=at("2026-12-12 05:00")) == {"missing": 0, "resolved": 0}  # once
    event = notifier.reported[0]
    assert (event.source, event.type, event.subject, event.area) == (jobs.SOURCE, jobs.MISSED_TYPE, "update",
                                                                     "homelab")
    assert event.params["job"] == "Homelab-Update" and event.params["expected"] == "2026-12-12 03:20"
    run("update", at("2026-12-12 09:00"), 600)  # by hand
    assert jobs.tick(notifier, now=at("2026-12-12 09:15")) == {"missing": 0, "resolved": 1}


def test_an_interval_job_and_a_fresh_schedule(tables):
    now = time.time()
    run("check", now - 20 * 60, 10)
    jobs.set_schedule("homelab", "check", "every 5m")  # grace: one interval
    found = {j.subject: j for j in jobs.overview(now)}
    assert found["check"].missing and found["check"].expected == pytest.approx(now - 15 * 60, abs=1)
    jobs.set_schedule("homelab", "nightly", "03:20", now=now)  # no run yet, nothing due since it was set
    assert not {j.subject: j for j in jobs.overview(now)}["nightly"].missing
    jobs.set_schedule("homelab", "nightly", "")  # cleared
    assert "nightly" not in {j.subject for j in jobs.overview(now)}
    with pytest.raises(jobs.ScheduleError):
        jobs.set_schedule("homelab", "check", "every 5m", grace_minutes=-1)


def test_the_command_line(tables, capsys):
    from flaskspark.core import cli

    run("check", time.time() - 60, 10)
    with pytest.raises(SystemExit) as code:
        cli.main(["jobs", "set", "homelab", "check", "every 5m", "--grace", "10"])
    assert code.value.code == 0 and "homelab/check: every 5m, grace 10 min" in capsys.readouterr().out
    with pytest.raises(SystemExit) as code:
        cli.main(["jobs", "set", "homelab", "check", "whenever"])
    assert code.value.code == 2
    with pytest.raises(SystemExit) as code:
        cli.main(["jobs", "list"])
    assert code.value.code == 0 and "1 runs, 0 failed" in capsys.readouterr().out
