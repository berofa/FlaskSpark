"""Incidents (flaskspark.core.eventlog): many events become one clean notification.

- **Incident**: an event and the events that belong to it (their parent_id is its id). Whether an event belongs to an
  open incident comes from the topology (topology.py): its subject depends on the incident's subject (a guest on its
  node, a container on its server) or is the same. Such a sub-event is kept and shown with the incident, it notifies
  nobody by itself.
- **Critical goes out at once.** Warnings and infos whose subject the topology knows wait for the collection window
  (config.yaml `eventlog.collect_seconds`, default COLLECT_SECONDS; 0: off), so what belongs together comes in one
  message («node1 not reachable», details: «Affected: 9 (web1, db1, …)»). A critical event in an open window, or an
  event that becomes critical, sends at once. An event the subject of earlier waiting ones depends on (the node after
  its guests) takes them over as its sub-events.
- **Resolved, with a check**: when an incident whose subject the topology knows is resolved, its resolved message waits
  until the application's checks (register_check) say all is well again (first after `eventlog.verify_delay` seconds,
  default VERIFY_DELAY, then every `eventlog.verify_every`). Not yet: one message «Partly resolved» with what is still
  missing, checked again until `eventlog.verify_hours` (then given up, the page shows it). A check may also ask an AI
  for its view (critical incidents) - the application's business.
- **Maintenance** (maintenance.py): an event reported during a maintenance of its subject (or of what it depends on) is
  kept with maintenance_id and notifies nobody; when the maintenance is over and the event still open, it is notified
  then. Resolved during the maintenance: nothing at all.
- Events whose subject the topology doesn't know (a price alarm, «washing machine done») go out at once, as before.

The waiting is in the database (core_events.notify_at, verify_at, verify_state, maintenance_id), so any process may
report; the notifications service runs tick() every TICK_EVERY seconds: due notifications, checks, the ends of
maintenances.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from .. import db
from . import maintenance, topology
from .model import ACTIVE, CRITICAL, LOG, OPEN, RESOLVED, Event

log = logging.getLogger(__name__)

COLLECT_SECONDS = 120.0
VERIFY_DELAY = 60.0
VERIFY_EVERY = 60.0
VERIFY_HOURS = 6.0
INCIDENT_HOURS = 12.0  # an open incident takes in related events for this long after it began
TICK_EVERY = 5.0
MAX_AFFECTED_NAMES = 8  # names in the «Affected» line of a message

PENDING, PARTIAL, OK, GIVEN_UP = "pending", "partial", "ok", "given_up"


@dataclass
class CheckResult:
    """What a check found: ok, else what is still missing (names) and a note."""

    ok: bool
    missing: list[str] = field(default_factory=list)
    note: str = ""


_checks: list[Callable[[Event, list[Event]], CheckResult | None]] = []


def register_check(check: Callable[[Event, list[Event]], CheckResult | None]) -> None:
    """A check of a resolved incident: check(event, sub_events) -> CheckResult, or None when it has nothing to say
    about it. It runs in the notifications service (may take a few seconds: an HTTP request)."""
    if check not in _checks:
        _checks.append(check)


def settings(cfg=None) -> dict:
    own = (cfg.section("eventlog") or {}) if cfg is not None else {}

    def number(name: str, default: float) -> float:
        try:
            return max(0.0, float(own.get(name, default)))
        except (TypeError, ValueError):
            log.warning("eventlog.%s: not a number (%r), %s used", name, own.get(name), default)
            return default

    return {"collect_seconds": number("collect_seconds", COLLECT_SECONDS),
            "verify_delay": number("verify_delay", VERIFY_DELAY),
            "verify_every": max(10.0, number("verify_every", VERIFY_EVERY)),
            "verify_hours": number("verify_hours", VERIFY_HOURS),
            "incident_hours": number("incident_hours", INCIDENT_HOURS)}


def _session(url: str | None = None):
    return db.for_module(db.CORE, url).session()


def _model():
    from ..models import EventRow

    return EventRow


def _set(event_id: str, url: str | None = None, **values) -> None:
    from .store import changed

    with _session(url) as s:
        row = s.get(_model(), event_id)
        if row is not None:
            for k, v in values.items():
                setattr(row, k, v)
    changed()


def known(subject: str | None, url: str | None = None) -> bool:
    """The topology knows the subject (as a child or as a parent)."""
    name = topology.normalize(subject)
    if not name:
        return False
    graph = topology.parents_map(url)
    return name in graph or any(name in parents for parents in graph.values())


def _open_roots(now: float, hours: float, url: str | None, pending_only: bool = False) -> list[Event]:
    from .store import to_event

    Row = _model()
    q = db.select(Row).where(Row.parent_id.is_(None), Row.status.in_(ACTIVE), Row.subject != "",
                             Row.severity != LOG, Row.user_id.is_(None), Row.maintenance_id.is_(None),
                             Row.ts >= now - hours * 3600)
    if pending_only:
        q = q.where(Row.notify_at.is_not(None))
    with _session(url) as s:
        return [to_event(r) for r in s.scalars(q.order_by(Row.ts))]


# --- reporting -----------------------------------------------------------------------------------------------------
def on_report(done, cfg=None, now: float | None = None, url: str | None = None) -> bool:
    """After eventlog.report(): file the event into an incident, hold it for the window or the maintenance. True: send
    it now (incidents.message(event)). Never raises (on trouble: True, as without incidents)."""
    try:
        return _on_report(done, cfg, now or time.time(), url)
    except Exception as exc:  # noqa: BLE001 - e.g. the columns before the migration: send as before
        log.warning("incidents: event %s not filed: %s", done.event.id, exc)
        return bool(done.created or done.escalated)


def _on_report(done, cfg, now: float, url: str | None) -> bool:
    from .store import attach

    ev = done.event
    if ev.severity == LOG or not (done.created or done.escalated):
        return False
    if ev.user_id is not None or not ev.subject:
        return True
    conf = settings(cfg)
    if ev.maintenance_id is not None:
        if maintenance.covering(ev.subject, now, url) is not None:
            return False  # escalated while held: still held
        _set(ev.id, url, maintenance_id=None)  # the maintenance is over: as if reported now
        ev = replace(ev, maintenance_id=None)
    if done.created:
        m = maintenance.covering(ev.subject, now, url)
        if m is not None:
            _set(ev.id, url, maintenance_id=m.id)
            return False
    if ev.parent_id:
        if ev.severity == CRITICAL:
            _send_now_if_pending(ev.parent_id, url)
        return False
    if done.created:
        root = next((r for r in _open_roots(now, conf["incident_hours"], url)
                     if r.id != ev.id and topology.depends_on(ev.subject, r.subject, url)), None)
        if root is not None:
            attach(ev.id, root.id, url=url)
            if ev.severity == CRITICAL:
                _send_now_if_pending(root.id, url)
            return False
        for waiting in _open_roots(now, conf["incident_hours"], url, pending_only=True):
            if waiting.id != ev.id and topology.depends_on(waiting.subject, ev.subject, url):
                _adopt(ev.id, waiting.id, url)
    if ev.severity == CRITICAL:
        if ev.notify_at is not None:
            _set(ev.id, url, notify_at=None)
        return True
    if ev.notify_at is not None:
        return False  # still waiting for its window
    if done.escalated or conf["collect_seconds"] <= 0 or not known(ev.subject, url):
        return True
    _set(ev.id, url, notify_at=now + conf["collect_seconds"])
    return False


def _adopt(root_id: str, other_id: str, url: str | None) -> None:
    """The waiting event other_id and its sub-events become sub-events of root_id; other_id no longer waits."""
    Row = _model()
    with _session(url) as s:
        for row in s.scalars(db.select(Row).where(Row.parent_id == other_id)):
            row.parent_id = root_id
        row = s.get(Row, other_id)
        if row is not None:
            row.parent_id, row.notify_at = root_id, None
    from .store import changed

    changed()


def _send_now_if_pending(root_id: str, url: str | None) -> None:
    """A waiting incident goes out with the next tick (at once, not after its window)."""
    with _session(url) as s:
        row = s.get(_model(), root_id)
        if row is not None and row.notify_at is not None:
            row.notify_at = 0.0


def on_resolve(event: Event, cfg=None, now: float | None = None, url: str | None = None) -> bool:
    """After eventlog.resolve(): True: send the resolved message now. False: nothing (it was never sent: held or
    waiting; a sub-event) or later (after the checks). Never raises."""
    try:
        now = now or time.time()
        if event.severity == LOG or event.parent_id:
            return False
        if event.notify_at is not None or event.maintenance_id is not None:
            _set(event.id, url, notify_at=None, maintenance_id=None)  # nobody heard of it: nothing to tell
            return False
        if _checks and event.user_id is None and known(event.subject, url):
            _set(event.id, url, verify_at=now + settings(cfg)["verify_delay"], verify_state=PENDING)
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - send as before
        log.warning("incidents: resolved event %s: %s", event.id, exc)
        return True


# --- messages ------------------------------------------------------------------------------------------------------
def message(event: Event, url: str | None = None) -> Event:
    """The event as its notification shows it: with a line «Affected: N (names)» when it is an incident."""
    from ..module import N_
    from .store import children

    try:
        kids = children(event.id, url=url)
    except Exception:  # noqa: BLE001 - without the line
        return event
    if not kids:
        return event
    names = sorted({k.subject or k.title for k in kids})
    shown = ", ".join(names[:MAX_AFFECTED_NAMES]) + (", …" if len(names) > MAX_AFFECTED_NAMES else "")
    return replace(event, details=[[N_("Affected"), f"{len(kids)} ({shown})"], *event.details])


def partly(event: Event, result: CheckResult) -> Event:
    """The message «Partly resolved» of an incident a check didn't pass."""
    from ..module import N_

    details = [[N_("Not yet"), ", ".join(result.missing) or "-"]]
    if result.note:
        details.append([N_("Note"), result.note])
    return replace(event, status=OPEN, title=N_("Partly resolved: %(what)s"),
                   params={**(event.params or {}), "what": event.subject or event.title},
                   details=details + list(event.details))


