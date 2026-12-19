"""Subscriptions to the event log (flaskspark.core.eventlog.subscriptions and .channels): every user's own channels
and rules, matching and specificity, time windows, who may see an event (areas), throttling, «resolved» only after
the problem, the kinds ntfy, mail (fake SMTP) and toast, the Notifier and the notifications service with user
channels, and the page «Profile › Notifications»."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime

import pytest

from flaskspark.core import eventlog, notify
from flaskspark.core.config import Config
from flaskspark.core.eventlog import Event, channels, subscriptions
from flaskspark.core.eventlog.subscriptions import Rule

from tests.core.sso import client_for, sso_app


class Fake(notify.NotificationChannel):
    kind, render_kind = "fake", "ntfy"

    def __init__(self, fail: Exception | None = None):
        self.entries, self.fail = [], fail

    def deliver(self, entry, title=None):
        if self.fail is not None:
            raise self.fail
        self.entries.append(entry)


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "a key for the tests")


@pytest.fixture()
def tables(app):
    """Empty subscription and event tables (the demo app's database)."""
    from flaskspark.core import db
    from flaskspark.core.models import EventRow, NotifyChannel, NotifyRule, NotifySent

    def clear():
        with db.for_module(db.CORE).session() as s:
            for model in (NotifyChannel, NotifyRule, NotifySent, EventRow):
                s.execute(db.delete(model))

    clear()
    eventlog.store._last_prune = time.time()
    yield
    clear()


@pytest.fixture()
def fake(tables, monkeypatch):
    """The channel kind "fake" (every channel of it delivers into one Fake) and everyone may see everything."""
    channel = Fake()
    monkeypatch.setitem(channels._kinds, "fake", channels.ChannelKind("fake", "Fake", build=lambda c: channel,
                                                                      render_kind="ntfy"))
    monkeypatch.setattr(subscriptions, "user_areas", lambda user_id, cfg=None, url=None: None)
    return channel


def problem(**kw) -> Event:
    data = {"source": "monitor", "type": "host.down", "subject": "web-1", "key": "host.down:web-1",
            "severity": eventlog.WARNING, "title": "Host not reachable"}
    return Event(**{**data, **kw})


def subscribe(user_id: int = 1, **rule) -> int:
    """A fake channel of the user and a rule on it (default: a base rule for warnings); returns the channel id."""
    channel = subscriptions.add_channel(user_id, "fake", "Phone")
    subscriptions.save_rule(user_id, {"severity": eventlog.WARNING, "channels": [channel.id], **rule})
    return channel.id


# --- matching ------------------------------------------------------------------------------------------------------
def test_the_most_specific_exception_wins_else_the_base_rule():
    base = Rule(1, 1, severity=eventlog.WARNING, channels=(1,))
    by_source = Rule(2, 1, source="monitor", channels=(2,))
    by_type = Rule(3, 1, source="monitor", type="host.down", channels=())
    by_subject = Rule(4, 1, subject="WEB-1", channels=(3,))
    critical_only = Rule(5, 1, source="monitor", type="host.down", subject="web-1", severity=eventlog.CRITICAL)
    rules = [base, by_source, by_type, by_subject, critical_only]
    assert subscriptions.match(problem(), rules) is by_type  # two conditions beat one; channels () = none
    assert subscriptions.match(problem(severity=eventlog.CRITICAL), rules) is critical_only
    assert subscriptions.match(problem(type="disk.full"), rules) is by_source  # equal specificity: lowest id
    assert subscriptions.match(problem(source="backup", type="x"), rules) is by_subject  # the same subject, any case
    assert subscriptions.match(problem(source="backup", type="x", subject="web-12"), rules) is base  # not a part of it
    assert subscriptions.match(problem(source="backup", subject="db"), rules) is base
    assert subscriptions.match(problem(source="backup", subject="db", severity=eventlog.INFO), rules) is None
    assert subscriptions.match(problem(severity=eventlog.LOG), rules) is None  # LOG never notifies
    off = Rule(3, 1, source="monitor", type="host.down", enabled=False)
    assert subscriptions.match(problem(), [base, off]) is base


def test_windows_weekdays_and_over_midnight():
    monday_noon, monday_late = datetime(2026, 12, 14, 12, 0), datetime(2026, 12, 14, 23, 30)
    tuesday_early, sunday_early = datetime(2026, 12, 15, 5, 59), datetime(2026, 12, 20, 3, 0)
    always = Rule(1, 1, severity=eventlog.INFO)
    assert all(subscriptions.in_window(always, d) for d in (monday_noon, monday_late, sunday_early))
    office = Rule(2, 1, days=(0, 1, 2, 3, 4), start="08:00", end="17:00")
    assert subscriptions.in_window(office, monday_noon) and not subscriptions.in_window(office, monday_late)
    assert not subscriptions.in_window(office, datetime(2026, 12, 19, 12, 0))  # Saturday
    night = Rule(3, 1, days=(0,), start="22:00", end="06:00")  # Monday night until Tuesday morning
    assert subscriptions.in_window(night, monday_late) and subscriptions.in_window(night, tuesday_early)
    assert not subscriptions.in_window(night, monday_noon)
    assert not subscriptions.in_window(night, datetime(2026, 12, 14, 3, 0))  # Monday early belongs to Sunday
    assert not subscriptions.in_window(night, datetime(2026, 12, 15, 6, 0))
    weekend = Rule(4, 1, days=(5, 6))
    assert subscriptions.in_window(weekend, sunday_early) and not subscriptions.in_window(weekend, monday_noon)


# --- channels and rules: validation and scoping ---------------------------------------------------------------------
def test_channels_and_rules_belong_to_their_user(fake):
    mine = subscriptions.add_channel(1, "fake", "")
    assert mine.name == "Fake"  # the kind's label without a name
    theirs = subscriptions.add_channel(2, "fake", "Theirs")
    assert [c.id for c in subscriptions.channels_of(1)] == [mine.id]
    for call in (lambda: subscriptions.get_channel(1, theirs.id), lambda: subscriptions.delete_channel(1, theirs.id),
                 lambda: subscriptions.update_channel(1, theirs.id, name="Mine now"),
                 lambda: subscriptions.save_rule(1, {"severity": "info", "channels": [theirs.id]})):
        with pytest.raises(subscriptions.NotFound):
            call()
    rule = subscriptions.save_rule(2, {"severity": "info", "channels": [theirs.id]})
    with pytest.raises(subscriptions.NotFound):
        subscriptions.delete_rule(1, rule.id)
    with pytest.raises(subscriptions.NotFound):
        subscriptions.save_rule(1, {"severity": "warning"}, rule_id=rule.id)
    assert subscriptions.get_channel(2, theirs.id).name == "Theirs"


def test_rules_are_checked(fake):
    channel = subscriptions.add_channel(1, "fake", "Phone")
    rule = subscriptions.save_rule(1, {"severity": "critical", "channels": [str(channel.id)], "days": ["", "0", "6"],
                                       "start": "7:30", "end": "22:00", "resolved": True, "throttle_minutes": "15"})
    assert (rule.channels, rule.days, rule.start, rule.end, rule.resolved, rule.throttle_minutes) == (
        (channel.id,), (0, 6), "07:30", "22:00", True, 15)
    assert subscriptions.save_rule(1, {"severity": "warning"}).days == tuple(range(7))
    for data, text in (({"severity": "critical"}, "already"), ({}, "severity or a condition"),
                       ({"severity": "log"}, "Unknown severity"), ({"source": "x", "days": [""]}, "weekday"),
                       ({"source": "x", "start": "08:00"}, "start and an end"),
                       ({"source": "x", "start": "25:00", "end": "08:00"}, "HH:MM"),
                       ({"source": "x", "throttle_minutes": -1}, "between")):
        with pytest.raises(subscriptions.SubscriptionError, match=text):
            subscriptions.save_rule(1, data)
    changed = subscriptions.save_rule(1, {"severity": "critical", "channels": []}, rule_id=rule.id)  # its own: fine
    assert changed.channels == () and changed.days == tuple(range(7))


def test_removing_a_channel_takes_it_out_of_the_rules(fake):
    keep = subscriptions.add_channel(1, "fake", "Keep")
    gone = subscriptions.add_channel(1, "fake", "Gone")
    subscriptions.save_rule(1, {"source": "monitor", "channels": [keep.id, gone.id]})
    subscriptions.delete_channel(1, gone.id)
    assert subscriptions.rules_of(1)[0].channels == (keep.id,)


def test_the_secret_is_kept_encrypted_and_empty_keeps_it(tables):
    from flaskspark.core import db
    from flaskspark.core.models import NotifyChannel

    channel = subscriptions.add_channel(1, "ntfy", "Phone", {"url": "https://ntfy.example", "topic": "alerts",
                                                            "token": "tk_secret_123"})
    with db.session() as s:
        row = s.get(NotifyChannel, channel.id)
        assert row.secret and "tk_secret_123" not in row.secret and "token" not in row.settings
    assert channel.secret == "tk_secret_123"
    built = subscriptions.build(channel)
    assert built.endpoint == "https://ntfy.example/alerts" and built.token == "tk_secret_123"
    changed = subscriptions.update_channel(1, channel.id, settings={"url": "https://ntfy.example", "topic": "other",
                                                                    "token": ""})
    assert changed.secret == "tk_secret_123" and changed.settings["topic"] == "other"
    with pytest.raises(subscriptions.SubscriptionError, match="http"):
        subscriptions.add_channel(1, "ntfy", "", {"url": "ntfy.example", "topic": "x"})
    with pytest.raises(subscriptions.SubscriptionError, match="not available"):
        subscriptions.add_channel(1, "pigeon", "")


# --- who may see an event (sign-in, roles, areas) -----------------------------------------------------------------
@pytest.fixture(scope="module")
def sso(app):
    with sso_app() as found:
        yield found


def test_the_areas_of_a_user_outside_a_request(sso):
    from flaskspark.core import db
    from flaskspark.core.models import RoleArea

    users = sso.test_users
    assert subscriptions.user_areas(users["admin"]) is None  # an admin role: everything
    assert subscriptions.user_areas(users["user"]) == {"demo"}
    assert subscriptions.user_areas(users["guest"]) == frozenset()
    assert subscriptions.user_areas(99999) == frozenset()  # gone
    users_role = sso.test_roles["Users"]
    with db.session() as s:
        cells = list(s.scalars(db.select(RoleArea).where(RoleArea.role_id == users_role)))
        saved = [(c.area, c.allowed) for c in cells]
        for c in cells:
            s.delete(c)
    try:
        assert subscriptions.user_areas(users["user"]) == {"demo"}  # no cell: the area's defaults
        with db.session() as s:
            s.add(RoleArea(role_id=users_role, area="demo", allowed=False))
        assert subscriptions.user_areas(users["user"]) == frozenset()  # the matrix wins
    finally:
        with db.session() as s:
            s.execute(db.delete(RoleArea).where(RoleArea.role_id == users_role))
            for area, allowed in saved:
                s.add(RoleArea(role_id=users_role, area=area, allowed=allowed))


def test_the_admin_flag_is_an_admin(app, tmp_path):
    """FlaskSpark's users with the OAuth sign-in have an admin flag: it counts like an admin role."""
    from flaskspark.core import db
    from flaskspark.core.db.signin import METADATA, ROLES, USER

    url = f"sqlite:///{tmp_path / 'signin.db'}"
    from flaskspark.core.models import RoleArea

    METADATA.create_all(db.engine(url))
    RoleArea.__table__.create(db.engine(url))
    with db.for_module(db.CORE, url).session() as s:
        s.execute(db.insert(ROLES).values(id=1, name="Guests", is_admin=False, rank=10))
        s.execute(db.insert(USER).values(id=1, username="a", email="a@example.org", role_id=1, admin=True))
        s.execute(db.insert(USER).values(id=2, username="b", email="b@example.org", role_id=1, admin=False))
    assert subscriptions.user_areas(1, url=url) is None
    assert subscriptions.user_areas(2, url=url) == frozenset()  # a guest without the flag


def test_only_users_who_may_see_an_event_get_it(sso, tables, monkeypatch):
    channel = Fake()
    monkeypatch.setitem(channels._kinds, "fake", channels.ChannelKind("fake", "Fake", build=lambda c: channel))
    users = sso.test_users
    for who in ("admin", "user", "guest"):
        subscribe(users[who])
    to = lambda event: sorted(uid for uid, _c, _r in subscriptions.deliveries(event))  # noqa: E731
    assert to(problem(area="demo")) == sorted([users["admin"], users["user"]])
    assert to(problem(area=None)) == [users["admin"]]  # without an area: admins only
    assert subscriptions.visible(problem(area="demo"), frozenset({"demo"}))
    assert not subscriptions.visible(problem(area=None), frozenset({"demo"}))
    # an event of one user: only that user, never the others (admins included), and still within the area
    assert to(problem(area="demo", user_id=users["user"])) == [users["user"]]
    assert to(problem(area="other", user_id=users["user"])) == []
    assert to(problem(area="demo", user_id=users["guest"])) == []


# --- deliveries ---------------------------------------------------------------------------------------------------
def test_no_rule_no_notification_and_log_never(fake):
    assert subscriptions.deliveries(problem()) == []
    subscriptions.add_channel(1, "fake", "Phone")  # a channel alone sends nothing
    assert subscriptions.deliveries(problem()) == []
    subscribe(2, severity=eventlog.INFO)
    assert subscriptions.deliveries(problem()) == []  # a rule for another severity
    assert subscriptions.deliveries(problem(severity=eventlog.LOG)) == []


def test_an_event_of_one_user_goes_to_that_user_only(fake):
    subscribe(1)
    subscribe(2)
    assert sorted(u for u, _c, _r in subscriptions.deliveries(problem())) == [1, 2]
    assert [u for u, _c, _r in subscriptions.deliveries(problem(user_id=2))] == [2]
    assert subscriptions.deliveries(problem(user_id=3)) == []  # a user without rules gets nothing


def test_an_exception_without_channels_silences(fake):
    channel_id = subscribe(1)
    subscriptions.save_rule(1, {"source": "monitor", "subject": "web-1", "channels": []})
    assert subscriptions.deliveries(problem()) == []
    assert [c.id for _u, c, _r in subscriptions.deliveries(problem(subject="db"))] == [channel_id]


def test_outside_the_window_nothing_is_sent(fake):
    subscribe(1, days=[0], start="08:00", end="17:00")
    monday_noon = datetime(2026, 12, 14, 12, 0).timestamp()
    assert len(subscriptions.deliveries(problem(), now=monday_noon)) == 1
    assert subscriptions.deliveries(problem(), now=monday_noon + 8 * 3600) == []
    assert subscriptions.deliveries(problem(), now=monday_noon + 86400) == []


def test_disabled_and_unavailable_channels_are_skipped(fake):
    channel_id = subscribe(1)
    subscriptions.update_channel(1, channel_id, enabled=False)
    assert subscriptions.deliveries(problem()) == []
    subscriptions.update_channel(1, channel_id, enabled=True)
    assert len(subscriptions.deliveries(problem())) == 1
    channels._kinds["fake"] = channels.ChannelKind("fake", "Fake", build=lambda c: Fake(),
                                                   available=lambda cfg: False)
    assert subscriptions.deliveries(problem()) == []


def test_the_throttle_holds_the_same_problem_but_not_a_worse_one(fake):
    subscribe(1, throttle_minutes=30)
    subscriptions.save_rule(1, {"severity": eventlog.CRITICAL, "channels": [subscriptions.channels_of(1)[0].id],
                                "throttle_minutes": 30})
    t = time.time()
    first = problem()
    assert len(subscriptions.deliveries(first, now=t)) == 1
    subscriptions.record_sent(1, first, now=t)
    again = problem()  # the same key, a new event (e.g. it flapped)
    assert subscriptions.deliveries(again, now=t + 29 * 60) == []
    assert len(subscriptions.deliveries(problem(severity=eventlog.CRITICAL), now=t + 60)) == 1
    assert len(subscriptions.deliveries(again, now=t + 31 * 60)) == 1
    assert len(subscriptions.deliveries(problem(key="host.down:web-2"), now=t + 60)) == 1  # another problem


def test_resolved_only_with_the_rule_and_after_the_problem(fake):
    subscribe(1, resolved=True)
    subscribe(2, resolved=False)
    event = problem()
    resolved = Event(**{**event.__dict__, "status": eventlog.RESOLVED})
    assert subscriptions.deliveries(resolved, resolved=True) == []  # nobody got the problem
    for uid in (1, 2):
        subscriptions.record_sent(uid, event)
    assert [u for u, _c, _r in subscriptions.deliveries(resolved, resolved=True)] == [1]


def test_old_sent_rows_go(fake):
    subscriptions.record_sent(1, problem(), now=time.time() - 31 * 86400)
    subscriptions.record_sent(1, problem(), now=time.time())
    assert subscriptions.prune_sent() == 1


# --- the kinds ----------------------------------------------------------------------------------------------------
def test_a_toast_goes_to_the_users_pages(tables, monkeypatch):
    from flaskspark.core import events

    told = []
    monkeypatch.setattr(events, "emit", lambda topic, user_id=None, **hints: told.append((topic, user_id, hints)))
    channel = subscriptions.add_channel(7, "toast", "")
    subscriptions.build(channel).deliver({"title": "Hello", "message": "World", "priority": 4, "severity": "warning"})
    assert told == [("notify", 7, {"title": "Hello", "message": "World", "priority": 4, "severity": "warning",
                                   "click": ""})]


class FakeSmtp:
    sent: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.calls = [("connect", host, port, context is not None)]
        FakeSmtp.last = self

    def starttls(self, context=None):
        self.calls.append(("starttls",))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg):
        FakeSmtp.sent.append(msg)

    def quit(self):
        self.calls.append(("quit",))


