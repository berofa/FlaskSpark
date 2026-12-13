"""The event log: what the sources of an application report (an alert, a finished job, «washing machine done»), in one
form, stored with severity and status, shown and sent the same way everywhere.

    from flaskspark.core import eventlog
    from flaskspark.core.eventlog import Event, Action

    done = eventlog.report(Event(source="backup", type="backup.failed", key="backup:db", severity=eventlog.CRITICAL,
                                 title=N_("Backup failed"), summary=N_("The copy of %(db)s did not pass its check."),
                                 params={"db": "app.db"}, details=[("Size", "0 B")],
                                 actions=[Action("backup.retry", N_("Try again"))]))
    if done.created or done.escalated: ...          # new, or more severe than before: worth telling someone
    eventlog.resolve("backup", "backup:db")         # the problem is over

- **Event** (model.Event): source, type, subject, severity, key, title, summary (English source texts with %(name)s
  of params), details (label, value), links (label, url), actions (Action: name, label, auto), data (kept, not
  shown), area (the application's area whose users may see it), user_id (the one user it belongs to: only they get
  it and see it, admins see it on the page).
- **Severities**: CRITICAL, WARNING, INFO, LOG (LOG is only kept, never sent). The source suggests one; an admin can
  set another per source and type (set_severity), applied to events reported later; the source's stays in
  `suggested`.
- **Status**: an event with a key is a problem: open -> acknowledged -> resolved. While it is active, the same source
  and key update it (count, last_ts, texts; the severity only rises) instead of adding a row. An event without a key
  has nothing to resolve (status "none").
- **Incidents**: an event can belong to another one (attach(event_id, incident_id), children(incident_id)): the
  incident tells, its events are shown with it.
- **Retention**: resolved events and those without a key are removed after `eventlog.retention_days` (per severity,
  RETENTION_DAYS); active problems stay. report() prunes at most once an hour.
- **Rendering** (render.render(event, kind)): one look for ntfy, mail and chat messages, within their limits.
- **Actions** (actions.sign / use, actions.register(name, handler)): buttons outside the application are signed links
  that expire and work once (/eventlog/action/<token>).
- **Subscriptions** (subscriptions.py, channels.py): every user decides which events reach them over which of their
  own channels (ntfy, mail, toast, …), when, and how often («Profile › Notifications»); without a rule nothing is
  sent. flaskspark.core.notify.Notifier.report() sends through them. A rule may collect what falls outside its window
  for a summary (digest.py), name conditions modules provide (conditions.py) and set per action a mode (auto, button,
  off); browser push is a kind of channel of its own (webpush.py).
- **Intake** (intake.py): events from outside (the event gateway, flaskspark.core.eventclient) come through the
  JetStream stream EVENTS; the notifications service reports them (config.yaml `notifications.intake`).

Tables: core_events, core_event_severities, core_event_action_uses, core_event_action_runs, core_notify_channels,
core_notify_rules, core_notify_sent, core_notify_digest, core_notify_keys (flaskspark.core.models).
"""

from __future__ import annotations

from .model import (ACKNOWLEDGED, ACTIVE, CRITICAL, INFO, LOG, NONE, OPEN, RESOLVED, SEVERITIES, WARNING, Action,
                    Event, EventError, more_severe)
from . import channels, conditions, digest, subscriptions, webpush
from .store import (RETENTION_DAYS, Reported, acknowledge, attach, children, get, kinds, prune, query, report, resolve,
                    retention, set_severity, severities, severity_for)

__all__ = [
    "ACKNOWLEDGED", "ACTIVE", "CRITICAL", "INFO", "LOG", "NONE", "OPEN", "RESOLVED", "SEVERITIES", "WARNING", "Action",
    "Event", "EventError", "more_severe", "RETENTION_DAYS", "Reported", "acknowledge", "attach", "children", "get",
    "kinds", "prune", "query", "report", "resolve", "retention", "set_severity", "severities", "severity_for",
    "channels", "conditions", "digest", "subscriptions", "webpush",
]
