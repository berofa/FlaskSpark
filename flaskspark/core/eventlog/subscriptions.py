"""Who gets which event, when and over which channel: every user decides for themselves («Profile › Notifications»).
Without a rule a user gets nothing; the events stay in the event log either way. LOG events never notify.

- Channels (core_notify_channels): a user's own ways to be reached, of a kind (flaskspark.core.eventlog.channels:
  ntfy, mail, toast, or one a module registered); the secret field encrypted.
- Rules (core_notify_rules): a base rule per severity (critical, warning, info; at most one each) and exceptions (a
  source, a type or a subject (the same, any case), optionally a severity too). For an event the most specific
  matching exception wins (most conditions, then the oldest), else the base rule of its severity, else nothing. A rule
  names the channels (none: explicitly no notification), the weekdays and a time window (local time; over midnight
  when the end comes before the start: the part after midnight belongs to the day before), whether the «resolved»
  message goes out too, and a throttle (minutes: the same problem again within it is not sent again; a higher
  severity always is).
- Outside the window (or while one of the rule's conditions does not hold) an event is dropped, or, with
  `outside: collect`, kept and sent later as one summary per channel (flaskspark.core.eventlog.digest: at the rule's
  digest_time, else when its window opens).
- Conditions (flaskspark.core.eventlog.conditions): states the modules offer («holiday mode on», «nobody home»); all
  of a rule's conditions must hold at delivery time, an unknown answer counts as not met (and is logged).
- Actions (flaskspark.core.eventlog.actions): per action of an event a mode (Rule.actions, {name: {mode, days, start,
  end}}): "button" (the default: a signed link in the message), "auto" (run it when this rule delivers the event,
  once per event, only for an action the source allows to run without a person (Action.auto); outside the action's
  window or not allowed: a button), "off" (neither). A button's window: outside it there is no button.
- Who may get an event: only users who may see it, i.e. whose role may use its area (admins: everything; an event
  without an area: admins only), or whose role the event's monitored object is shared with (objects.py), read outside
  a request too (user_areas()). An event of one user (user_id) goes to
  that user only (still by their rules and areas), never to anyone else, admins included.
- Sent (core_notify_sent): what went to whom, for the throttle and so «resolved» goes only to users who got the
  problem. Rows older than SENT_DAYS go.

    for user_id, channel, rule in subscriptions.deliveries(event): ...     # sent now
    found = subscriptions.plan(event)       # .send (now) and .collect (for the summary): the Notifier uses this

Every function takes the user's id and touches only that user's rows (NotFound otherwise).
"""

from __future__ import annotations

import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from .. import db
from ..module import N_
from . import channels as channel_kinds
from . import conditions as condition_providers
from .actions import AUTO, BUTTON, MODES, OFF
from .channels import UserChannel
from .digest import COLLECT, DROP, OUTSIDE
from .model import CRITICAL, INFO, LOG, RANK, WARNING, Action, Event, EventError

log = logging.getLogger(__name__)

BASE_SEVERITIES = (CRITICAL, WARNING, INFO)
ALL_DAYS = tuple(range(7))  # 0 = Monday ... 6 = Sunday
PROBLEM, RESOLVED_KIND = "problem", "resolved"
SENT_DAYS = 30  # rows of core_notify_sent are kept this long
MAX_THROTTLE = 7 * 24 * 60  # minutes
PRUNE_EVERY = 3600.0
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_last_prune = 0.0


class SubscriptionError(EventError):
    """A channel or rule that can't be stored; template and params: the English source text for gettext."""

    def __init__(self, template: str, **params):
        self.template, self.params = template, params
        super().__init__(template % params if params else template)


class NotFound(SubscriptionError):
    """No such channel or rule of this user."""


@dataclass(frozen=True)
class Window:
    """Weekdays and a time window (as a rule's): days (0 = Monday), start and end ("HH:MM", both None: all day)."""

    days: tuple[int, ...] = ALL_DAYS
    start: str | None = None
    end: str | None = None