@pytest.fixture()
def smtp_account(app):
    from flaskspark.core import accounts, db
    from flaskspark.core.models import Account, AccountTypeRow

    def make(security="ssl", port=465):
        return accounts.for_module(db.CORE).create_app_account(
            "smtp", f"Mail {security}", secret="pw", username="app@example.org", host="smtp.example.org", port=port,
            security=security)

    yield make
    with db.session() as s:
        s.execute(db.delete(AccountTypeRow))
        s.execute(db.delete(Account))


def test_mail_goes_over_the_applications_smtp_account(tables, smtp_account, monkeypatch):
    import smtplib

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSmtp)
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    FakeSmtp.sent = []
    assert "mail" not in channels.available(Config({}))  # no SMTP account: not offered
    with pytest.raises(subscriptions.SubscriptionError, match="not available"):
        subscriptions.add_channel(1, "mail", "", {"address": "ann@example.org"})
    smtp_account()
    assert "mail" in channels.available(Config({}))
    with pytest.raises(subscriptions.SubscriptionError, match="e-mail"):
        subscriptions.add_channel(1, "mail", "", {"address": "not-an-address"})
    channel = subscriptions.add_channel(1, "mail", "", {"address": "ann@example.org"})
    built = subscriptions.build(channel)
    assert built.render_kind == "mail"
    built.deliver({"title": "Disk full", "message": "92 % used.", "buttons": [{"label": "Clean up",
                                                                              "url": "https://app.example/a/1"}]})
    (msg,) = FakeSmtp.sent
    assert (msg["Subject"], msg["From"], msg["To"]) == ("Disk full", "app@example.org", "ann@example.org")
    assert "92 % used." in msg.get_content() and "Clean up: https://app.example/a/1" in msg.get_content()
    assert FakeSmtp.last.calls == [("connect", "smtp.example.org", 465, True), ("login", "app@example.org", "pw"),
                                   ("quit",)]


