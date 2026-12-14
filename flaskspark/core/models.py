"""The core's own tables (manifest MODELS of flaskspark.core.core_module.Core), on the database API like every module's:

    core_settings       the settings of config.yaml the admins changed (flaskspark.core.settings)
    core_role_area      which role may use which area (flaskspark.core.web.access.RoleAccess)
    core_user_settings  personal settings of a user (flaskspark.core.web.user_setting)
    core_user_role      the role an admin set by hand for a user, over the one of the sign-in (RoleAccess)
    core_module_chains  the modules seen at the start: their history's revision and their tables, so FlaskSpark can
                        still name a module and its tables once the application no longer delivers it
                        (flaskspark.core.db.migrations, flaskspark.core.leftovers)
    core_accounts       the accounts of the users: one login at a provider (flaskspark.core.accounts)
    core_account_types  what an account offers: one row per account type (imap, caldav, …) with its settings and its
                        last connection test
    core_shares         a module's item shared with a role, read or write (flaskspark.core.shares)
    core_share_members  an invited user's answer for an item that is joined first: joined or declined
    core_share_notices  a message shown once to a user (a share ended, they were removed)
    core_attachments    files attached to an item of a module (flaskspark.core.attachments)
    core_events         the event log: what the sources reported, with severity, status and incident
                        (flaskspark.core.eventlog)
    core_event_severities  the severity an admin set for a type of event, over the one its source suggests
    core_event_action_uses  the signed action links already used (each works once)
    core_notify_channels  the users' own notification channels (ntfy, mail, toast, …;
                        flaskspark.core.eventlog.subscriptions)
    core_notify_rules   which events reach a user over which of their channels, and when
    core_notify_sent    what was sent to whom (throttling, «resolved» only after a problem was sent)
    core_notify_digest  events collected outside a rule's window, sent later as one summary per user and channel
    core_notify_keys    key pairs of the notifications (the VAPID key of browser push), the private key encrypted
    core_event_action_runs  the actions of events that ran automatically (once per event and action)

On the database API, not Flask-SQLAlchemy: the services read the settings too (config.load()) and load no Flask.
Role and user ids point at FlaskSpark's tables (roles, user) without a foreign key: those exist only in an application
with sign-in, the core's tables in every one. Rows of a role or user that is gone are ignored (and the matrix's are
tidied at the start, RoleAccess.ensure_defaults).
"""

from __future__ import annotations

import time

from .db import (JSON, BigInteger, Boolean, Float, Index, Integer, Mapped, Model, String, Text, UniqueConstraint,
                 mapped_column)

TABLES = ("core_settings", "core_role_area", "core_user_settings", "core_user_role", "core_module_chains",
          "core_accounts", "core_account_types", "core_shares", "core_share_members", "core_share_notices",
          "core_attachments", "core_events", "core_event_severities", "core_event_action_uses", "core_notify_channels",
          "core_notify_rules", "core_notify_sent", "core_notify_digest", "core_notify_keys", "core_event_action_runs",
          "core_event_maintenance", "core_monitor_objects", "core_monitor_links")


