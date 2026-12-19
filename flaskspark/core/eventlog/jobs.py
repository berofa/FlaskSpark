"""Jobs (flaskspark.core.eventlog): scripts and timers that report every run as an event of type RUN_TYPE ("job.run",
subject = the job's name, data {"started": <epoch>, "duration": <seconds>}; a failed run as a warning or critical).
A job is a source and a subject; it is known as soon as it reported a run. A start by hand is an event of type
START_TYPE ("job.start", same source and subject, data {"user_id": <the user who started it>}): the first run that
follows it within MANUAL_RESULT_HOURS is the result that user asked for (claim_start(); the Notifier tells them, even
an ok run, which is only a log event otherwise). Its schedule (set by an admin: the check
"schedule" of its monitored object, objects.py, an object of the kind "job" unless its subject is another object)
tells when a run is due: a run that does not come within the grace time is reported as an event
MISSED_TYPE ("job.missed", warning, a problem with a key) and resolved by the next run.

    from flaskspark.core.eventlog import jobs

    jobs.set_schedule("homelab", "homelab-update", "03:20", grace_minutes=90, by="admin")
    jobs.overview()                          # every job with its last run, failures and averages (Job)
    jobs.runs("homelab", "homelab-update")   # its runs, newest first (Run)
    jobs.tick(notifier)                      # report missing runs, resolve them (the notifications service, a minute)
    jobs.claim_start(run_event)              # the user who started this run by hand (once), or None

Schedules (parse()): "every 5m", "every 2h" (a run at least that often), "03:20" or "03:20, 15:20" (daily at these
times), with weekdays in front: "mon-fri 08:00", "sat,sun 10:00". Empty: no schedule (no check). Grace: minutes a run
may come late (its event comes at its end, so the grace covers its duration too); default: one interval, for daily
times DAILY_GRACE_MINUTES.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .. import db
from .model import CRITICAL, INFO, LOG, WARNING, Event

log = logging.getLogger(__name__)

RUN_TYPE = "job.run"
START_TYPE = "job.start"
MANUAL_RESULT_HOURS = 6  # a run this long after a start by hand is no longer its result
MISSED_TYPE = "job.missed"
SOURCE = "jobs"  # the source of the missed-run events
TICK_EVERY = 60.0
STATS_DAYS = 30
DAILY_GRACE_MINUTES = 60
EARLY_SECONDS = 300  # a run may start this much before its time (a timer's random delay, clocks)
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_EVERY = re.compile(r"^every\s+(\d+)\s*(m|min|minutes?|h|hours?)$")
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class ScheduleError(ValueError):
    """A schedule that can't be read."""