def test_mail_with_starttls(tables, smtp_account, monkeypatch):
    import smtplib

    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    account = smtp_account("starttls", 587)
    channels.MailChannel("ann@example.org", account=account).deliver({"title": "T", "message": "M"})
    assert FakeSmtp.last.calls[:2] == [("connect", "smtp.example.org", 587, False), ("starttls",)]


def test_mail_without_an_account_is_skipped(tables, fake):
    from flaskspark.core import db
    from flaskspark.core.models import NotifyChannel

    with db.session() as s:  # a mail channel from the days of an SMTP account
        s.add(NotifyChannel(user_id=1, kind="mail", name="Mail", settings={"address": "ann@example.org"}))
        s.flush()
        mail_id = s.scalars(db.select(NotifyChannel.id)).first()
    subscriptions.save_rule(1, {"severity": eventlog.WARNING, "channels": [mail_id]})
    assert subscriptions.deliveries(problem()) == []
    with pytest.raises(notify.Undeliverable):
        channels.MailChannel("ann@example.org").deliver({"title": "T", "message": "M"})


# --- the Notifier and the notifications service -------------------------------------------------------------------
def test_the_notifier_queues_per_user_channel(fake, tmp_path, monkeypatch):
    from flaskspark.core import events, jobs

    jobs_ = []
    monkeypatch.setattr(jobs, "submit", lambda kind, payload, **kw: jobs_.append((kind, payload, kw)) or True)
    toasts = []
    monkeypatch.setattr(events, "emit", lambda topic, user_id=None, **hints: topic == "notify" and toasts.append(
        (user_id, hints["title"])))
    channel_id = subscribe(1)
    toast = subscriptions.add_channel(1, "toast", "")
    subscriptions.save_rule(1, {"source": "monitor", "channels": [channel_id, toast.id]})
    notifier = notify.Notifier(Config({"notifications": {"enabled": True}}), channels_=[], outbox_dir=tmp_path)
    notifier.report(problem())
    ((kind, payload, kw),) = jobs_
    assert kind == notify.KIND and payload["channel"] == f"user:{channel_id}" and payload["user_id"] == 1
    assert payload["title"] == "Host not reachable" and kw["key"].endswith(f":user:{channel_id}")
    assert toasts == [(1, "Host not reachable")]  # a toast at once, never queued
    assert fake.entries == []