@dataclass(frozen=True)
class Rule:
    id: int
    user_id: int
    severity: str | None = None
    source: str | None = None
    type: str | None = None
    subject: str | None = None
    channels: tuple[int, ...] = ()
    days: tuple[int, ...] = ALL_DAYS
    start: str | None = None
    end: str | None = None
    resolved: bool = False
    throttle_minutes: int = 0
    enabled: bool = True
    created: float = field(default_factory=time.time)
    outside: str = DROP
    digest_time: str | None = None
    conditions: tuple[dict, ...] = ()
    actions: dict = field(default_factory=dict)

    @property
    def is_base(self) -> bool:
        """A base rule: a severity, no other condition."""
        return not (self.source or self.type or self.subject)

    @property
    def specificity(self) -> int:
        return sum(1 for c in (self.severity, self.source, self.type, self.subject) if c)

    def matches(self, event: Event) -> bool:
        if self.severity and self.severity != event.severity:
            return False
        if self.source and self.source != event.source:
            return False
        if self.type and self.type != event.type:
            return False
        return not self.subject or self.subject.lower() == (event.subject or "").lower()

    def action_setting(self, name: str) -> dict:
        """The stored setting of an action: {mode, days, start, end} (missing: a button, always)."""
        return dict(self.actions.get(name) or {})

    def action_mode(self, action: Action, when: datetime) -> str:
        """What this rule does with an action of an event delivered at `when`: AUTO, BUTTON or OFF. AUTO only for an
        action the source allows (Action.auto) and within the action's window, else a button; a button only within
        its window."""
        setting = self.action_setting(action.name)
        mode = setting.get("mode") or BUTTON
        window = Window(tuple(setting.get("days") if setting.get("days") is not None else ALL_DAYS),
                        setting.get("start"), setting.get("end"))
        inside = in_window(window, when)
        if mode == AUTO:
            return AUTO if action.auto and inside else BUTTON
        if mode == BUTTON:
            return BUTTON if inside else OFF
        return OFF


def _session(url: str | None = None):
    return db.for_module(db.CORE, url).session()


def _channel(row) -> UserChannel:
    return UserChannel(id=row.id, user_id=row.user_id, kind=row.kind, name=row.name, settings=dict(row.settings or {}),
                       enabled=bool(row.enabled), tested=row.tested, test_error=row.test_error, secret_enc=row.secret)


def _rule(row) -> Rule:
    return Rule(id=row.id, user_id=row.user_id, severity=row.severity, source=row.source, type=row.type,
                subject=row.subject, channels=tuple(int(c) for c in (row.channels or [])),
                days=tuple(int(d) for d in (row.days if row.days is not None else ALL_DAYS)), start=row.start,
                end=row.end, resolved=bool(row.resolved), throttle_minutes=int(row.throttle_minutes or 0),
                enabled=bool(row.enabled), created=row.created, outside=row.outside or DROP,
                digest_time=row.digest_time, conditions=tuple(dict(c) for c in (row.conditions or [])),
                actions={str(k): dict(v) for k, v in (row.actions or {}).items()})


def _box():
    from .. import secrets

    return secrets.for_module(channel_kinds.SECRET_NAME)


# --- channels ---------------------------------------------------------------------------------------------------------
def channels_of(user_id: int, url: str | None = None) -> list[UserChannel]:
    from ..models import NotifyChannel

    with _session(url) as s:
        rows = s.scalars(db.select(NotifyChannel).where(NotifyChannel.user_id == user_id).order_by(NotifyChannel.id))
        return [_channel(r) for r in rows]


def _own_channel(s, user_id: int, channel_id):
    from ..models import NotifyChannel

    try:
        row = s.get(NotifyChannel, int(channel_id))
    except (TypeError, ValueError):
        row = None
    if row is None or row.user_id != user_id:
        raise NotFound(N_("Unknown channel."))
    return row


def get_channel(user_id: int, channel_id: int, url: str | None = None) -> UserChannel:
    with _session(url) as s:
        return _channel(_own_channel(s, user_id, channel_id))