def check(event: Event, url: str | None = None) -> CheckResult:
    """All registered checks of a resolved incident: ok when every check that says something says ok."""
    from .store import children

    kids = children(event.id, url=url)
    missing, notes, ok = [], [], True
    for fn in list(_checks):
        try:
            result = fn(event, kids)
        except Exception as exc:  # noqa: BLE001 - a broken check doesn't block the message forever
            log.warning("incidents: check %r of %s failed: %s", fn, event.id, exc)
            continue
        if result is None:
            continue
        if not result.ok:
            ok = False
            missing += [m for m in result.missing if m not in missing]
        if result.note:
            notes.append(result.note)
    return CheckResult(ok, missing, "; ".join(notes))


# --- the service's round ---------------------------------------------------------------------------------------------
def tick(notifier, cfg=None, now: float | None = None, url: str | None = None) -> dict:
    """Send the incidents whose window is over, release what a maintenance held, check resolved incidents (settings:
    cfg, else the notifier's). Returns the counts (sent, released, verified, partly, given_up)."""
    from .store import to_event

    now = now or time.time()
    conf = settings(cfg if cfg is not None else getattr(notifier, "cfg", None))
    Row = _model()
    out = {"sent": 0, "released": 0, "verified": 0, "partly": 0, "given_up": 0}
    with _session(url) as s:
        due = [to_event(r) for r in s.scalars(db.select(Row).where(Row.notify_at.is_not(None), Row.notify_at <= now))]
        held = [to_event(r) for r in s.scalars(db.select(Row).where(Row.maintenance_id.is_not(None)))]
        checks = [to_event(r) for r in s.scalars(db.select(Row).where(Row.verify_at.is_not(None),
                                                                      Row.verify_at <= now))]
    for ev in due:
        _set(ev.id, url, notify_at=None)
        if ev.status in ACTIVE and not ev.parent_id:
            notifier.send_event(message(ev, url), url=url)
            out["sent"] += 1
    active_ids = {m.id for m in maintenance.active(now, url)}
    for ev in held:
        if ev.maintenance_id in active_ids:
            continue
        other = maintenance.covering(ev.subject, now, url) if ev.status in ACTIVE else None
        if other is not None:
            _set(ev.id, url, maintenance_id=other.id)
            continue
        _set(ev.id, url, maintenance_id=None)
        if ev.status in ACTIVE and not ev.parent_id and ev.severity != LOG:
            notifier.send_event(message(replace(ev, maintenance_id=None), url), url=url)
            out["released"] += 1
    for ev in checks:
        if ev.status != RESOLVED:
            _set(ev.id, url, verify_at=None, verify_state="")
            continue
        result = check(ev, url)
        if result.ok:
            _set(ev.id, url, verify_at=None, verify_state=OK)
            notifier.send_event(ev, url=url)
            out["verified"] += 1
        elif now - (ev.resolved_ts or now) >= conf["verify_hours"] * 3600:
            _set(ev.id, url, verify_at=None, verify_state=GIVEN_UP)
            out["given_up"] += 1
        else:
            if ev.verify_state != PARTIAL:
                notifier.send_event(partly(ev, result), url=url)
                out["partly"] += 1
            _set(ev.id, url, verify_at=now + conf["verify_every"], verify_state=PARTIAL)
    return out