def test_without_the_queue_it_goes_out_at_once_or_waits_in_the_outbox(fake, tmp_path):
    subscribe(1, resolved=True)
    notifier = notify.Notifier(Config({}), channels_=[], outbox_dir=tmp_path)
    notifier.report(problem())
    assert [e["title"] for e in fake.entries] == ["Host not reachable"]
    fake.fail = ConnectionError("down")
    notifier.resolve("monitor", "host.down:web-1")
    assert (tmp_path / notify.OUTBOX).read_text().count('"channel": "user:') == 1
    fake.fail = None
    assert notifier.flush() and fake.entries[-1]["message"].startswith("Problem resolved")
    assert (tmp_path / notify.OUTBOX).read_text() == ""


def test_a_user_gets_it_in_their_language(fake, tmp_path):
    from flaskspark.core import db
    from flaskspark.core.models import UserSetting

    subscribe(1, resolved=True)
    with db.session() as s:
        s.add(UserSetting(user_id=1, key="core.language", value={"code": "de"}))
    try:
        notifier = notify.Notifier(Config({}), channels_=[], outbox_dir=tmp_path)
        notifier.report(problem())
        notifier.resolve("monitor", "host.down:web-1")
        assert fake.entries[-1]["message"].startswith("Problem behoben\nBetrifft: web-1")
    finally:
        with db.session() as s:
            s.execute(db.delete(UserSetting).where(UserSetting.user_id == 1))