def load_channel(channel_id: int, url: str | None = None) -> UserChannel | None:
    """Any user's channel by its id (the notifications service), None when it is gone."""
    from ..models import NotifyChannel

    with _session(url) as s:
        row = s.get(NotifyChannel, int(channel_id))
        return _channel(row) if row is not None else None


def _name(name, kind) -> str:
    text = str(name or "").strip() or kind.label
    if len(text) > 100:
        raise SubscriptionError(N_("The name is too long."))
    return text


def _kind(key: str, cfg=None):
    kind = channel_kinds.get(key or "")
    if kind is None or not kind.usable(cfg):
        raise SubscriptionError(N_("This kind of channel is not available."))
    return kind


def _clean(kind, data: dict, previous: dict | None = None, cfg=None):
    try:
        return kind.clean(data or {}, previous, cfg)
    except channel_kinds.ChannelError as exc:
        raise SubscriptionError(exc.template, **exc.params) from exc


def add_channel(user_id: int, kind: str, name: str = "", settings: dict | None = None, cfg=None,
                url: str | None = None) -> UserChannel:
    """A new channel of the user (its fields checked, the secret encrypted)."""
    from ..models import NotifyChannel

    found = _kind(kind, cfg)
    clean, secret = _clean(found, settings or {}, cfg=cfg)
    with _session(url) as s:
        row = NotifyChannel(user_id=user_id, kind=found.key, name=_name(name, found), settings=clean,
                            secret=_box().encrypt(secret) if secret else None, enabled=True, created=time.time())
        s.add(row)
        s.flush()
        return _channel(row)


def update_channel(user_id: int, channel_id: int, name: str | None = None, settings: dict | None = None,
                   enabled: bool | None = None, url: str | None = None) -> UserChannel:
    """Change a channel: name, settings (an empty secret keeps the stored one), switched on or off."""
    with _session(url) as s:
        row = _own_channel(s, user_id, channel_id)
        kind = channel_kinds.get(row.kind)
        if name is not None:
            row.name = _name(name, kind) if kind else str(name).strip()[:100] or row.name
        if settings is not None:
            if kind is None:
                raise SubscriptionError(N_("This kind of channel is not available."))
            clean, secret = _clean(kind, settings, row.settings)
            row.settings = clean
            if secret:
                row.secret = _box().encrypt(secret)
            row.tested, row.test_error = None, None
        if enabled is not None:
            row.enabled = bool(enabled)
        s.flush()
        return _channel(row)


def delete_channel(user_id: int, channel_id: int, url: str | None = None) -> None:
    """Remove a channel; the rules no longer name it, what was collected for it is dropped."""
    from ..models import NotifyDigest, NotifyRule

    with _session(url) as s:
        row = _own_channel(s, user_id, channel_id)
        gone = row.id
        s.delete(row)
        s.execute(db.delete(NotifyDigest).where(NotifyDigest.channel_id == gone))
        for rule in s.scalars(db.select(NotifyRule).where(NotifyRule.user_id == user_id)):
            if gone in (rule.channels or []):
                rule.channels = [c for c in rule.channels if c != gone]


def disable_channel(channel_id: int, reason: str, url: str | None = None) -> None:
    """Switch any user's channel off with a reason (shown as its test error), e.g. a browser's push subscription that
    expired: a channel kind's deliver() calls it before it raises notify.Undeliverable."""
    from ..models import NotifyChannel

    with _session(url) as s:
        row = s.get(NotifyChannel, int(channel_id))
        if row is not None:
            row.enabled, row.tested, row.test_error = False, time.time(), reason[:500]
    log.warning("notification channel %s switched off: %s", channel_id, reason)


def record_test(channel_id: int, error: str | None, url: str | None = None) -> None:
    from ..models import NotifyChannel

    with _session(url) as s:
        row = s.get(NotifyChannel, channel_id)
        if row is not None:
            row.tested, row.test_error = time.time(), (error[:500] if error else None)