class StoredSetting(Model):
    """A setting of config.yaml an admin changed: its path (e.g. "mail.interval") and the value as JSON."""

    __tablename__ = "core_settings"

    path: Mapped[str] = mapped_column(String(160), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    changed: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # who changed it (0: no sign-in)


class RoleArea(Model):
    """Whether a role (FlaskSpark's roles.id) may use an area (Area.key). Admin roles may always."""

    __tablename__ = "core_role_area"
    __table_args__ = (UniqueConstraint("role_id", "area"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    role_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    area: Mapped[str] = mapped_column(String(64), nullable=False)
    allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class UserSetting(Model):
    """A personal setting of a user (FlaskSpark's user.id), one JSON value per key."""

    __tablename__ = "core_user_settings"
    __table_args__ = (UniqueConstraint("user_id", "key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated: Mapped[float] = mapped_column(Float, nullable=False, default=time.time, onupdate=time.time)


class UserRole(Model):
    """The role of a user (FlaskSpark's user.id) set by hand on «Settings › Users», over the one the sign-in gives
    (role_id; None: the sign-in decides). The sign-in sets the role at every login; sso_role_id keeps the last one it
    gave, so removing the override returns to it at once."""

    __tablename__ = "core_user_role"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    role_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sso_role_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ModuleChain(Model):
    """A module the application delivered at a start (written at every start, flaskspark.core.db.migrations.record):
    its migration history's revision in the database (None: it has none), its tables, its label, the version of the
    distribution that delivered it and when it was seen. The row of a module that is no longer delivered stays as it
    was last seen: it names the module of a revision no history knows any more, and its tables."""

    __tablename__ = "core_module_chains"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)  # the module's name = its history's branch label
    label: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    revision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tables: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    seen: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


# --- accounts (flaskspark.core.accounts) ------------------------------------------------------------------------------
class Account(Model):
    """One login of a user (FlaskSpark's user.id) at a provider: user name and password (encrypted,
    flaskspark.core.secrets). What it offers are its rows in core_account_types."""

    __tablename__ = "core_accounts"
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="custom")
    username: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    password_enc: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class AccountTypeRow(Model):
    """A type an account offers (AccountType.KEY, e.g. "imap") with its settings (JSON: host, port, …) and its last
    connection test: verified (it signed in), error, checked (when)."""

    __tablename__ = "core_account_types"

    account_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    type: Mapped[str] = mapped_column(String(32), primary_key=True)
    settings: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked: Mapped[float | None] = mapped_column(Float, nullable=True)


# --- shares (flaskspark.core.shares) ----------------------------------------------------------------------------------
class Share(Model):
    """An item of a module (object_type: its Shareable.TYPE, object_id: its id) shared with a role (FlaskSpark's
    roles.id), read or write. No foreign key: the module forgets an item's rows when the item goes
    (shares.forget)."""

    __tablename__ = "core_shares"
    __table_args__ = (UniqueConstraint("object_type", "object_id", "role_id"),
                      Index("ix_core_shares_object", "object_type", "object_id"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    object_type: Mapped[str] = mapped_column(String(64), nullable=False)
    object_id: Mapped[int] = mapped_column(Integer, nullable=False)
    role_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    permission: Mapped[str] = mapped_column(String(5), nullable=False, default="write")  # read | write
    created: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class ShareMember(Model):
    """An invited user's answer for an item that is joined first (Shareable.JOINS): joined (maybe with an account of
    theirs, e.g. where a copy lives) or declined."""

    __tablename__ = "core_share_members"
    __table_args__ = (UniqueConstraint("object_type", "object_id", "user_id"),
                      Index("ix_core_share_members_object", "object_type", "object_id"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    object_type: Mapped[str] = mapped_column(String(64), nullable=False)
    object_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False)  # joined | declined
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class ShareNotice(Model):
    """A message shown once to a user on the page of a type (a share ended, they were removed): the English source
    text and its parameters, translated when it is taken."""

    __tablename__ = "core_share_notices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    object_type: Mapped[str] = mapped_column(String(64), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


# --- attachments (flaskspark.core.attachments) ------------------------------------------------------------------------
class Attachment(Model):
    """A file attached to an item of a module (owner_type: its AttachmentOwner.TYPE, owner_id: the item's id). The
    file lies below its store's directory (path, relative); kind: image, video or document."""

    __tablename__ = "core_attachments"
    __table_args__ = (Index("ix_core_attachments_owner", "owner_type", "owner_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    module: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_type: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime: Mapped[str] = mapped_column(String(100), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    path: Mapped[str] = mapped_column(String(255), nullable=False)
    sorting: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    uploaded_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uploaded: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


# --- the event log (flaskspark.core.eventlog) -------------------------------------------------------------------------
class EventRow(Model):
    """An event a source reported (flaskspark.core.eventlog.Event). An event with a key is a problem that can be
    resolved: while it is open, the same key updates it (count, last_ts) instead of adding a row. parent_id: the
    incident (another event) it belongs to."""

    __tablename__ = "core_events"
    __table_args__ = (Index("ix_core_events_source_key", "source", "key"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ts: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    last_ts: Mapped[float] = mapped_column(Float, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    suggested: Mapped[str] = mapped_column(String(16), nullable=False)  # the source's severity
    key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    details: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    links: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    actions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    area: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # one user's own event
    parent_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    acknowledged_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    acknowledged_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resolved_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    # incidents (flaskspark.core.eventlog.incidents): the notification waits for the collection window until notify_at;
    # a resolved incident is checked at verify_at (verify_state: pending, partial, ok, given_up); maintenance_id: the
    # maintenance it was reported in (no notification)
    notify_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    verify_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    verify_state: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    maintenance_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    object_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # its monitored object


class EventMaintenance(Model):
    """A maintenance (flaskspark.core.eventlog.maintenance): the events of a subject (and of what depends on it) between
    starts and ends are only kept; ended: when it was ended early (or noticed as over)."""

    __tablename__ = "core_event_maintenance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    reason: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    starts: Mapped[float] = mapped_column(Float, nullable=False)
    ends: Mapped[float] = mapped_column(Float, nullable=False)
    ended: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    ended_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class MonitorObject(Model):
    """A monitored object (flaskspark.core.eventlog.objects): a host, a guest, a container, a website, a job, … Its key
    is the normalized subject of its events; checks: {check type: {enabled, settings …}}; origin: the provider that
    found it ("" by hand); adopted: kept for good (a provider no longer overwrites or forgets it); seen: when its
    provider last named it."""

    __tablename__ = "core_monitor_objects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="", index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    checks: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    origin: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    adopted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    seen: Mapped[float | None] = mapped_column(Float, nullable=True)
    created: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class MonitorLink(Model):
    """A dependency of monitored objects: the child depends on the parent (a guest on its node, a container on its
    server); origin: the provider that knows it ("" by hand)."""

    __tablename__ = "core_monitor_links"

    child_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    parent_id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    origin: Mapped[str] = mapped_column(String(64), primary_key=True, default="")


class EventSeverity(Model):
    """The severity an admin set for a type of event of a source, over the one the source suggests."""

    __tablename__ = "core_event_severities"

    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    type: Mapped[str] = mapped_column(String(64), primary_key=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    changed: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class EventActionUse(Model):
    """A signed action link that was used (its nonce): each link works once."""

    __tablename__ = "core_event_action_uses"

    nonce: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    used: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


# --- subscriptions to the event log (flaskspark.core.eventlog.subscriptions) ------------------------------------------
class NotifyChannel(Model):
    """A user's own notification channel: its kind (flaskspark.core.eventlog.channels: ntfy, mail, toast, …), the
    settings that are no secret (JSON) and the secret one encrypted (flaskspark.core.secrets, e.g. an ntfy token),
    and its last test (tested: when, test_error: None when it worked)."""

    __tablename__ = "core_notify_channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    settings: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    tested: Mapped[float | None] = mapped_column(Float, nullable=True)
    test_error: Mapped[str | None] = mapped_column(String(500), nullable=True)


class NotifyRule(Model):
    """A user's rule: which events (a base rule: a severity only; an exception: source, type or subject, optionally a
    severity) reach them over which of their channels (ids; [] = none), on which weekdays (0 = Monday) and between
    start and end ("HH:MM", local time; both None = always), also when resolved, at most once per throttle_minutes per
    problem. outside: what happens outside the window ("drop", or "collect" into a summary at digest_time, None: when
    the window opens); conditions: [{provider, value}] that must all hold (flaskspark.core.eventlog.conditions);
    actions: {action name: {mode: auto|button|off, days, start, end}} (missing: button)."""

    __tablename__ = "core_notify_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    severity: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(200), nullable=True)
    channels: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    days: Mapped[list] = mapped_column(JSON, nullable=False, default=lambda: list(range(7)))
    start: Mapped[str | None] = mapped_column(String(5), nullable=True)
    end: Mapped[str | None] = mapped_column(String(5), nullable=True)
    resolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    throttle_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    outside: Mapped[str] = mapped_column(String(8), nullable=False, default="drop")
    digest_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    conditions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    actions: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class NotifySent(Model):
    """An event sent to a user (kind "problem" or "resolved", with the severity it had): for throttling (the same
    source and throttle key) and to send «resolved» only to those who got the problem. Rows older than 30 days go."""

    __tablename__ = "core_notify_sent"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    event_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    throttle_key: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    ts: Mapped[float] = mapped_column(Float, nullable=False, index=True)


class NotifyDigest(Model):
    """An event collected for a user's channel outside the window of the rule that matched it: sent with the others
    of that user and channel as one summary when it is due (due: a time; None: when the rule's window opens).
    resolved: the collected message is the «resolved» one; title: the event's title in the user's language, for when
    the event is gone by then."""

    __tablename__ = "core_notify_digest"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    channel_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    event_id: Mapped[str] = mapped_column(String(32), nullable=False)
    resolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    ts: Mapped[float] = mapped_column(Float, nullable=False)
    due: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)


class NotifyKey(Model):
    """A key pair of the notifications (name "webpush": the VAPID key of browser push): the public key as it is
    handed out, the private one encrypted (flaskspark.core.secrets)."""

    __tablename__ = "core_notify_keys"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    public: Mapped[str] = mapped_column(Text, nullable=False)
    secret: Mapped[str] = mapped_column(Text, nullable=False)
    created: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class EventActionRun(Model):
    """An action of an event that a rule ran automatically: once per event and action (the primary key), with its
    result (ok None: still running or the process stopped)."""

    __tablename__ = "core_event_action_runs"

    event_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    action: Mapped[str] = mapped_column(String(64), primary_key=True)
    ts: Mapped[float] = mapped_column(Float, nullable=False)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    result: Mapped[str | None] = mapped_column(String(500), nullable=True)