def test_the_service_delivers_to_a_users_channel(fake):
    from flaskspark.core.queue import Job, Skip
    from flaskspark.core.services.notifications.service import NotificationsService

    channel_id = subscribe(1)
    service = NotificationsService(None, channels=[])
    entry = {"ts": time.time(), "title": "Hello", "message": "World", "priority": 3, "channel": f"user:{channel_id}"}
    asyncio.run(service.deliver(Job(notify.KIND, entry)))
    assert [e["title"] for e in fake.entries] == ["Hello"]
    subscriptions.update_channel(1, channel_id, enabled=False)
    with pytest.raises(Skip):
        asyncio.run(service.deliver(Job(notify.KIND, entry)))
    subscriptions.delete_channel(1, channel_id)
    with pytest.raises(Skip):
        asyncio.run(service.deliver(Job(notify.KIND, entry)))
    assert service.details()["ok"] and service.details()["channels"] == []


# --- the result of a job started by hand (jobs.START_TYPE) ---------------------------------------------------------
def job_event(type_, severity=eventlog.LOG, subject="update", source="ops", **kw) -> Event:
    return Event(source=source, type=type_, subject=subject, severity=severity, title=f"{type_} {subject}", **kw)


def started(user_id=1, **kw) -> Event:
    return job_event("job.start", data={"user_id": user_id}, **kw)