def build(channel: UserChannel, cfg=None):
    """The NotificationChannel of a stored channel; None when its kind is unknown or not available now."""
    kind = channel_kinds.get(channel.kind)
    if kind is None or not kind.usable(cfg):
        return None
    return kind.channel(channel)


def send_test(user_id: int, channel_id: int, cfg=None, locale: str | None = None, url: str | None = None) -> str | None:
    """Send a short test message over the channel now (not queued); keeps the result. None when it went out, else
    the error (a text)."""
    from .. import i18n, notify

    channel = get_channel(user_id, channel_id, url)
    kind = channel_kinds.get(channel.kind)
    built = build(channel, cfg)
    if built is None:
        error = i18n.gettext(N_("This kind of channel is not available."), locale=locale)
    else:
        entry = {"ts": time.time(), "title": i18n.gettext(N_("Test message"), locale=locale),
                 "message": i18n.gettext(N_("This channel works: the notifications of the event log reach you here."),
                                         locale=locale),
                 "priority": notify.DEFAULT, "tags": ["white_check_mark"], "click": "", "severity": INFO}
        try:
            if kind.test is not None:
                kind.test(channel, entry)
            else:
                built.deliver(entry)
            error = None
        except Exception as exc:  # noqa: BLE001 - the error is the answer
            error = str(exc) or type(exc).__name__
    record_test(channel.id, error, url)
    return error


# --- rules ------------------------------------------------------------------------------------------------------------
def rules_of(user_id: int, url: str | None = None) -> list[Rule]:
    from ..models import NotifyRule

    with _session(url) as s:
        rows = s.scalars(db.select(NotifyRule).where(NotifyRule.user_id == user_id).order_by(NotifyRule.id))
        return [_rule(r) for r in rows]


def _own_rule(s, user_id: int, rule_id):
    from ..models import NotifyRule

    try:
        row = s.get(NotifyRule, int(rule_id))
    except (TypeError, ValueError):
        row = None
    if row is None or row.user_id != user_id:
        raise NotFound(N_("Unknown rule."))
    return row


def _text(value, size: int) -> str | None:
    text = str(value or "").strip()
    if len(text) > size:
        raise SubscriptionError(N_("A condition is too long."))
    return text or None


def _ints(value) -> list[int]:
    if value is None or value == "":
        return []
    if not isinstance(value, list | tuple):
        value = [value]
    try:
        return [int(v) for v in value if str(v).strip() != ""]
    except (TypeError, ValueError):
        raise SubscriptionError(N_("Not a valid list of numbers.")) from None


def _clock(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) == 4 and text[1] == ":":
        text = "0" + text
    if not TIME_RE.match(text[:5]):
        raise SubscriptionError(N_("Times are written as HH:MM."))
    return text[:5]


def _flag(value) -> bool:
    return value in (True, 1) or str(value).lower() in ("1", "true", "on", "yes")


def _days(value, default=ALL_DAYS) -> list[int]:
    days = sorted(set(_ints(value))) if value is not None else list(default)
    if not days:
        raise SubscriptionError(N_("Choose at least one weekday."))
    if any(d not in ALL_DAYS for d in days):
        raise SubscriptionError(N_("Unknown weekday."))
    return days


def _window(data: dict, prefix: str = "") -> tuple[list[int], str | None, str | None]:
    days = _days(data[f"{prefix}days"]) if f"{prefix}days" in data else list(ALL_DAYS)
    start, end = _clock(data.get(f"{prefix}start")), _clock(data.get(f"{prefix}end"))
    if (start is None) != (end is None):
        raise SubscriptionError(N_("A time window needs a start and an end."))
    return days, start, end


