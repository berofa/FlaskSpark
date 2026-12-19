"""The event log in the database (core_events, core_event_severities; flaskspark.core.eventlog).

Every change tells the browsers «eventlog changed» (flaskspark.core.events: ev.all.eventlog, without content: a page
asks again for what its user may see)."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass

from .. import db, events
from .model import ACKNOWLEDGED, ACTIVE, NONE, OPEN, RESOLVED, SEVERITIES, Event, EventError, more_severe

log = logging.getLogger(__name__)

# How long resolved events and events without a key stay (days); config.yaml `eventlog.retention_days` per severity.
RETENTION_DAYS = {"critical": 730, "warning": 365, "info": 90, "log": 30}
TOPIC = "eventlog"  # events.emit topic: ev.all.eventlog
PRUNE_EVERY = 3600.0  # seconds: report() prunes at most this often per process
_last_prune = 0.0


@dataclass
class Reported:
    """What report() did: the event as stored, whether it is new, whether an open one became more severe."""

    event: Event
    created: bool
    escalated: bool = False


def _session(url: str | None = None):
    return db.for_module(db.CORE, url).session()


def _model():
    from ..models import EventRow

    return EventRow


def changed() -> None:
    """Tell the browsers that the event log changed (never blocks or raises; nothing without NATS)."""
    events.emit(TOPIC)


def to_event(row) -> Event:
    return Event.from_dict({c: getattr(row, c) for c in Event.__dataclass_fields__ if hasattr(row, c)})


def severity_for(source: str, type_: str, suggested: str, url: str | None = None) -> str:
    """The severity of an event: the one an admin set for its source and type, else the source's."""
    from ..models import EventSeverity

    with _session(url) as s:
        row = s.get(EventSeverity, (source, type_))
        return row.severity if row else suggested


def set_severity(source: str, type_: str, severity: str | None, user_id: int | None = None,
                 url: str | None = None) -> None:
    """Set the severity of a source's type of event (None: the source's again). Applies to events reported later."""
    from ..models import EventSeverity

    if severity is not None and severity not in SEVERITIES:
        raise EventError(f"unknown severity {severity!r}")
    with _session(url) as s:
        row = s.get(EventSeverity, (source, type_))
        if severity is None:
            if row is None:
                return
            s.delete(row)
        elif row is None:
            s.add(EventSeverity(source=source, type=type_, severity=severity, user_id=user_id))
        else:
            row.severity, row.user_id, row.changed = severity, user_id, time.time()
    changed()


def severities(url: str | None = None) -> dict[tuple[str, str], str]:
    """The severities admins set: {(source, type): severity}."""
    from ..models import EventSeverity

    with _session(url) as s:
        return {(r.source, r.type): r.severity for r in s.scalars(db.select(EventSeverity))}


def report(event: Event, resolved: bool = False, cfg=None, url: str | None = None) -> Reported:
    """Store an event. With a key and an active (open or acknowledged) event of the same source, key and user
    (user_id, None: none), that one is updated instead (count, last_ts, texts, details; the severity only rises; the
    user stays). resolved: the problem is over already (stored as resolved, e.g. a check that failed and recovered
    between two runs)."""
    event.check()
    EventRow = _model()
    now = event.ts
    severity = severity_for(event.source, event.type, event.severity, url)
    object_id = _object_of(event.subject, url)
    with _session(url) as s:
        row = None
        if event.key:
            row = s.scalars(db.select(EventRow).where(EventRow.source == event.source, EventRow.key == event.key,
                                                      _of_user(EventRow, event.user_id),
                                                      EventRow.status.in_(ACTIVE))
                            .order_by(db.desc(EventRow.ts)).limit(1)).first()
        if row is not None:
            before = row.severity
            row.severity = more_severe(before, severity)
            row.suggested = more_severe(row.suggested, event.severity)
            row.count += 1
            row.last_ts = now
            row.title, row.summary, row.params = event.title, event.summary, event.params
            row.details, row.links, row.subject = event.details, event.links, event.subject or row.subject
            if event.subject:
                row.object_id = object_id
            row.actions = [a.__dict__ for a in event.actions]
            row.data = {**row.data, **event.data}
            if resolved:
                row.status, row.resolved_ts = RESOLVED, now
            s.flush()
            stored, created, escalated = to_event(row), False, row.severity != before
        else:
            status = (RESOLVED if resolved else OPEN) if event.key else NONE
            row = EventRow(id=event.id, ts=now, last_ts=now, count=1, source=event.source, type=event.type,
                           subject=event.subject, severity=severity, suggested=event.severity, key=event.key,
                           status=status, title=event.title, summary=event.summary, params=event.params,
                           details=event.details, links=event.links,
                           actions=[a.__dict__ for a in event.actions], data=event.data, area=event.area,
                           user_id=event.user_id, parent_id=event.parent_id, object_id=object_id,
                           resolved_ts=now if status == RESOLVED else None)
            s.add(row)
            s.flush()
            stored, created, escalated = to_event(row), True, False
    changed()
    _maybe_prune(cfg, url)
    return Reported(stored, created, escalated)