def ran(severity=eventlog.LOG, **kw) -> Event:
    return job_event("job.run", severity=severity, **kw)


def test_the_result_of_a_job_started_by_hand_goes_to_the_starter(fake, tmp_path):
    subscribe(1)  # warnings only: an ok run (log) would reach nobody
    subscribe(2, severity=eventlog.INFO)
    notifier = notify.Notifier(Config({}), channels_=[], outbox_dir=tmp_path)
    notifier.report(ran())  # a scheduled run: silent
    notifier.report(started(user_id=1))
    assert fake.entries == []
    notifier.report(ran())
    assert [(e["title"], e["user_id"], e["severity"]) for e in fake.entries] == [("job.run update", 1, eventlog.INFO)]
    notifier.report(ran())  # only the first run after the start
    assert len(fake.entries) == 1


def test_only_the_same_job_and_a_recent_start_count(fake, tmp_path):
    from flaskspark.core.eventlog import jobs

    subscribe(1)
    notifier = notify.Notifier(Config({}), channels_=[], outbox_dir=tmp_path)
    notifier.report(started(user_id=1))
    notifier.report(ran(subject="other"))
    notifier.report(ran(source="elsewhere"))
    assert fake.entries == []
    notifier.report(started(user_id=None, subject="nobody"))  # a start without a user
    notifier.report(ran(subject="nobody"))
    assert fake.entries == []
    old = started(user_id=1, subject="old")
    eventlog.report(old)
    from flaskspark.core import db
    from flaskspark.core.models import EventRow

    with db.for_module(db.CORE).session() as s:
        row = s.get(EventRow, old.id)
        row.ts = row.last_ts = time.time() - jobs.MANUAL_RESULT_HOURS * 3600 - 60
    notifier.report(ran(subject="old"))
    assert fake.entries == []


def test_a_failed_run_reaches_the_starter_once(fake, tmp_path):
    subscribe(1)  # their rule delivers warnings anyway
    notifier = notify.Notifier(Config({}), channels_=[], outbox_dir=tmp_path)
    notifier.report(started(user_id=1))
    notifier.report(ran(severity=eventlog.WARNING))
    assert [(e["user_id"], e["severity"]) for e in fake.entries] == [(1, eventlog.WARNING)]


def test_the_starters_own_rules_still_decide(fake, tmp_path):
    subscribe(1)
    subscriptions.save_rule(1, {"source": "ops", "subject": "update", "channels": []})  # explicitly silent
    notifier = notify.Notifier(Config({}), channels_=[], outbox_dir=tmp_path)
    notifier.report(started(user_id=1))
    notifier.report(ran())
    assert fake.entries == []
    other = subscriptions.add_channel(1, "fake", "Desk")
    subscriptions.save_rule(1, {"severity": eventlog.INFO, "channels": [other.id]})
    notifier.report(started(user_id=1, subject="backup"))
    notifier.report(ran(subject="backup"))
    assert [(e["title"], e["severity"]) for e in fake.entries] == [("job.run backup", eventlog.INFO)]


# --- the page -----------------------------------------------------------------------------------------------------
def test_no_page_without_sign_in(client):
    assert client.get("/profile/notifications").status_code == 404
    assert b"data-notify-toast" not in client.get("/").data
    assert client.post("/profile/notifications", json={"action": "add_channel"}).status_code == 404