def clean_conditions(value) -> list[dict]:
    """A rule's conditions: [{provider, value}] (or "provider:value" texts; empty ones are left out), each of a
    registered provider and one of its options."""
    if value is None or value == "":
        return []
    if not isinstance(value, list | tuple):
        value = [value]
    out = []
    for item in value:
        if isinstance(item, dict):
            key, option = str(item.get("provider") or ""), str(item.get("value") or "")
        else:
            key, _, option = str(item or "").partition(":")
        key, option = key.strip(), option.strip()
        if not key and not option:
            continue
        provider = condition_providers.get(key)
        if provider is None:
            raise SubscriptionError(N_("Unknown condition."))
        if option not in {v for v, _label in provider.choices()}:
            raise SubscriptionError(N_("Unknown condition."))
        if {"provider": key, "value": option} not in out:
            out.append({"provider": key, "value": option})
    if len(out) > condition_providers.MAX_CONDITIONS:
        raise SubscriptionError(N_("Too many conditions."))
    return out


def clean_actions(value) -> dict:
    """A rule's modes of actions: {name: {mode, days?, start?, end?}}; "button" always (the default) is not kept."""
    if value is None or value == "":
        return {}
    if not isinstance(value, dict):
        raise SubscriptionError(N_("Unknown action mode."))
    out = {}
    for name, setting in value.items():
        name = str(name or "").strip()
        if not name or len(name) > 64:
            raise SubscriptionError(N_("Unknown action."))
        setting = setting if isinstance(setting, dict) else {"mode": setting}
        mode = str(setting.get("mode") or BUTTON)
        if mode not in MODES:
            raise SubscriptionError(N_("Unknown action mode."))
        days, start, end = _window(setting)
        if mode == BUTTON and start is None and days == list(ALL_DAYS):
            continue
        kept = {"mode": mode}
        if days != list(ALL_DAYS):
            kept["days"] = days
        if start is not None:
            kept.update(start=start, end=end)
        out[name] = kept
    return out


def clean_rule(s, user_id: int, data: dict, rule_id: int | None = None) -> dict:
    """The columns of a rule from a form's data, checked."""
    from ..models import NotifyChannel, NotifyRule

    severity = _text(data.get("severity"), 16)
    if severity is not None and severity not in BASE_SEVERITIES:
        raise SubscriptionError(N_("Unknown severity."))
    source, type_ = _text(data.get("source"), 64), _text(data.get("type"), 64)
    subject = _text(data.get("subject"), 200)
    if not (severity or source or type_ or subject):
        raise SubscriptionError(N_("A rule needs a severity or a condition."))
    if not (source or type_ or subject):  # a base rule: one per severity
        query = db.select(NotifyRule).where(NotifyRule.user_id == user_id, NotifyRule.severity == severity,
                                            NotifyRule.source.is_(None), NotifyRule.type.is_(None),
                                            NotifyRule.subject.is_(None))
        if rule_id is not None:
            query = query.where(NotifyRule.id != rule_id)
        if s.scalars(query).first() is not None:
            raise SubscriptionError(N_("There is a rule for this severity already."))
    ids = sorted(set(_ints(data.get("channels"))))
    if ids:
        own = set(s.scalars(db.select(NotifyChannel.id).where(NotifyChannel.user_id == user_id,
                                                              NotifyChannel.id.in_(ids))))
        if own != set(ids):
            raise NotFound(N_("Unknown channel."))
    days, start, end = _window(data)
    outside = str(data.get("outside") or DROP)
    if outside not in OUTSIDE:
        raise SubscriptionError(N_("Unknown choice for outside the window."))
    digest_time = _clock(data.get("digest_time")) if outside == COLLECT else None
    try:
        throttle = int(data.get("throttle_minutes") or 0)
    except (TypeError, ValueError):
        raise SubscriptionError(N_("The pause must be a whole number of minutes.")) from None
    if not 0 <= throttle <= MAX_THROTTLE:
        raise SubscriptionError(N_("The pause must be between 0 and %(max)s minutes."), max=MAX_THROTTLE)
    return {"severity": severity, "source": source, "type": type_, "subject": subject, "channels": ids, "days": days,
            "start": start, "end": end, "resolved": _flag(data.get("resolved")), "throttle_minutes": throttle,
            "enabled": _flag(data.get("enabled", True)), "outside": outside, "digest_time": digest_time,
            "conditions": clean_conditions(data.get("conditions")), "actions": clean_actions(data.get("actions"))}


