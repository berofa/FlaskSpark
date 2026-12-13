"""Summaries instead of dropping (flaskspark.core.eventlog.subscriptions): a rule with `outside: collect` keeps the
events that match it outside its window (or while its conditions don't hold) in core_notify_digest, and they go out
later as ONE message per user and channel:

- at the rule's digest_time ("HH:MM", local time: the next one after the event), or
- without a digest_time: as soon as the rule's window is open (and its conditions hold) again; a rule that is gone or
  switched off sends what it collected at once.

The notifications service calls flush() every minute (DIGEST_EVERY); an application without the service may call it
itself. The rows stay in the database until their summary was handed on (queued, sent or kept in the outbox), so a
restart loses nothing; a summary that can't be handed on is tried again at the next flush. LOG events are never
collected (they never match a rule). The same event twice (its problem, later its «resolved») is one line; a problem
that is resolved by the time the summary goes out is shown as resolved.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta

from .. import db
from ..module import N_
from .model import INFO, RANK, RESOLVED, Event

log = logging.getLogger(__name__)

DROP, COLLECT = "drop", "collect"
OUTSIDE = (DROP, COLLECT)
DIGEST_EVERY = 60.0  # seconds between two flushes of the notifications service
CATEGORY = "digest"


def _session(url: str | None = None):
    return db.for_module(db.CORE, url).session()


def next_at(clock: str, now: float) -> float:
    """The next time (seconds since the epoch) the local clock shows `clock` ("HH:MM") after `now`."""
    hours, minutes = (int(x) for x in clock.split(":"))
    current = datetime.fromtimestamp(now)
    at = current.replace(hour=hours, minute=minutes, second=0, microsecond=0)
    if at.timestamp() <= now:
        at = (current + timedelta(days=1)).replace(hour=hours, minute=minutes, second=0, microsecond=0)
    return at.timestamp()


def collect(user_id: int, channel_id: int, rule, event: Event, title: str, resolved: bool = False,
            now: float | None = None, url: str | None = None) -> None:
    """Keep an event for the user's channel (its summary is due at the rule's digest_time, else when the window
    opens). The same event again for the same channel updates its line."""
    from ..models import NotifyDigest

    now = now or time.time()
    due = next_at(rule.digest_time, now) if getattr(rule, "digest_time", None) else None
    with _session(url) as s:
        row = s.scalars(db.select(NotifyDigest).where(NotifyDigest.channel_id == channel_id,
                                                      NotifyDigest.event_id == event.id)).first()
        if row is None:
            s.add(NotifyDigest(user_id=user_id, channel_id=channel_id, rule_id=getattr(rule, "id", None),
                               event_id=event.id, resolved=resolved, severity=event.severity, title=title[:300],
                               ts=now, due=due))
            return
        row.resolved = row.resolved or resolved
        if RANK.get(event.severity, 0) > RANK.get(row.severity, 0):
            row.severity = event.severity
        row.title = title[:300] or row.title
        if due is not None and (row.due is None or due < row.due):
            row.due = due


def pending(user_id: int | None = None, url: str | None = None) -> list:
    """The collected rows (of one user), oldest first."""
    from ..models import NotifyDigest

    with _session(url) as s:
        query = db.select(NotifyDigest).order_by(NotifyDigest.ts, NotifyDigest.id)
        if user_id is not None:
            query = query.where(NotifyDigest.user_id == user_id)
        rows = list(s.scalars(query))
        s.expunge_all()
        return rows


def _rule_open(rule, user_id: int, now: float) -> bool:
    """Is the rule's window open and do its conditions hold now (a rule that is gone or off: yes, send it)?"""
    from . import conditions, subscriptions

    if rule is None or not rule.enabled:
        return True
    if not subscriptions.in_window(rule, datetime.fromtimestamp(now)):
        return False
    return conditions.holds(rule.conditions, conditions.Context(user_id, None, now))


def due(now: float | None = None, url: str | None = None) -> dict[tuple[int, int], list]:
    """(user id, channel id) -> the collected rows whose summary is due now: a channel with one due row sends all of
    its rows."""
    from ..models import NotifyRule
    from . import subscriptions

    now = now or time.time()
    rows = pending(url=url)
    rule_ids = {r.rule_id for r in rows if r.due is None and r.rule_id is not None}
    rules = {}
    if rule_ids:
        with _session(url) as s:
            rules = {r.id: subscriptions._rule(r) for r in s.scalars(db.select(NotifyRule)
                                                                     .where(NotifyRule.id.in_(rule_ids)))}
    by_channel: dict[tuple[int, int], list] = defaultdict(list)
    for row in rows:
        by_channel[(row.user_id, row.channel_id)].append(row)
    out = {}
    opened: dict[int | None, bool] = {}
    for key, group in by_channel.items():
        for row in group:
            if row.due is not None:
                ready = row.due <= now
            else:
                if row.rule_id not in opened:
                    opened[row.rule_id] = _rule_open(rules.get(row.rule_id), row.user_id, now)
                ready = opened[row.rule_id]
            if ready:
                out[key] = group
                break
    return out