def test_the_page_keeps_channels_and_rules(sso, fake):
    users = sso.test_users
    user = client_for(sso, "user")
    page = user.get("/profile")
    assert page.status_code == 200 and b"data-notifications" in page.data and b'data-add-kind="ntfy"' in page.data
    assert b'data-add-kind="mail"' not in page.data  # no SMTP account of the application
    assert b"/profile/notifications" in user.get("/profile").data
    assert b"data-notify-toast" in page.data  # the layout's script for toasts of a signed-in user

    def post(client, **body):
        return client.post("/profile/notifications", json=body)

    answer = post(user, action="add_channel", kind="ntfy", name="Phone", url="https://ntfy.example", topic="alerts",
                  token="tk_secret_123")
    assert answer.status_code == 200 and answer.get_json()["message"] == "Channel added."
    assert post(user, action="add_channel", kind="ntfy", url="ftp://x", topic="t").status_code == 400
    (phone,) = subscriptions.channels_of(users["user"])
    html = user.get("/profile").get_data(as_text=True)
    assert "tk_secret_123" not in html and "Phone" in html
    fake_channel = subscriptions.add_channel(users["user"], "fake", "Fake")
    assert post(user, action="test_channel", id=fake_channel.id).status_code == 200
    assert fake.entries[-1]["title"] == "Test message"
    assert subscriptions.get_channel(users["user"], fake_channel.id).tested
    fake.fail = ConnectionError("refused")
    failed = post(user, action="test_channel", id=fake_channel.id)
    assert failed.status_code == 400 and "refused" in failed.get_json()["error"]
    assert subscriptions.get_channel(users["user"], fake_channel.id).test_error == "refused"

    assert post(user, action="save_base", severity="critical", channels=["", str(phone.id)], days=["", "0", "1"],
                start="", end="", resolved=True, throttle_minutes="5").status_code == 200
    assert post(user, action="save_base", severity="critical", channels=[""], days=["", "2"]).status_code == 200
    (base,) = subscriptions.rules_of(users["user"])
    assert base.channels == () and base.days == (2,)  # the same base rule, changed
    assert post(user, action="save_rule", kind="monitor|host.down", subject="web", channels=[str(phone.id)],
                days=["", "0"]).status_code == 200
    assert post(user, action="save_rule", kind="", subject="").status_code == 400
    exception = [r for r in subscriptions.rules_of(users["user"]) if not r.is_base][0]
    assert (exception.source, exception.type, exception.subject) == ("monitor", "host.down", "web")
    assert post(user, action="unknown").status_code == 400

    # another user's ids: 404
    other = client_for(sso, "other")
    assert post(other, action="delete_channel", id=phone.id).status_code == 404
    assert post(other, action="test_channel", id=phone.id).status_code == 404
    assert post(other, action="delete_rule", id=exception.id).status_code == 404
    assert post(other, action="save_rule", id=exception.id, kind="x|").status_code == 404
    assert post(other, action="save_base", severity="info", channels=[str(phone.id)]).status_code == 404
    assert subscriptions.rules_of(users["other"]) == []

    assert post(user, action="delete_rule", id=exception.id).status_code == 200
    assert post(user, action="delete_base", severity="critical").status_code == 200
    assert post(user, action="delete_channel", id=phone.id).status_code == 200
    assert subscriptions.rules_of(users["user"]) == [] and len(subscriptions.channels_of(users["user"])) == 1
    german = client_for(sso, "user")
    german.environ_base["HTTP_ACCEPT_LANGUAGE"] = "de"
    assert "Benachrichtigungen" in german.get("/profile").get_data(as_text=True)


def test_the_rules_as_a_matrix_per_source(sso, fake):
    """#9: the tab «Rules» shows a matrix per source (a row per type, a column per channel); a ticked cell stores the
    row's channels at once (action set_channels) and keeps the rest of the rule; details in a dialog."""
    import re

    users = sso.test_users
    user = client_for(sso, "user")

    def post(**body):
        return user.post("/profile/notifications", json=body)

    phone = subscriptions.add_channel(users["user"], "fake", "Phone")
    mail = subscriptions.add_channel(users["user"], "fake", "Mail")
    eventlog.report(eventlog.Event(source="monitor", type="host.down", subject="web", title="Down"))

    # a cell of a type without a rule: a new exception with that channel
    assert post(action="set_channels", kind="monitor|host.down", channels=[str(phone.id)]).status_code == 200
    (rule,) = [r for r in subscriptions.rules_of(users["user"]) if not r.is_base]
    assert (rule.source, rule.type, rule.subject, rule.channels) == ("monitor", "host.down", None, (phone.id,))
    # its window set in the dialog stays when a cell changes
    assert post(action="save_rule", id=rule.id, kind="monitor|host.down", channels=[str(phone.id)],
                days=["", "0", "1"], start="08:00", end="18:00").status_code == 200
    assert post(action="set_channels", id=rule.id, channels=[str(phone.id), str(mail.id)]).status_code == 200
    (rule,) = [r for r in subscriptions.rules_of(users["user"]) if not r.is_base]
    assert rule.channels == (phone.id, mail.id) and rule.days == (0, 1) and rule.start == "08:00"
    # no channel left: the rule stays and sends nothing (muted); «as the base rule» removes it
    assert post(action="set_channels", id=rule.id, channels=[""]).status_code == 200
    assert [r.channels for r in subscriptions.rules_of(users["user"]) if not r.is_base] == [()]
    # a base rule's cells
    assert post(action="set_channels", severity="critical", channels=[str(mail.id)]).status_code == 200
    (base,) = [r for r in subscriptions.rules_of(users["user"]) if r.is_base]
    assert (base.severity, base.channels) == ("critical", (mail.id,))
    assert post(action="set_channels", severity="nope", channels=[]).status_code == 400
    assert post(action="set_channels", channels=[]).status_code == 400
    # another user's channel or rule: 404
    other = client_for(sso, "other")
    assert other.post("/profile/notifications", json={"action": "set_channels", "id": rule.id,
                                                       "channels": []}).status_code == 404
    assert post(action="set_channels", kind="monitor|", channels=["999999"]).status_code == 404

    html = user.get("/profile").get_data(as_text=True)
    assert 'data-matrix-source="monitor"' in html and 'data-matrix-base="critical"' in html
    row = re.search(r'<tr[^>]*data-matrix-row="monitor\|host.down"[^>]*>.*?</tr>', html, re.S).group(0)
    assert f'data-rule="{rule.id}"' in row and "data-reset" in row and row.count("<ui-check") == 2
    assert re.search(r'<tr[^>]*data-matrix-row="monitor\|"', html)  # «every type» of the source
    assert f'id="rule-dialog-{rule.id}"' in html and 'id="rule-dialog-new"' in html
    rules_tab = html[html.index('name="rules"'):]
    assert "<fieldset" not in rules_tab and "<legend" not in rules_tab and "<details" not in rules_tab
    for r in subscriptions.rules_of(users["user"]):
        subscriptions.delete_rule(users["user"], r.id)


