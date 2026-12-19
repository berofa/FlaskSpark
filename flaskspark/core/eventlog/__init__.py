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
- **Monitored objects** (objects.py): the directory of what is watched (hosts, guests, containers, websites, jobs,
  …) with their dependencies and checks, by hand or found by the application's providers; an event belongs to the
  object of its subject, and an object an admin shares with a role shows its events to that role, beyond the areas
  («Settings › Objects»). Check systems read their targets from it (objects.targets(), e.g. Prometheus http_sd).
- **Incidents** (incidents.py): an event can belong to another one (attach(event_id, incident_id),
  children(incident_id)): the incident tells, its events are shown with it. The Notifier files events into incidents
  by the topology (topology.py: what depends on what, the objects' dependencies), lets warnings and infos of
  known subjects wait for the collection window, sends critical ones at once, and sends the resolved message of an
  incident only once the application's checks pass («partly resolved» until then).
- **Maintenance** (maintenance.py): a subject (and what depends on it) under maintenance: its events are only kept;
  what is still open at the end is notified then. Command line `maintenance`, NATS requests on eventlog.maintenance.
- **Jobs** (jobs.py): scripts and timers report every run (job.run); an admin sets a job's schedule (a check of its object), a missing run
  is reported (job.missed) and resolved by the next one. A start by hand (job.start with data.user_id): the first run
  after it goes to that user, an ok one too (jobs.claim_start, notify.Notifier). Command line `jobs list|set`.
- **Rules for the sources** (actionrules.py): the rules' action settings in the NATS bucket event_actions, for sources
  that act on their own (e.g. shut a host down at night).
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
core_notify_rules, core_notify_sent, core_notify_digest, core_notify_keys, core_event_maintenance, core_monitor_objects,
core_monitor_links (flaskspark.core.models).
"""

from __future__ import annotations

from .model import (ACKNOWLEDGED, ACTIVE, CRITICAL, INFO, LOG, NONE, OPEN, RESOLVED, SEVERITIES, WARNING, Action,
                    Event, EventError, more_severe)
from . import (actionrules, channels, conditions, digest, incidents, jobs, maintenance, objects, subscriptions, topology,
               webpush)
from .store import (RETENTION_DAYS, Reported, acknowledge, attach, children, get, kinds, prune, query, report, resolve,
                    retention, set_severity, severities, severity_for)

__all__ = [
    "ACKNOWLEDGED", "ACTIVE", "CRITICAL", "INFO", "LOG", "NONE", "OPEN", "RESOLVED", "SEVERITIES", "WARNING", "Action",
    "Event", "EventError", "more_severe", "RETENTION_DAYS", "Reported", "acknowledge", "attach", "children", "get",
    "kinds", "prune", "query", "report", "resolve", "retention", "set_severity", "severities", "severity_for",
    "actionrules", "channels", "conditions", "digest", "incidents", "jobs", "maintenance", "objects", "subscriptions",
    "topology", "webpush",
]