def save_rule(user_id: int, data: dict, rule_id: int | None = None, url: str | None = None) -> Rule:
    """A new rule of the user, or a change of one of theirs (rule_id). data: severity, source, type, subject,
    channels (ids of the user's channels), days, start, end, resolved, throttle_minutes, enabled, outside ("drop" or
    "collect"), digest_time ("HH:MM" or empty: when the window opens), conditions ([{provider, value}] or
    ["provider:value"]), actions ({name: {mode: auto|button|off, days, start, end}})."""
    from ..models import NotifyRule

    with _session(url) as s:
        row = _own_rule(s, user_id, rule_id) if rule_id is not None else None
        values = clean_rule(s, user_id, data, row.id if row is not None else None)
        if row is None:
            row = NotifyRule(user_id=user_id, created=time.time())
            s.add(row)
        for key, value in values.items():
            setattr(row, key, value)
        s.flush()
        return _rule(row)


def delete_rule(user_id: int, rule_id: int, url: str | None = None) -> None:
    with _session(url) as s:
        s.delete(_own_rule(s, user_id, rule_id))


# --- matching ---------------------------------------------------------------------------------------------------------
def match(event: Event, rules, fallback: bool = False) -> Rule | None:
    """The rule that decides for an event: the most specific enabled exception that matches it (most conditions,
    then the lowest id), else the enabled base rule of its severity, else None. LOG events: None. fallback (an event
    the user asked for, e.g. the result of a job they started by hand): without a base rule of its severity, the base
    rule of the next more severe one that has one."""
    if event.severity == LOG:
        return None
    exceptions = [r for r in rules if r.enabled and not r.is_base and r.matches(event)]
    if exceptions:
        return sorted(exceptions, key=lambda r: (-r.specificity, r.id))[0]
    severities = [event.severity]
    if fallback:
        severities += sorted((s for s in BASE_SEVERITIES if RANK[s] > RANK[event.severity]), key=RANK.get)
    for severity in severities:
        base = [r for r in rules if r.enabled and r.is_base and r.severity == severity]
        if base:
            return min(base, key=lambda r: r.id)
    return None


def _minutes(text: str) -> int:
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


def in_window(rule: Rule | Window, when: datetime) -> bool:
    """Is `when` (local time) within the rule's (or a Window's) weekdays and time window? A window over midnight (end
    before start): the part after midnight belongs to the day before. Start equal to end: the whole day."""
    day = when.weekday()
    if not rule.start or not rule.end:
        return day in rule.days
    start, end, now = _minutes(rule.start), _minutes(rule.end), when.hour * 60 + when.minute
    if start == end:
        return day in rule.days
    if start < end:
        return day in rule.days and start <= now < end
    if now >= start:
        return day in rule.days
    return now < end and (day - 1) % 7 in rule.days


# --- who may see what (outside a request too) ------------------------------------------------------------------------
_USERS = db.table("user", db.column("id"), db.column("role_id"), db.column("admin"))
_ROLES = db.table("roles", db.column("id"), db.column("name"), db.column("is_admin"))


def _has_admin_flag(s) -> bool:
    """FlaskSpark's users have the admin flag only with the OAuth sign-in."""
    return "admin" in db.column_names(s, "user")