@dataclass(frozen=True)
class Schedule:
    every: float | None = None  # seconds (an interval)
    times: tuple[tuple[int, int], ...] = ()  # (hour, minute) daily
    days: tuple[int, ...] = tuple(range(7))  # 0 = Monday

    def text(self) -> str:
        if self.every:
            minutes = int(self.every // 60)
            return f"every {minutes // 60}h" if minutes % 60 == 0 else f"every {minutes}m"
        times = ", ".join(f"{h:02d}:{m:02d}" for h, m in self.times)
        if self.days == tuple(range(7)):
            return times
        groups, run = [], [self.days[0]]
        for d in self.days[1:]:
            if d == run[-1] + 1:
                run.append(d)
            else:
                groups.append(run)
                run = [d]
        groups.append(run)
        days = ",".join(DAYS[g[0]] if len(g) == 1 else f"{DAYS[g[0]]}-{DAYS[g[-1]]}" if len(g) > 2 else
                        f"{DAYS[g[0]]},{DAYS[g[1]]}" for g in groups)
        return f"{days} {times}"

    def default_grace(self) -> float:
        return self.every if self.every else DAILY_GRACE_MINUTES * 60.0

    def last_due(self, now: float) -> float | None:
        """The latest time a daily run was due at or before `now` (local time; None for an interval)."""
        if self.every or not self.times:
            return None
        day = datetime.fromtimestamp(now)
        for back in range(8):
            date = (day - timedelta(days=back)).date()
            if date.weekday() not in self.days:
                continue
            slots = [datetime(date.year, date.month, date.day, h, m).timestamp() for h, m in self.times]
            slots = [s for s in slots if s <= now]
            if slots:
                return max(slots)
        return None


def _days(text: str) -> tuple[int, ...]:
    out: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            if a not in DAYS or b not in DAYS:
                raise ScheduleError(f"unknown weekday in {part!r} (mon ... sun)")
            i, j = DAYS.index(a), DAYS.index(b)
            out.update(range(i, j + 1) if i <= j else [*range(i, 7), *range(0, j + 1)])
        elif part in DAYS:
            out.add(DAYS.index(part))
        else:
            raise ScheduleError(f"unknown weekday {part!r} (mon ... sun)")
    return tuple(sorted(out))


def parse(text: str | None) -> Schedule | None:
    """A schedule (see the module's docstring); None for an empty one. Raises ScheduleError."""
    text = " ".join(str(text or "").lower().split())
    if not text:
        return None
    found = _EVERY.match(text)
    if found:
        n = int(found.group(1))
        seconds = n * (3600 if found.group(2).startswith("h") else 60)
        if not 60 <= seconds <= 7 * 86400:
            raise ScheduleError("an interval of 1 minute to 7 days")
        return Schedule(every=float(seconds))
    days = tuple(range(7))
    head, _sep, rest = text.partition(" ")
    if rest and not _TIME.match(head.rstrip(",")):
        days, text = _days(head), rest
    times = []
    for part in text.replace(" ", "").split(","):
        found = _TIME.match(part)
        if not found:
            raise ScheduleError(f"{part!r}: a time HH:MM, or «every 5m»")
        times.append((int(found.group(1)), int(found.group(2))))
    return Schedule(times=tuple(sorted(set(times))), days=days)


@dataclass
class Run:
    event_id: str
    source: str
    subject: str
    started: float
    ended: float
    duration: float | None
    ok: bool
    severity: str
    title: str
    count: int = 1  # a failed run with a key: the same problem again (its runs counted together)
    area: str | None = None


@dataclass
class Job:
    source: str
    subject: str
    label: str = ""
    schedule: str = ""
    grace_minutes: int | None = None
    configured: float | None = None  # when the schedule was set
    last: Run | None = None
    last_ok: Run | None = None
    runs: int = 0  # in the last STATS_DAYS days
    failures: int = 0
    avg_duration: float | None = None
    max_duration: float | None = None
    missing: bool = False
    expected: float | None = None  # when the missing run was due
    area: str | None = None
    history: list[Run] = field(default_factory=list)  # the runs of the last STATS_DAYS days, oldest first

    @property
    def name(self) -> str:
        return self.label or self.subject


def _session(url: str | None = None):
    return db.for_module(db.CORE, url).session()


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _run(row) -> Run:
    data = row.data or {}
    duration = _number(data.get("duration"))
    started = _number(data.get("started")) or (row.ts - duration if duration is not None else row.ts)
    ended = row.last_ts or row.ts
    # ok: by the source's severity (an admin may raise the shown one)
    return Run(event_id=row.id, source=row.source, subject=row.subject or "", started=started, ended=ended,
               duration=duration, ok=row.suggested in (LOG, INFO), severity=row.severity, title=row.title,
               count=row.count or 1, area=row.area)


def runs(source: str, subject: str, since: float | None = None, limit: int = 200,
         url: str | None = None) -> list[Run]:
    """The runs of a job, newest first."""
    from ..models import EventRow

    with _session(url) as s:
        q = (db.select(EventRow).where(EventRow.type == RUN_TYPE, EventRow.source == source,
                                       EventRow.subject == subject)
             .order_by(db.desc(EventRow.ts)).limit(limit))
        if since is not None:
            q = q.where(EventRow.ts >= since)
        return [_run(r) for r in s.scalars(q)]


def _settings(url: str | None = None) -> dict[tuple[str, str], dict]:
    """(source, object key) -> {schedule, grace_minutes, label, updated} of the objects with a schedule."""
    from . import objects

    out = {}
    try:
        found = objects.all(url=url)
    except Exception as exc:  # noqa: BLE001 - the table before the migration: no schedules
        log.debug("jobs not readable: %s", exc)
        return {}
    for obj in found:
        check = obj.checks.get(objects.SCHEDULE)
        if not check or not obj.active:
            continue
        out[(str(check.get("source") or ""), obj.key)] = {
            "schedule": str(check.get("schedule") or "") if check.get("enabled", True) else "",
            "grace_minutes": check.get("grace_minutes"), "label": obj.name if obj.name != obj.key else "",
            "updated": check.get("since")}
    return out


def overview(now: float | None = None, url: str | None = None, with_history: bool = False) -> list[Job]:
    """Every job (it reported a run, or it has a schedule), by name: last run, last good run, runs and failures of the
    last STATS_DAYS days, durations, whether a run is missing."""
    from ..models import EventRow

    now = now or time.time()
    since = now - STATS_DAYS * 86400
    found: dict[tuple[str, str], Job] = {}
    with _session(url) as s:
        latest = s.execute(db.select(EventRow.source, EventRow.subject, db.func.max(EventRow.ts))
                           .where(EventRow.type == RUN_TYPE, EventRow.subject != "")
                           .group_by(EventRow.source, EventRow.subject)).all()
        recent = s.scalars(db.select(EventRow).where(EventRow.type == RUN_TYPE, EventRow.subject != "",
                                                     EventRow.ts >= since).order_by(EventRow.ts)).all()
        history = [_run(r) for r in recent]
        lasts = {}
        for source, subject, _ts in latest:
            row = s.scalars(db.select(EventRow).where(EventRow.type == RUN_TYPE, EventRow.source == source,
                                                      EventRow.subject == subject)
                            .order_by(db.desc(EventRow.last_ts)).limit(1)).first()
            lasts[(source, subject)] = _run(row) if row is not None else None
    for key, last in lasts.items():
        found[key] = Job(source=key[0], subject=key[1], last=last, area=last.area if last else None)
    from .topology import normalize

    by_key = {(source, normalize(subject)): (source, subject) for source, subject in found}
    for key, conf in _settings(url).items():
        key = by_key.get(key, key)
        job = found.setdefault(key, Job(source=key[0], subject=key[1]))
        job.schedule, job.grace_minutes = conf["schedule"], conf["grace_minutes"]
        job.label, job.configured = conf["label"], conf["updated"]
    for run in history:
        job = found.get((run.source, run.subject))
        if job is None:
            continue
        job.runs += run.count
        if not run.ok:
            job.failures += run.count
        else:
            job.last_ok = run
        if with_history:
            job.history.append(run)
    for job in found.values():
        durations = [r.duration for r in history
                     if r.source == job.source and r.subject == job.subject and r.ok and r.duration is not None]
        if durations:
            job.avg_duration = sum(durations) / len(durations)
            job.max_duration = max(durations)
        if job.last_ok is None and job.last is not None and job.last.ok:
            job.last_ok = job.last
        job.missing, job.expected = is_missing(job, now)
    return sorted(found.values(), key=lambda j: (j.name.lower(), j.source))


def is_missing(job: Job, now: float) -> tuple[bool, float | None]:
    """(missing, when it was due) for a job with a schedule."""
    try:
        schedule = parse(job.schedule)
    except ScheduleError:
        return False, None
    if schedule is None:
        return False, None
    grace = job.grace_minutes * 60.0 if job.grace_minutes is not None else schedule.default_grace()
    last_start = job.last.started if job.last else None
    baseline = job.configured or now
    if schedule.every:
        due = (last_start if last_start is not None else baseline) + schedule.every
        return (now > due + grace, due if now > due + grace else None)
    due = schedule.last_due(now - grace)
    if due is None or due < baseline:  # not due since the schedule was set
        return False, None
    if last_start is not None and last_start >= due - EARLY_SECONDS:
        return False, None
    return True, due


def set_schedule(source: str, subject: str, schedule: str = "", grace_minutes: int | None = None, label: str = "",
                 by: str = "", now: float | None = None, url: str | None = None) -> None:
    """Set (or clear: all empty) a job's schedule, grace and label: the check "schedule" of the object of its subject
    (a new object of the kind "job" if there is none; cleared, a job's object by hand without other checks goes).
    Raises ScheduleError."""
    from . import objects

    parsed = parse(schedule)
    if grace_minutes is not None:
        grace_minutes = int(grace_minutes)
        if not 0 <= grace_minutes <= 7 * 24 * 60:
            raise ScheduleError("grace: 0 to 10080 minutes")
    text = parsed.text() if parsed else ""
    label = label.strip()[:200]
    obj = objects.by_key(subject, url)
    if not text and grace_minutes is None and not label:
        if obj is None or objects.SCHEDULE not in obj.checks:
            return
        checks = {k: v for k, v in obj.checks.items() if k != objects.SCHEDULE}
        if obj.kind == "job" and not obj.origin and not checks:
            objects.delete(obj.id, url)
        else:
            objects.set_checks(obj.id, checks, by, url)
        return
    before = (obj.checks.get(objects.SCHEDULE) or {}) if obj else {}
    since = before.get("since") if before.get("schedule") == text and before.get("since") else (now or time.time())
    check = {"enabled": True, "source": source, "schedule": text, "grace_minutes": grace_minutes, "since": since}
    if obj is None:
        try:
            objects.save({"key": subject, "kind": "job", "name": label, "checks": {objects.SCHEDULE: check}}, by=by,
                         url=url)
        except objects.ObjectError as exc:
            raise ScheduleError(str(exc)) from exc
        return
    name = label or (obj.key if obj.kind == "job" else obj.name)
    objects.save({"key": obj.key, "kind": obj.kind, "name": name, "checks": {**obj.checks, objects.SCHEDULE: check}},
                 object_id=obj.id, by=by, url=url)


def _user_id(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def claim_start(event: Event, url: str | None = None) -> int | None:
    """The user who started this run (a job.run event as stored) by hand: the latest start (START_TYPE, same source
    and subject, with data.user_id) at most MANUAL_RESULT_HOURS before the run, not yet answered and with no other run
    in between. The start is marked as answered by this run (data.result), so only the first run after it counts.
    None: no such start."""
    from ..models import EventRow

    if event.type != RUN_TYPE or not event.subject:
        return None
    end = event.last_ts or event.ts
    with _session(url) as s:
        start = s.scalars(db.select(EventRow).where(
            EventRow.type == START_TYPE, EventRow.source == event.source, EventRow.subject == event.subject,
            EventRow.ts >= end - MANUAL_RESULT_HOURS * 3600, EventRow.ts <= end)
            .order_by(db.desc(EventRow.ts)).limit(1)).first()
        if start is None:
            return None
        data = dict(start.data or {})
        user_id = _user_id(data.get("user_id"))
        if user_id is None or data.get("result"):
            return None
        between = s.scalars(db.select(EventRow.id).where(
            EventRow.type == RUN_TYPE, EventRow.source == event.source, EventRow.subject == event.subject,
            EventRow.id != event.id, EventRow.last_ts >= start.ts, EventRow.last_ts <= end).limit(1)).first()
        if between is not None:
            return None
        start.data = {**data, "result": event.id}
    return user_id


def missed_key(source: str, subject: str) -> str:
    return f"{MISSED_TYPE}:{source}:{subject}"


def _open_keys(url: str | None = None) -> set[str]:
    from ..models import EventRow
    from .model import ACTIVE

    with _session(url) as s:
        return set(s.scalars(db.select(EventRow.key).where(EventRow.source == SOURCE, EventRow.type == MISSED_TYPE,
                                                           EventRow.status.in_(ACTIVE))))


def _when(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "–"


def tick(notifier, now: float | None = None, url: str | None = None) -> dict:
    """Report the jobs whose run is missing (once per gap), resolve those that ran again. Returns the counts."""
    from ..module import N_

    now = now or time.time()
    out = {"missing": 0, "resolved": 0}
    open_keys = _open_keys(url)
    for job in overview(now, url):
        if not job.schedule:
            continue
        key = missed_key(job.source, job.subject)
        if job.missing and key not in open_keys:
            notifier.report(Event(
                source=SOURCE, type=MISSED_TYPE, subject=job.subject, key=key, severity=WARNING, area=job.area,
                title=N_("Run missing: %(job)s"),
                summary=N_("Due %(expected)s (%(schedule)s), the last run started %(last)s."),
                params={"job": job.name, "expected": _when(job.expected), "schedule": job.schedule,
                        "last": _when(job.last.started if job.last else None)},
                data={"source": job.source, "expected": job.expected}), url=url)
            out["missing"] += 1
        elif not job.missing and key in open_keys:
            notifier.resolve(SOURCE, key, summary=N_("Ran again: %(time)s."),
                             params={"time": _when(job.last.started if job.last else now)}, url=url)
            out["resolved"] += 1
    return out


__all__ = ["CRITICAL", "MANUAL_RESULT_HOURS", "RUN_TYPE", "START_TYPE", "Job", "Run", "Schedule", "ScheduleError",
           "claim_start", "is_missing", "missed_key", "overview", "parse", "runs", "set_schedule", "tick"]