def resolve(source: str, key: str, summary: str | None = None, params: dict | None = None, ts: float | None = None,
            user_id: int | None = None, url: str | None = None) -> Event | None:
    """The active event of this source, key and user (user_id as in report(), None: none) is over: resolved (with a
    closing summary, optional). None when there is none."""
    EventRow = _model()
    with _session(url) as s:
        row = s.scalars(db.select(EventRow).where(EventRow.source == source, EventRow.key == key,
                                                  _of_user(EventRow, user_id), EventRow.status.in_(ACTIVE))
                        .order_by(db.desc(EventRow.ts)).limit(1)).first()
        if row is None:
            return None
        row.status, row.resolved_ts = RESOLVED, ts or time.time()
        if summary is not None:
            row.summary, row.params = summary, {**row.params, **(params or {})}
        s.flush()
        event = to_event(row)
    changed()
    return event


def acknowledge(event_id: str, user_id: int | None = None, url: str | None = None) -> Event | None:
    """Someone takes care of an open event (it stays active, a later report of its key still updates it)."""
    EventRow = _model()
    with _session(url) as s:
        row = s.get(EventRow, event_id)
        if row is None:
            return None
        if row.status != OPEN:
            return to_event(row)
        row.status, row.acknowledged_ts, row.acknowledged_by = ACKNOWLEDGED, time.time(), user_id
        s.flush()
        event = to_event(row)
    changed()
    return event


def note_action(event_id: str, note: dict, url: str | None = None) -> bool:
    """Add a note of an action that ran to the event (data["action_runs"], the newest last, at most 20). False when the
    event is gone."""
    EventRow = _model()
    with _session(url) as s:
        row = s.get(EventRow, event_id)
        if row is None:
            return False
        data = dict(row.data or {})
        data["action_runs"] = (list(data.get("action_runs") or []) + [note])[-20:]
        row.data = data
    changed()
    return True


def get(event_id: str, url: str | None = None) -> Event | None:
    with _session(url) as s:
        row = s.get(_model(), event_id)
        return to_event(row) if row else None


def _object_of(subject: str | None, url: str | None = None) -> int | None:
    from . import objects

    try:
        return objects.id_for(subject, url)
    except Exception as exc:  # noqa: BLE001 - the event counts more than its object
        log.warning("eventlog: the object of %r not found: %s", subject, exc)
        return None


def _visible(EventRow, areas: list[str | None], objects: set[int] | None):
    """In one of these areas, or (objects) of one of these monitored objects."""
    cond = _in_areas(EventRow, areas)
    if objects:
        cond = db.or_(cond, EventRow.object_id.in_(sorted(objects)))
    return cond


def _of_user(EventRow, user_id: int | None):
    """The condition «belongs to this user» (None: to no single user)."""
    return EventRow.user_id.is_(None) if user_id is None else EventRow.user_id == user_id


def _for_user(EventRow, user_id: int):
    """The condition «this user may see it as far as its user goes»: no single user's, or this user's."""
    return db.or_(EventRow.user_id.is_(None), EventRow.user_id == user_id)


def _in_areas(EventRow, areas: list[str | None]):
    """The condition «in one of these areas» (None in the list: without an area)."""
    named = [a for a in areas if a is not None]
    cond = EventRow.area.in_(named) if named else None
    if None in areas:
        cond = EventRow.area.is_(None) if cond is None else db.or_(cond, EventRow.area.is_(None))
    return cond if cond is not None else db.literal(False)


def _of_kinds(EventRow, kinds: Iterable[tuple[str, str | None]]):
    """The condition for query(kinds=...): one of the (source, type) pairs, type None: every type of the source."""
    conds = [EventRow.source == source if type_ is None else db.and_(EventRow.source == source, EventRow.type == type_)
             for source, type_ in dict.fromkeys(kinds)]
    return db.or_(*conds) if conds else EventRow.source.in_([])  # empty IN: no event