def test_the_forms_of_existing_rules_load_when_their_dialog_opens(sso, fake):
    """#19: the page carries a dialog per rule without its form (data-rule-form); the form comes as a fragment
    (GET /profile/notifications?form=<id>|base-<severity>). «Add a rule» keeps its form in the page."""
    import re

    users = sso.test_users
    user = client_for(sso, "user")
    phone = subscriptions.add_channel(users["user"], "fake", "Phone")
    assert user.post("/profile/notifications", json={"action": "save_base", "severity": "critical",
                                                     "channels": [str(phone.id)]}).status_code == 200
    assert user.post("/profile/notifications", json={"action": "save_rule", "kind": "monitor|host.down",
                                                     "subject": "web", "channels": [str(phone.id)]}).status_code == 200
    (rule,) = [r for r in subscriptions.rules_of(users["user"]) if not r.is_base]

    html = user.get("/profile").get_data(as_text=True)
    dialog = re.search(rf'<ui-dialog id="rule-dialog-{rule.id}".*?</ui-dialog>', html, re.S).group(0)
    assert "<form" not in dialog and f'data-rule-form="/profile/notifications?form={rule.id}"' in dialog
    assert f'form="rule-dialog-{rule.id}-form"' in dialog  # the footer's «Save» names the form that comes later
    base = re.search(r'<ui-dialog id="rule-dialog-base-critical".*?</ui-dialog>', html, re.S).group(0)
    assert "<form" not in base and 'data-rule-form="/profile/notifications?form=base-critical"' in base
    new = re.search(r'<ui-dialog id="rule-dialog-new".*?</ui-dialog>', html, re.S).group(0)
    assert 'id="rule-dialog-new-form"' in new and "data-kind-select" in new

    fragment = user.get(f"/profile/notifications?form={rule.id}")
    assert fragment.status_code == 200 and fragment.mimetype == "text/html"
    text = fragment.get_data(as_text=True)
    assert text.lstrip().startswith(f'<form action="/profile/notifications" data-fetch novalidate id="rule-dialog-{rule.id}-form"')
    assert 'value="save_rule"' in text and f'name="id" value="{rule.id}"' in text and 'value="web"' in text
    assert "<html" not in text and "Cache-Control" in fragment.headers and "no-store" in fragment.headers["Cache-Control"]
    base_form = user.get("/profile/notifications?form=base-critical").get_data(as_text=True)
    assert 'id="rule-dialog-base-critical-form"' in base_form and 'value="save_base"' in base_form
    assert 'name="severity" value="critical"' in base_form
    # a base rule not set yet: its (empty) form; unknown or someone else's: 404
    assert user.get("/profile/notifications?form=base-info").status_code == 200
    assert user.get("/profile/notifications?form=base-nope").status_code == 404
    assert user.get("/profile/notifications?form=999999").status_code == 404
    assert user.get("/profile/notifications?form=x").status_code == 404
    assert client_for(sso, "other").get(f"/profile/notifications?form={rule.id}").status_code == 404
    # without ?form the old address still leads to the profile
    assert user.get("/profile/notifications").status_code == 302
    for r in subscriptions.rules_of(users["user"]):
        subscriptions.delete_rule(users["user"], r.id)