def summary(rows: list, kind: str = "text", locale: str | None = None, click: str = "", now: float | None = None,
            url: str | None = None) -> dict:
    """The one message of collected rows (a notify entry): a line per event, oldest first, resolved ones marked."""
    from .. import i18n
    from . import render
    from .store import get

    now = now or time.time()
    lines, worst, events = [], None, {}
    for row in rows:
        line = events.get(row.event_id)
        if line is None:
            events[row.event_id] = line = {"ts": row.ts, "title": row.title, "severity": row.severity,
                                           "resolved": row.resolved}
        else:
            line["resolved"] = line["resolved"] or row.resolved
            line["title"] = row.title or line["title"]
            if RANK.get(row.severity, 0) > RANK.get(line["severity"], 0):
                line["severity"] = row.severity
    for event_id, line in events.items():
        try:
            current = get(event_id, url)
        except Exception:  # noqa: BLE001 - the line as collected
            current = None
        if current is not None and current.status == RESOLVED:
            line["resolved"] = True
        text = (N_("%(time)s %(title)s (resolved)") if line["resolved"] else N_("%(time)s %(title)s"))
        lines.append(i18n.gettext(text, locale=locale, time=render.clock(line["ts"], now), title=line["title"]))
        if not line["resolved"] and (worst is None or RANK.get(line["severity"], 0) > RANK.get(worst, 0)):
            worst = line["severity"]
    count = len(events)
    title = i18n.translations(locale).ngettext("Summary: %(num)s event", "Summary: %(num)s events", count) % {
        "num": count}
    limits = render.LIMITS.get(kind, render.Limits())
    severity = worst or INFO
    return {"ts": now, "title": title, "message": render.cut("\n".join(lines), limits.text_bytes),
            "priority": render.PRIORITY[severity], "tags": [render.TAG[severity] if worst else render.RESOLVED_TAG],
            "click": click, "category": CATEGORY, "severity": severity}


Sender = Callable[[object, object, dict], bool]  # (UserChannel, NotificationChannel, entry) -> handed on?


def flush(now: float | None = None, cfg=None, send: Sender | None = None, url: str | None = None) -> int:
    """Send the summaries that are due: per user and channel one message. The rows are taken out first (so another
    process does not send them too) and put back when the message could not be handed on. send(info, channel, entry)
    -> True when handed on (default: a Notifier: queued, sent or kept in the outbox). Returns the messages sent."""
    from .. import notify
    from ..models import NotifyDigest
    from . import subscriptions

    if cfg is None:
        from .. import config

        cfg = config.load()
    now = now or time.time()
    if send is None:
        notifier = notify.Notifier(cfg, channels_=[])
        send = lambda info, channel, entry: notifier._send_user(  # noqa: E731
            channel, info, entry, f"digest:{info.id}:{int(entry['ts'])}")
    click = (cfg.section("notifications") or {}).get("click", "") if cfg is not None else ""
    sent = 0
    for (user_id, channel_id), rows in due(now, url).items():
        ids = [r.id for r in rows]
        with _session(url) as s:
            taken = s.execute(db.delete(NotifyDigest).where(NotifyDigest.id.in_(ids))).rowcount or 0
            if taken != len(ids):  # another process took (some of) them
                s.rollback()
                continue
        info = subscriptions.load_channel(channel_id, url)
        channel = subscriptions.build(info, cfg) if info is not None and info.enabled else None
        if channel is None:
            log.info("notification summary of user %s: channel %s is gone, off or not available (%s events dropped)",
                     user_id, channel_id, len(rows))
            continue
        entry = {**summary(rows, channel.render_kind, notify.user_language(user_id, url), click, now, url),
                 "user_id": user_id}
        try:
            ok = send(info, channel, entry)
        except Exception as exc:  # noqa: BLE001 - kept for the next flush
            log.warning("notification summary of user %s: not sent (%s)", user_id, exc)
            ok = False
        if ok:
            sent += 1
            log.info("notification summary sent (user:%s): %s", channel_id, entry["title"])
            continue
        with _session(url) as s:  # back for the next flush
            for row in rows:
                s.add(NotifyDigest(user_id=row.user_id, channel_id=row.channel_id, rule_id=row.rule_id,
                                   event_id=row.event_id, resolved=row.resolved, severity=row.severity,
                                   title=row.title, ts=row.ts, due=row.due))
    return sent


def drop_channel(channel_id: int, url: str | None = None) -> None:
    """Forget what was collected for a channel (it is removed)."""
    from ..models import NotifyDigest

    with _session(url) as s:
        s.execute(db.delete(NotifyDigest).where(NotifyDigest.channel_id == channel_id))