def query(*, source: str | None = None, type_: str | None = None, subject: str | None = None,
          severities: tuple[str, ...] | None = None, status: tuple[str, ...] | None = None,
          areas: list[str | None] | None = None, since: float | None = None, until: float | None = None,
          parent_id: str | None = None, top_level: bool = False, user_id: int | None = None,
          for_user: int | None = None, objects: set[int] | None = None, limit: int = 100, offset: int = 0,
          url: str | None = None, kinds: Iterable[tuple[str, str | None]] | None = None) -> list[Event]:
    """Events, newest first. kinds: only events of one of these (source, type) pairs, type None: every type of the
    source (together with source/type_: both must match; empty: none); subject: its subject contains this (any case); areas: only these (None in it: the events
    without an area; objects: or of one of these monitored objects, objects.readable()); top_level: no events that belong to an incident; user_id: only the events of this one user;
    for_user: what this user may see as far as the user of an event goes (the events of no single user and their own,
    never another user's; together with areas for a page; admins on a page: leave it out); offset: skip that many
    (pages)."""
    EventRow = _model()
    q = db.select(EventRow)
    if user_id is not None:
        q = q.where(EventRow.user_id == user_id)
    if for_user is not None:
        q = q.where(_for_user(EventRow, for_user))
    if source:
        q = q.where(EventRow.source == source)
    if type_:
        q = q.where(EventRow.type == type_)
    if kinds is not None:
        q = q.where(_of_kinds(EventRow, kinds))
    if subject:
        q = q.where(db.func.lower(EventRow.subject).contains(subject.lower(), autoescape=True))
    if severities:
        q = q.where(EventRow.severity.in_(severities))
    if status:
        q = q.where(EventRow.status.in_(status))
    if areas is not None:
        q = q.where(_visible(EventRow, areas, objects))
    if since is not None:
        q = q.where(EventRow.last_ts >= since)
    if until is not None:
        q = q.where(EventRow.ts < until)
    if parent_id is not None:
        q = q.where(EventRow.parent_id == parent_id)
    elif top_level:
        q = q.where(EventRow.parent_id.is_(None))
    with _session(url) as s:
        return [to_event(r) for r in s.scalars(q.order_by(db.desc(EventRow.ts)).offset(offset).limit(limit))]


def kinds(areas: list[str | None] | None = None, for_user: int | None = None, objects: set[int] | None = None,
          url: str | None = None) -> list[tuple[str, str]]:
    """The (source, type) pairs in the log (of these areas and for this user, as in query()), sorted: for filters and
    severities."""
    EventRow = _model()
    q = db.select(EventRow.source, EventRow.type).distinct()
    if areas is not None:
        q = q.where(_visible(EventRow, areas, objects))
    if for_user is not None:
        q = q.where(_for_user(EventRow, for_user))
    with _session(url) as s:
        return sorted((r[0], r[1]) for r in s.execute(q))


def attach(event_id: str, incident_id: str | None, url: str | None = None) -> bool:
    """Make an event part of an incident (another event), or none (None). False when one of them is not there."""
    EventRow = _model()
    if event_id == incident_id:
        raise EventError("an event can't be its own incident")
    with _session(url) as s:
        row = s.get(EventRow, event_id)
        if row is None or (incident_id is not None and s.get(EventRow, incident_id) is None):
            return False
        row.parent_id = incident_id
    changed()
    return True


def children(incident_id: str, url: str | None = None) -> list[Event]:
    """The events of an incident, oldest first."""
    return list(reversed(query(parent_id=incident_id, limit=10000, url=url)))


def retention(cfg=None) -> dict[str, float]:
    """Days per severity (config.yaml eventlog.retention_days over RETENTION_DAYS)."""
    if cfg is None:
        from .. import config

        cfg = config.load()
    own = ((cfg.section("eventlog") or {}).get("retention_days") or {}) if cfg is not None else {}
    out = dict(RETENTION_DAYS)
    for severity, days in own.items():
        if severity in out:
            try:
                out[severity] = float(days)
            except (TypeError, ValueError):
                log.warning("eventlog.retention_days.%s: not a number (%r), kept %s", severity, days, out[severity])
    return out


def prune(cfg=None, now: float | None = None, url: str | None = None) -> int:
    """Delete the events past their retention: resolved ones and those without a key (active problems stay, however
    old). Returns how many."""
    EventRow = _model()
    now = now or time.time()
    removed = 0
    with _session(url) as s:
        for severity, days in retention(cfg).items():
            if days <= 0:
                continue
            removed += s.execute(db.delete(EventRow).where(
                EventRow.severity == severity, EventRow.status.in_((RESOLVED, NONE)),
                EventRow.last_ts < now - days * 86400)).rowcount or 0
        if removed:
            from ..models import EventActionRun

            s.execute(db.delete(EventActionRun).where(EventActionRun.event_id.not_in(db.select(EventRow.id))))
    return removed


def _maybe_prune(cfg, url) -> None:
    global _last_prune
    if time.time() - _last_prune < PRUNE_EVERY:
        return
    _last_prune = time.time()
    try:
        removed = prune(cfg, url=url)
        if removed:
            log.info("event log: %s old events removed", removed)
    except Exception as exc:  # noqa: BLE001 - pruning must never stop a report
        log.warning("event log: pruning failed: %s", exc)