def user_areas(user_id: int, cfg=None, url: str | None = None) -> frozenset[str] | None:
    """The areas a user's role may use: None = everything (an admin role or the user's admin flag), else the keys
    (the matrix core_role_area, a missing cell as the area's defaults). A user that is gone (or no sign-in): none."""
    from .. import config, modules
    from ..models import RoleArea
    from ..web.access import areas

    cfg = cfg if cfg is not None else config.load()
    with _session(url) as s:
        if not (db.has_table(s, "user") and db.has_table(s, "roles")):
            return frozenset()
        user = s.execute(db.select(_USERS.c.id, _USERS.c.role_id).where(_USERS.c.id == user_id)).first()
        if user is None:
            return frozenset()
        if _has_admin_flag(s) and s.execute(db.select(_USERS.c.admin).where(_USERS.c.id == user_id)).scalar():
            return None
        role = None
        if user.role_id is not None:
            role = s.execute(db.select(_ROLES.c.id, _ROLES.c.name, _ROLES.c.is_admin)
                             .where(_ROLES.c.id == user.role_id)).first()
        if role is None:
            return frozenset()
        if role.is_admin:
            return None
        cells = {r.area: bool(r.allowed) for r in s.scalars(db.select(RoleArea).where(RoleArea.role_id == role.id))}
    known = areas(modules.load(cfg))
    return frozenset(k for k, a in known.items() if cells.get(k, role.name in a.defaults))


def visible(event: Event, allowed: frozenset[str] | None, objects: set[int] | None = None) -> bool:
    """May a user with these areas (user_areas()) see the event? Without an area: admins only; objects (the monitored
    objects shared with the user's role, objects.readable()): an event of one of them too."""
    if allowed is None:
        return True
    if objects and event.object_id is not None and event.object_id in objects:
        return True
    return event.area is not None and event.area in allowed


def _readable(user_id: int, allowed, cfg=None, url: str | None = None) -> set[int] | None:
    """The monitored objects shared with the user (only asked when the event's object could matter)."""
    if allowed is None:
        return None
    from . import objects

    try:
        return objects.readable(user_id, cfg, url)
    except Exception as exc:  # noqa: BLE001 - the areas still count
        log.warning("subscriptions: the objects of user %s not readable: %s", user_id, exc)
        return set()


# --- sent: throttle and «resolved» -----------------------------------------------------------------------------------
def throttle_key(event: Event) -> str:
    return (event.key or f"{event.type}:{event.subject}")[:200]


def _throttled(s, user_id: int, event: Event, minutes: int, now: float) -> bool:
    """The same problem (source and throttle key) went to the user within `minutes` with the same or a higher
    severity."""
    from ..models import NotifySent

    if minutes <= 0:
        return False
    rows = s.scalars(db.select(NotifySent).where(
        NotifySent.user_id == user_id, NotifySent.source == event.source, NotifySent.throttle_key == throttle_key(event),
        NotifySent.kind == PROBLEM, NotifySent.ts >= now - minutes * 60))
    return any(RANK.get(r.severity, 0) >= RANK[event.severity] for r in rows)


def _got_problem(s, user_id: int, event_id: str) -> bool:
    from ..models import NotifySent

    return s.scalars(db.select(NotifySent.id).where(NotifySent.user_id == user_id, NotifySent.event_id == event_id,
                                                    NotifySent.kind == PROBLEM).limit(1)).first() is not None


def record_sent(user_id: int, event: Event, resolved: bool = False, now: float | None = None,
                url: str | None = None) -> None:
    """The event went to the user (a problem, or its «resolved»)."""
    from ..models import NotifySent

    with _session(url) as s:
        s.add(NotifySent(user_id=user_id, event_id=event.id, source=event.source, throttle_key=throttle_key(event),
                         kind=RESOLVED_KIND if resolved else PROBLEM, severity=event.severity, ts=now or time.time()))
    _maybe_prune(url)


def prune_sent(now: float | None = None, url: str | None = None) -> int:
    from ..models import NotifySent

    with _session(url) as s:
        return s.execute(db.delete(NotifySent).where(
            NotifySent.ts < (now or time.time()) - SENT_DAYS * 86400)).rowcount or 0


def _maybe_prune(url) -> None:
    global _last_prune
    if time.time() - _last_prune < PRUNE_EVERY:
        return
    _last_prune = time.time()
    try:
        prune_sent(url=url)
    except Exception as exc:  # noqa: BLE001 - pruning must never stop a message
        log.warning("notifications sent: pruning failed: %s", exc)


