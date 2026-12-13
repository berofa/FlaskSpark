"""Maintenance (flaskspark.core.eventlog): «node1: maintenance 30 min». While it lasts, the events of the subject and of
what depends on it (topology.py) are only kept, nobody is notified; what is still open when it ends is notified then
(incidents.tick). Every maintenance has an end (at most MAX_MINUTES); end_all() ends every active one (e.g. a nightly
job, so none is forgotten).

    from flaskspark.core.eventlog import maintenance

    m = maintenance.start("node1", 30, reason="kernel update", by="admin")
    maintenance.covering("web1")                       # the active maintenance that covers web1 (a guest of node1)
    maintenance.end(m.id, by="admin")                  # early
    maintenance.end_all(by="nightly check")

Starting and ending are LOG events of the source SOURCE (only in the history). The same operations over NATS: the
notifications service answers requests on REQUEST_SUBJECT ({"op": "start", "subject", "minutes", "reason", "by"},
{"op": "end", "id"}, {"op": "end_all"}, {"op": "list"}), the command line has `maintenance start|end|list`.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .. import db
from . import topology

log = logging.getLogger(__name__)

SOURCE = "maintenance"
MAX_MINUTES = 24 * 60
REQUEST_SUBJECT = "eventlog.maintenance"


class MaintenanceError(ValueError):
    """A maintenance that can't be started (no subject, no or a too long duration)."""


@dataclass
class Maintenance:
    id: int
    subject: str
    reason: str
    starts: float
    ends: float
    ended: float | None = None
    created_by: str = ""
    ended_by: str = ""

    def active(self, now: float | None = None) -> bool:
        now = now or time.time()
        return self.ended is None and self.starts <= now < self.ends

    def covers(self, subject: str | None, url: str | None = None) -> bool:
        return topology.depends_on(subject, self.subject, url)

    def to_dict(self) -> dict:
        return {"id": self.id, "subject": self.subject, "reason": self.reason, "starts": self.starts,
                "ends": self.ends, "ended": self.ended, "created_by": self.created_by, "ended_by": self.ended_by}


def _session(url: str | None = None):
    return db.for_module(db.CORE, url).session()


def _model():
    from ..models import EventMaintenance

    return EventMaintenance


def _of(row) -> Maintenance:
    return Maintenance(id=row.id, subject=row.subject, reason=row.reason, starts=row.starts, ends=row.ends,
                       ended=row.ended, created_by=row.created_by, ended_by=row.ended_by)


def _log(title: str, m: Maintenance, url: str | None = None, **params) -> None:
    from .model import LOG, Event
    from .store import report

    try:
        report(Event(source=SOURCE, type="maintenance", title=title, severity=LOG, subject=m.subject,
                     summary=m.reason, params={"subject": m.subject, **params}), url=url)
    except Exception as exc:  # noqa: BLE001 - only the history entry
        log.warning("maintenance %s: not logged: %s", m.id, exc)


def start(subject: str, minutes: float, reason: str = "", by: str = "", now: float | None = None,
          url: str | None = None) -> Maintenance:
    from ..module import N_

    name = topology.normalize(subject)
    if not name:
        raise MaintenanceError("a maintenance needs a subject")
    try:
        minutes = float(minutes)
    except (TypeError, ValueError):
        raise MaintenanceError("the duration is a number of minutes") from None
    if not 0 < minutes <= MAX_MINUTES:
        raise MaintenanceError(f"the duration is 1 to {MAX_MINUTES} minutes")
    now = now or time.time()
    Row = _model()
    with _session(url) as s:
        row = Row(subject=name, reason=str(reason or "")[:300], starts=now, ends=now + minutes * 60,
                  created_by=str(by or "")[:64])
        s.add(row)
        s.flush()
        m = _of(row)
    _log(N_("Maintenance of %(subject)s: %(minutes)s min"), m, url, minutes=f"{minutes:g}")
    return m


def end(maintenance_id: int, by: str = "", now: float | None = None, url: str | None = None) -> Maintenance | None:
    """End a maintenance early (None when there is none with this id or it is over already)."""
    from ..module import N_

    now = now or time.time()
    with _session(url) as s:
        row = s.get(_model(), int(maintenance_id))
        if row is None or row.ended is not None or row.ends <= now:
            return None
        row.ended, row.ended_by = now, str(by or "")[:64]
        m = _of(row)
    _log(N_("Maintenance of %(subject)s ended"), m, url)
    return m


def end_all(by: str = "", now: float | None = None, url: str | None = None) -> list[Maintenance]:
    """End every active maintenance."""
    return [m for m in (end(a.id, by=by, now=now, url=url) for a in active(now=now, url=url)) if m is not None]


def get(maintenance_id: int, url: str | None = None) -> Maintenance | None:
    with _session(url) as s:
        row = s.get(_model(), int(maintenance_id))
        return _of(row) if row is not None else None


def active(now: float | None = None, url: str | None = None) -> list[Maintenance]:
    now = now or time.time()
    Row = _model()
    try:
        with _session(url) as s:
            rows = s.scalars(db.select(Row).where(Row.ended.is_(None), Row.starts <= now, Row.ends > now)
                             .order_by(Row.ends))
            return [_of(r) for r in rows]
    except Exception as exc:  # noqa: BLE001 - e.g. the table before the migration: no maintenance
        log.debug("maintenance not readable: %s", exc)
        return []


def recent(limit: int = 20, url: str | None = None) -> list[Maintenance]:
    """The latest maintenances (active ones too), newest first."""
    Row = _model()
    with _session(url) as s:
        return [_of(r) for r in s.scalars(db.select(Row).order_by(db.desc(Row.starts)).limit(limit))]


def covering(subject: str | None, now: float | None = None, url: str | None = None) -> Maintenance | None:
    """The active maintenance that covers the subject (the one that lasts longest), None: none."""
    if not topology.normalize(subject):
        return None
    found = [m for m in active(now, url) if m.covers(subject, url)]
    return max(found, key=lambda m: m.ends) if found else None


def answer(request: dict, url: str | None = None) -> dict:
    """The answer to a request on REQUEST_SUBJECT: {"ok": True, ...} or {"ok": False, "error": ...}."""
    op = str(request.get("op") or "")
    try:
        if op == "start":
            m = start(request.get("subject") or "", request.get("minutes"), request.get("reason") or "",
                      by=request.get("by") or "nats", url=url)
            return {"ok": True, "maintenance": m.to_dict()}
        if op == "end":
            m = end(int(request.get("id") or 0), by=request.get("by") or "nats", url=url)
            return {"ok": m is not None, **({"maintenance": m.to_dict()} if m else {"error": "not active"})}
        if op == "end_all":
            return {"ok": True, "ended": [m.to_dict() for m in end_all(by=request.get("by") or "nats", url=url)]}
        if op == "list":
            return {"ok": True, "active": [m.to_dict() for m in active(url=url)]}
    except (MaintenanceError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": f"unknown op {op!r} (start, end, end_all, list)"}
