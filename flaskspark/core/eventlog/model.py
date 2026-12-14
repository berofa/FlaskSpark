"""The event: what a source reports, in one form for every source (flaskspark.core.eventlog)."""

from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field

CRITICAL, WARNING, INFO, LOG = "critical", "warning", "info", "log"
SEVERITIES = (CRITICAL, WARNING, INFO, LOG)  # from the most to the least severe
RANK = {s: len(SEVERITIES) - i for i, s in enumerate(SEVERITIES)}  # critical 4 ... log 1

# The status: an event with a key is a problem (open -> acknowledged -> resolved); one without a key has nothing to
# resolve ("none", e.g. a finished job or «washing machine done").
OPEN, ACKNOWLEDGED, RESOLVED, NONE = "open", "acknowledged", "resolved", "none"
ACTIVE = (OPEN, ACKNOWLEDGED)


class EventError(ValueError):
    """An event that can't be stored (unknown severity, missing source, type or title)."""


def more_severe(a: str, b: str) -> str:
    """The more severe of two severities."""
    return a if RANK[a] >= RANK[b] else b


@dataclass
class Action:
    """Something an event offers (shut a host down, acknowledge): name (the handler, flaskspark.core.eventlog.actions),
    label (an English source text), auto (the source allows running it without a person)."""

    name: str
    label: str
    auto: bool = False


@dataclass
class Event:
    """An event. title and summary may be English source texts with %(name)s of `params` (translated when shown).
    details: (label, value) pairs, shown as a table; links: (label, url) pairs; data: what the source wants to keep
    (not shown); area: the application's area whose users may see it (None: the admins only); user_id: the one user
    it belongs to (e.g. their own price alarm): only that user gets and sees it (and the admins on the page), still
    within the area."""

    source: str
    type: str
    title: str
    severity: str = INFO
    subject: str = ""
    summary: str = ""
    key: str | None = None
    params: dict = field(default_factory=dict)
    details: list = field(default_factory=list)
    links: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    data: dict = field(default_factory=dict)
    area: str | None = None
    user_id: int | None = None
    ts: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # filled by the store
    suggested: str = ""
    status: str = ""
    last_ts: float = 0.0
    count: int = 1
    parent_id: str | None = None
    acknowledged_ts: float | None = None
    acknowledged_by: int | None = None
    resolved_ts: float | None = None
    notify_at: float | None = None  # the notification waits for the collection window (incidents)
    verify_at: float | None = None  # a resolved incident is checked then
    verify_state: str = ""  # pending, partial, ok, given_up
    maintenance_id: int | None = None  # reported during this maintenance: kept, not sent
    object_id: int | None = None  # the monitored object of its subject (objects.py)

    def check(self) -> None:
        if not self.source or not self.type or not self.title:
            raise EventError("an event needs a source, a type and a title")
        if self.severity not in SEVERITIES:
            raise EventError(f"unknown severity {self.severity!r} (one of {', '.join(SEVERITIES)})")
        self.details = [[str(label), "" if value is None else str(value)] for label, value in self.details]
        self.links = [[str(label), str(url)] for label, url in self.links]
        self.actions = [a if isinstance(a, Action) else Action(**a) for a in self.actions]

    def to_dict(self) -> dict:
        return {**asdict(self), "actions": [asdict(a) if isinstance(a, Action) else a for a in self.actions]}

    @classmethod
    def from_dict(cls, data: dict) -> Event:
        known = cls.__dataclass_fields__
        event = cls(**{k: v for k, v in data.items() if k in known})
        event.actions = [a if isinstance(a, Action) else Action(**a) for a in event.actions]
        return event