# --- who gets an event -----------------------------------------------------------------------------------------------
@dataclass
class Plan:
    """Where an event goes: send (now) and collect (for a summary, flaskspark.core.eventlog.digest), each a list of
    (user id, channel, rule)."""

    send: list = field(default_factory=list)
    collect: list = field(default_factory=list)


def plan(event: Event, resolved: bool = False, now: float | None = None, cfg=None, url: str | None = None,
         fallback: bool = False) -> Plan:
    """Where an event goes now: for users whose rule matches it (match()) and who may see it (its area; an event with
    a user_id: that user only), not throttled; resolved: only with the rule's «resolved» and when the user got the
    problem (or it was collected). Within the rule's window and with its conditions holding: send; else, with
    `outside: collect`, collect; else nothing. Only enabled channels of a kind available now. fallback: see match()."""
    from ..models import NotifyChannel, NotifyRule

    out = Plan()
    if event.severity == LOG:
        return out
    if cfg is None:
        from .. import config

        cfg = config.load()
    now = now or time.time()
    when = datetime.fromtimestamp(now)
    usable: dict[str, bool] = {}
    with _session(url) as s:
        by_user: dict[int, list[Rule]] = defaultdict(list)
        rules_q = db.select(NotifyRule).where(NotifyRule.enabled.is_(True))
        if event.user_id is not None:  # one user's own event: only that user may get it
            rules_q = rules_q.where(NotifyRule.user_id == event.user_id)
        for row in s.scalars(rules_q):
            by_user[row.user_id].append(_rule(row))
        for user_id, rules in sorted(by_user.items()):
            rule = match(event, rules, fallback)
            if rule is None or not rule.channels:
                continue
            allowed = user_areas(user_id, cfg, url)
            if not visible(event, allowed, _readable(user_id, allowed, cfg, url)):
                continue
            if resolved:
                if not rule.resolved or not _got_problem(s, user_id, event.id):
                    continue
            elif _throttled(s, user_id, event, rule.throttle_minutes, now):
                continue
            inside = in_window(rule, when) and condition_providers.holds(
                rule.conditions, condition_providers.Context(user_id, event, now))
            if not inside and rule.outside != COLLECT:
                continue
            rows = s.scalars(db.select(NotifyChannel).where(NotifyChannel.user_id == user_id,
                                                            NotifyChannel.id.in_(rule.channels),
                                                            NotifyChannel.enabled.is_(True))
                             .order_by(NotifyChannel.id))
            for row in rows:
                kind = channel_kinds.get(row.kind)
                if kind is None:
                    continue
                if row.kind not in usable:
                    usable[row.kind] = kind.usable(cfg)
                if usable[row.kind]:
                    (out.send if inside else out.collect).append((user_id, _channel(row), rule))
    return out


def deliveries(event: Event, resolved: bool = False, now: float | None = None, cfg=None,
               url: str | None = None) -> list[tuple[int, UserChannel, Rule]]:
    """(user id, channel, rule) for every channel an event goes to now (plan().send: within the rule's window and
    conditions; what a rule collects for a summary is not in it)."""
    return plan(event, resolved, now, cfg, url).send


def window_text(rule: Rule) -> str:
    """The rule's window for people, e.g. "22:00–06:00"; "" when always."""
    return f"{rule.start}–{rule.end}" if rule.start and rule.end else ""


__all__ = [
    "ALL_DAYS", "AUTO", "BASE_SEVERITIES", "BUTTON", "COLLECT", "DROP", "NotFound", "OFF", "Plan", "Rule",
    "SubscriptionError", "UserChannel", "Window", "add_channel", "build", "channels_of", "clean_actions",
    "clean_conditions", "delete_channel", "delete_rule", "deliveries", "disable_channel", "get_channel", "in_window",
    "load_channel", "match", "plan", "prune_sent", "record_sent", "record_test", "rules_of", "save_rule", "send_test",
    "throttle_key", "update_channel", "user_areas", "visible", "window_text",
]
