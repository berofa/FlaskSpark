"""More of the notifications per user (flaskspark.core.eventlog): channel kinds of modules (send function, select
fields, test hook), browser push (VAPID key, subscriptions per device, delivery, expired subscriptions, the service
worker), summaries instead of dropping (digest, with a fake clock), conditions of rules and the modes of actions
(auto once per event, button, off), and the page with all of it."""
from __future__ import annotations

import base64
import json
import logging
import os
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from flaskspark.core import eventlog, notify
from flaskspark.core.config import Config
from flaskspark.core.eventlog import Action, Event, actions, channels, conditions, digest, subscriptions, webpush
from flaskspark.core.eventlog.subscriptions import Rule

from tests.core.sso import client_for
from tests.core.test_notify_subscriptions import Fake, problem, secret_key, sso  # noqa: F401 - fixtures

MONDAY_NOON = datetime(2026, 12, 14, 12, 0).timestamp()
MONDAY_EVENING = datetime(2026, 12, 14, 20, 0).timestamp()
TUESDAY_0659 = datetime(2026, 12, 15, 6, 59).timestamp()
TUESDAY_0700 = datetime(2026, 12, 15, 7, 0).timestamp()
TUESDAY_0800 = datetime(2026, 12, 15, 8, 0).timestamp()


@pytest.fixture()
def tables(app):
    """Empty tables of the event log and the notifications."""
    from flaskspark.core import db
    from flaskspark.core.models import (EventActionRun, EventRow, NotifyChannel, NotifyDigest, NotifyKey, NotifyRule,
                                        NotifySent)

    def clear():
        with db.for_module(db.CORE).session() as s:
            for model in (NotifyChannel, NotifyRule, NotifySent, NotifyDigest, NotifyKey, EventActionRun, EventRow):
                s.execute(db.delete(model))

    clear()
    eventlog.store._last_prune = time.time()
    yield
    clear()


@pytest.fixture()
def fake(tables, monkeypatch):
    """The channel kind "fake" (one Fake for all its channels), everyone sees everything."""
    channel = Fake()
    monkeypatch.setitem(channels._kinds, "fake", channels.ChannelKind("fake", "Fake", build=lambda c: channel,
                                                                      render_kind="ntfy"))
    monkeypatch.setattr(subscriptions, "user_areas", lambda user_id, cfg=None, url=None: None)
    return channel


def subscribe(user_id: int = 1, **rule) -> tuple[int, Rule]:
    channel = subscriptions.add_channel(user_id, "fake", "Phone")
    saved = subscriptions.save_rule(user_id, {"severity": eventlog.WARNING, "channels": [channel.id], **rule})
    return channel.id, saved


def notifier(tmp_path, **section) -> notify.Notifier:
    return notify.Notifier(Config({"eventlog": {"base_url": "https://app.example"}, **section}), channels_=[],
                           outbox_dir=tmp_path)


# --- channel kinds of modules -------------------------------------------------------------------------------------
def test_a_module_adds_a_kind_with_a_send_function_a_select_and_a_test(tables, monkeypatch):
    sent, tested = [], []
    groups = [("ops", "Operations"), ("dev", "Development")]
    kind = channels.ChannelKind(
        "chat", "Chat", icon="chat",
        fields=(channels.ChannelField("group", "Group", channels.SELECT, options=lambda cfg: groups),
                channels.ChannelField("key", "API key", channels.PASSWORD),
                channels.ChannelField("hint", "Hint", channels.HIDDEN, required=False)),
        secret="key",
        send=lambda c, entry, title: sent.append((c.settings["group"], c.secret, title or entry["title"])),
        test=lambda c, entry: tested.append(c.id))
    channels.register(kind)
    try:
        assert [f.key for f in kind.form_fields()] == ["group", "key"]
        assert kind.fields[0].choices() == groups
        with pytest.raises(subscriptions.SubscriptionError, match="choose one of the options"):
            subscriptions.add_channel(1, "chat", "", {"group": "sales", "key": "k"})
        channel = subscriptions.add_channel(1, "chat", "", {"group": "ops", "key": "k-123"})
        built = subscriptions.build(channel)
        assert isinstance(built, channels.SentBy) and built.render_kind == "text"
        built.deliver({"title": "Hello", "message": ""})
        assert sent == [("ops", "k-123", "Hello")]
        assert subscriptions.send_test(1, channel.id) is None and tested == [channel.id]  # its own test
        groups.pop(0)  # the options are computed each time
        with pytest.raises(subscriptions.SubscriptionError):
            subscriptions.update_channel(1, channel.id, settings={"group": "ops"})
    finally:
        channels.unregister("chat")
    assert channels.get("chat") is None


def test_a_kind_is_checked_when_it_is_made():
    with pytest.raises(ValueError, match="build or send"):
        channels.ChannelKind("x", "X")
    with pytest.raises(ValueError, match="build or send"):
        channels.ChannelKind("x", "X", build=lambda c: None, send=lambda c, e, t: None)
    with pytest.raises(ValueError, match="secret"):
        channels.ChannelKind("x", "X", build=lambda c: None, secret="token")
    with pytest.raises(ValueError, match="key"):
        channels.ChannelKind("Not a key", "X", build=lambda c: None)
    with pytest.raises(TypeError):
        channels.register("x")
    assert set(channels.kinds()) >= {"ntfy", "mail", "toast", "webpush"}  # the core's kinds through the same API


# --- browser push -------------------------------------------------------------------------------------------------
def browser_subscription(endpoint="https://push.example/send/abc"):
    """A subscription as a browser makes it (a real P-256 key and an auth secret)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    raw = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    return {"endpoint": endpoint, "expirationTime": None, "keys": {"p256dh": b64(raw), "auth": b64(os.urandom(16))}}


def test_the_vapid_key_is_made_once_and_kept_encrypted(tables):
    from flaskspark.core import db
    from flaskspark.core.models import NotifyKey

    public = webpush.public_key()
    raw = base64.urlsafe_b64decode(public + "=" * (-len(public) % 4))
    assert len(raw) == 65 and raw[0] == 4  # an uncompressed P-256 point
    assert webpush.public_key() == public
    with db.session() as s:
        row = s.get(NotifyKey, "webpush")
        assert "PRIVATE KEY" not in row.secret
    assert webpush.vapid().private_key is not None
    assert webpush.subject(Config({})) == webpush.DEFAULT_SUBJECT
    assert webpush.subject(Config({"eventlog": {"base_url": "https://app.example/"}})) == "https://app.example"
    assert webpush.subject(Config({"eventlog": {"base_url": "http://app.local"}})) == webpush.DEFAULT_SUBJECT
    assert webpush.subject(Config({"notifications": {"webpush_subject": "mailto:ops@example.org"}})) == \
        "mailto:ops@example.org"


def test_one_channel_per_device(tables):
    sub = browser_subscription()
    channel, created = webpush.enable(1, sub, "Firefox · Linux")
    assert created and channel.kind == "webpush" and channel.name == "Firefox · Linux"
    assert json.loads(channel.secret)["endpoint"] == sub["endpoint"]
    assert channel.settings == {"endpoint": webpush.endpoint_hash(sub["endpoint"])}  # the endpoint only in the secret
    subscriptions.update_channel(1, channel.id, enabled=False)
    again, created = webpush.enable(1, json.dumps(sub), "")
    assert not created and again.id == channel.id and again.enabled and again.name == "Firefox · Linux"
    other = webpush.enable(1, browser_subscription("https://push.example/send/other"), "Phone")[0]
    assert len(subscriptions.channels_of(1)) == 2
    moved, created = webpush.enable(2, sub, "")  # the device is another user's now
    assert created and [c.id for c in subscriptions.channels_of(1)] == [other.id]
    assert [c.id for c in subscriptions.channels_of(2)] == [moved.id]
    for bad in ({"endpoint": "http://push.example/x", "keys": {"p256dh": "a", "auth": "b"}}, {"endpoint": "x"}, "{",
                None, {"endpoint": "https://push.example/x", "keys": {"auth": "b"}}):
        with pytest.raises(channels.ChannelError):
            webpush.enable(1, bad)
    assert webpush.disable(2, moved.settings["endpoint"]) and subscriptions.channels_of(2) == []
    assert not webpush.disable(2, moved.settings["endpoint"])


def test_a_push_is_encrypted_and_signed_for_the_push_service(tables):
    """The real pywebpush with a fake HTTP session: VAPID header, encrypted body, TTL and urgency."""
    channel, _ = webpush.enable(1, browser_subscription(), "Phone")
    posted = []

    class Session:
        def post(self, url, data=None, headers=None, timeout=None):
            posted.append((url, data, headers))
            return SimpleNamespace(status_code=201, text="", headers={})

    from pywebpush import webpush as real

    built = webpush.WebPushChannel(channel, send=lambda **kw: real(requests_session=Session(), **kw),
                                   cfg=Config({"notifications": {"webpush_subject": "mailto:ops@example.org"}}))
    built.deliver({"title": "Disk full", "message": "92 % used.", "priority": 5, "click": "https://app.example/e/1",
                   "event_id": "e1", "severity": "critical",
                   "buttons": [{"label": "Clean up", "url": "https://app.example/eventlog/action/t"}]})
    ((url, body, headers),) = posted
    assert url == "https://push.example/send/abc"
    assert headers["urgency"] == "high" and headers["ttl"] == str(webpush.TTL)
    assert headers["authorization"].startswith("vapid t=") and webpush.public_key() in headers["authorization"]
    assert headers["content-encoding"] == "aes128gcm" and b"Disk full" not in body


def test_the_payload_and_expired_subscriptions(tables):
    channel, _ = webpush.enable(1, browser_subscription(), "Phone")
    calls = []

    def send(**kw):
        calls.append(kw)

    webpush.WebPushChannel(channel, send=send).deliver(
        {"title": "T", "message": "x" * 10000, "priority": 2, "click": "", "event_id": "e1",
         "buttons": [{"label": "Retry", "url": "https://app.example/a/1"}]})
    data = json.loads(calls[0]["data"])
    assert len(calls[0]["data"].encode()) <= webpush.MAX_PAYLOAD and data["body"].endswith("…")
    assert data["url"] == "/" and data["tag"] == "e1" and data["actions"] == [
        {"action": "a0", "title": "Retry", "url": "https://app.example/a/1"}]
    assert calls[0]["headers"] == {"Urgency": "low"} and calls[0]["vapid_claims"] == {"sub": webpush.DEFAULT_SUBJECT}

    from pywebpush import WebPushException

    def failing(code):
        def send(**kw):
            raise WebPushException("push failed", response=SimpleNamespace(status_code=code))
        return send

    with pytest.raises(WebPushException):  # the push service is down: again later
        webpush.WebPushChannel(channel, send=failing(503)).deliver({"title": "T", "message": ""})
    with pytest.raises(notify.Undeliverable):
        webpush.WebPushChannel(channel, send=failing(400)).deliver({"title": "T", "message": ""})
    assert subscriptions.get_channel(1, channel.id).enabled
    with pytest.raises(notify.Undeliverable, match="expired"):
        webpush.WebPushChannel(channel, send=failing(410)).deliver({"title": "T", "message": ""})
    gone = subscriptions.get_channel(1, channel.id)
    assert not gone.enabled and "expired" in gone.test_error
    assert webpush.enable(1, browser_subscription(), "")[0].enabled  # enabled again on the device


def test_the_service_worker_is_served_at_the_root(client):
    answer = client.get("/sw.js")
    assert answer.status_code == 200 and answer.headers["Service-Worker-Allowed"] == "/"
    assert answer.mimetype == "text/javascript" and b'addEventListener("push"' in answer.data
    assert b"notificationclick" in answer.data
    from flaskspark.core.web.access import Access

    # a browser follows no redirect for a service worker: without a session (the update check) it must not go to login
    assert "core_service_worker" in Access.PUBLIC


# --- summaries ----------------------------------------------------------------------------------------------------
def test_outside_the_window_collect_and_send_one_summary_at_the_digest_time(fake, tmp_path):
    channel_id, _ = subscribe(1, start="08:00", end="18:00", outside="collect", digest_time="07:00", resolved=True)
    subscribe(2, start="08:00", end="18:00")  # drop (the default)
    n = notifier(tmp_path)
    first = problem()
    eventlog.report(first)
    n.send_event(eventlog.get(first.id), now=MONDAY_EVENING)
    second = problem(key="host.down:web-2", subject="web-2", severity=eventlog.WARNING)
    eventlog.report(second)
    n.send_event(eventlog.get(second.id), now=MONDAY_EVENING + 60)
    assert fake.entries == []  # nothing now, nothing for user 2 ever
    assert [(r.user_id, r.channel_id) for r in digest.pending()] == [(1, channel_id), (1, channel_id)]
    resolved = eventlog.resolve("monitor", "host.down:web-1")
    n.send_event(resolved, now=MONDAY_EVENING + 120)  # «resolved» is collected too: one line for the event
    assert len(digest.pending()) == 2
    assert digest.due(TUESDAY_0659) == {}
    assert digest.flush(TUESDAY_0659, Config({}), send=lambda *a: pytest.fail("not due")) == 0
    sent = []
    collected = lambda info, ch, entry: sent.append((info.id, entry)) or True  # noqa: E731
    assert digest.flush(TUESDAY_0700, Config({}), send=collected) == 1
    ((to, entry),) = sent
    assert to == channel_id and entry["title"] == "Summary: 2 events" and entry["category"] == digest.CATEGORY
    lines = entry["message"].splitlines()
    assert lines[0].endswith("[monitor] web-1: Host not reachable (resolved)")
    assert lines[1].endswith("[monitor] web-2: Host not reachable") and "(resolved)" not in lines[1]
    assert entry["priority"] == 4 and digest.pending() == []


def test_without_a_digest_time_the_summary_goes_when_the_window_opens(fake, tmp_path):
    subscribe(1, start="08:00", end="18:00", outside="collect")
    notifier(tmp_path).send_event(problem(), now=MONDAY_EVENING)
    (row,) = digest.pending()
    assert row.due is None
    assert digest.due(TUESDAY_0700) == {}
    assert len(digest.due(TUESDAY_0800)) == 1
    sent = []
    assert digest.flush(TUESDAY_0800, Config({}), send=lambda i, c, e: sent.append(e) or True) == 1
    assert sent[0]["title"] == "Summary: 1 event" and digest.pending() == []


def test_a_summary_that_cannot_go_out_stays_and_no_one_sends_it_twice(fake, tmp_path):
    subscribe(1, start="08:00", end="18:00", outside="collect", digest_time="07:00")
    notifier(tmp_path).send_event(problem(), now=MONDAY_EVENING)
    assert digest.flush(TUESDAY_0700, Config({}), send=lambda *a: False) == 0
    assert len(digest.pending()) == 1  # back for the next flush (and in the database over a restart)
    assert digest.flush(TUESDAY_0700, Config({}), send=lambda *a: (_ for _ in ()).throw(ConnectionError("x"))) == 0
    assert len(digest.pending()) == 1
    # the default sender: the Notifier (here without the queue: delivered at once)
    assert digest.flush(TUESDAY_0700, Config({})) == 1
    assert fake.entries[-1]["title"] == "Summary: 1 event" and digest.pending() == []
    assert digest.flush(TUESDAY_0700, Config({})) == 0


def test_a_rule_switched_off_sends_what_it_collected_and_a_removed_channel_drops_it(fake, tmp_path):
    channel_id, rule = subscribe(1, start="08:00", end="18:00", outside="collect")
    notifier(tmp_path).send_event(problem(), now=MONDAY_EVENING)
    assert digest.due(MONDAY_EVENING + 60) == {}
    subscriptions.save_rule(1, {"severity": eventlog.WARNING, "channels": [channel_id], "start": "08:00",
                                "end": "18:00", "outside": "collect", "enabled": False}, rule_id=rule.id)
    assert len(digest.due(MONDAY_EVENING + 60)) == 1
    subscriptions.delete_channel(1, channel_id)
    assert digest.pending() == []


def test_log_events_are_never_collected_and_drop_is_the_default(fake):
    subscribe(1, start="08:00", end="18:00")
    assert subscriptions.plan(problem(), now=MONDAY_EVENING).collect == []
    subscriptions.save_rule(1, {"severity": eventlog.INFO, "channels": [subscriptions.channels_of(1)[0].id],
                                "start": "08:00", "end": "18:00", "outside": "collect"})
    assert subscriptions.plan(problem(severity=eventlog.LOG), now=MONDAY_EVENING).collect == []
    assert len(subscriptions.plan(problem(severity=eventlog.INFO), now=MONDAY_EVENING).collect) == 1
    with pytest.raises(subscriptions.SubscriptionError, match="outside"):
        subscriptions.save_rule(1, {"source": "x", "outside": "later"})
    kept = subscriptions.save_rule(1, {"source": "x", "outside": "drop", "digest_time": "07:00"})
    assert kept.digest_time is None  # only when collecting


def test_the_service_sends_summaries_directly():
    from flaskspark.core.services.notifications.service import NotificationsService

    info = SimpleNamespace(id=3)
    assert NotificationsService.send_digest(info, Fake(), {"title": "T", "message": ""})
    assert not NotificationsService.send_digest(info, Fake(ConnectionError("down")), {"title": "T", "message": ""})
    assert NotificationsService.send_digest(info, Fake(notify.Undeliverable("no")), {"title": "T", "message": ""})


# --- conditions ---------------------------------------------------------------------------------------------------
@pytest.fixture()
def home():
    provider = conditions.register(conditions.fixed("home", "Home", {"away": True, "holiday": False, "night": None},
                                                    {"away": "Nobody home"}))
    yield provider
    conditions.unregister("home")


def test_conditions_must_all_hold_and_unknown_is_not_met(fake, home, caplog):
    channel_id, rule = subscribe(1, conditions=["home:away"])
    assert rule.conditions == ({"provider": "home", "value": "away"},)
    assert len(subscriptions.deliveries(problem())) == 1
    home.evaluate.states["away"] = False
    assert subscriptions.deliveries(problem()) == []
    home.evaluate.states["away"] = True
    subscriptions.save_rule(1, {"severity": eventlog.WARNING, "channels": [channel_id],
                                "conditions": [{"provider": "home", "value": "away"}, "home:night"]}, rule_id=rule.id)
    with caplog.at_level(logging.INFO, logger="flaskspark.core.eventlog.conditions"):
        assert subscriptions.deliveries(problem()) == []  # night: unknown
    assert "not known" in caplog.text
    subscriptions.save_rule(1, {"severity": eventlog.WARNING, "channels": [channel_id], "conditions": ["home:night"],
                                "outside": "collect"}, rule_id=rule.id)
    assert len(subscriptions.plan(problem()).collect) == 1  # not met: like outside the window
    conditions.unregister("home")
    assert not conditions.holds([{"provider": "home", "value": "away"}], conditions.Context(1, None, 0))
    for bad in (["home:away"], ["nope:x"], [{"provider": "home", "value": "x"}]):
        with pytest.raises(subscriptions.SubscriptionError, match="condition"):
            subscriptions.save_rule(1, {"source": "x", "conditions": bad})
    conditions.register(home)
    assert subscriptions.save_rule(1, {"source": "y", "conditions": ["", "home:away", "home:away"]}).conditions == (
        {"provider": "home", "value": "away"},)


def test_a_provider_that_fails_counts_as_unknown():
    def broken(value, context):
        raise RuntimeError("source down")

    provider = conditions.ConditionProvider("broken", "Broken", evaluate=broken,
                                            options=lambda cfg: (_ for _ in ()).throw(RuntimeError("down")))
    assert provider.check("x", conditions.Context(1, None, 0)) is None and provider.choices(Config({})) == []
    with pytest.raises(ValueError):
        conditions.register(conditions.ConditionProvider("a:b", "X", evaluate=broken))


# --- actions per rule ---------------------------------------------------------------------------------------------
@pytest.fixture()
def handlers():
    ran = []
    actions.register("host.restart", lambda event, user_id: ran.append(("restart", user_id)) or "restarted",
                     label="Restart")
    actions.register("host.ping", lambda event, user_id: ran.append(("ping", user_id)) or "pong")
    actions.register("host.wipe", lambda event, user_id: (_ for _ in ()).throw(RuntimeError("refused")))
    yield ran
    for name in ("host.restart", "host.ping", "host.wipe"):
        actions._handlers.pop(name, None)
        actions._labels.pop(name, None)


def with_actions(**kw) -> Event:
    return problem(actions=[Action("host.restart", "Restart", auto=True), Action("host.ping", "Ping"),
                            Action("host.wipe", "Wipe", auto=True)], **kw)


def test_the_mode_of_an_action_by_rule_and_window():
    monday, sunday = datetime(2026, 12, 14, 12, 0), datetime(2026, 12, 20, 12, 0)
    restart, ping = Action("host.restart", "Restart", auto=True), Action("host.ping", "Ping")
    rule = Rule(1, 1, actions={"host.restart": {"mode": "auto", "days": [0, 1, 2, 3, 4]},
                               "host.ping": {"mode": "auto"}, "host.wipe": {"mode": "off"},
                               "x": {"mode": "button", "start": "08:00", "end": "09:00"}})
    assert rule.action_mode(restart, monday) == actions.AUTO
    assert rule.action_mode(restart, sunday) == actions.BUTTON  # auto outside its window: a button
    assert rule.action_mode(ping, monday) == actions.BUTTON  # the source does not allow it without a person
    assert rule.action_mode(Action("host.wipe", "Wipe", auto=True), monday) == actions.OFF
    assert rule.action_mode(Action("x", "X"), monday) == actions.OFF  # a button outside its window: none
    assert rule.action_mode(Action("y", "Y"), monday) == actions.BUTTON  # nothing set: a button


def test_auto_runs_once_per_event_with_several_users_and_channels(fake, tmp_path, handlers):
    modes = {"host.restart": {"mode": "auto"}, "host.wipe": {"mode": "auto"}, "host.ping": {"mode": "button"}}
    _, rule1 = subscribe(1, actions=modes)
    extra = subscriptions.add_channel(1, "fake", "Second")
    subscriptions.save_rule(1, {"severity": eventlog.WARNING, "channels": [rule1.channels[0], extra.id],
                                "actions": modes}, rule_id=rule1.id)
    subscribe(2, actions=modes)
    n = notifier(tmp_path)
    done = n.report(with_actions())
    assert handlers == [("restart", 1)]  # once, by the first rule; the failing one ran once too
    assert len(fake.entries) == 3
    for entry in fake.entries:
        assert [b["label"] for b in entry["buttons"]] == ["Ping"]  # auto ones are no buttons
        assert "Done automatically: Restart (restarted)" in entry["message"]
        assert "Failed automatically: Wipe (refused)" in entry["message"]
    runs = {r["action"]: r for r in actions.runs(done.event.id)}
    assert runs["host.restart"]["ok"] and runs["host.restart"]["result"] == "restarted"
    assert runs["host.wipe"]["ok"] is False and runs["host.wipe"]["result"] == "refused"
    noted = eventlog.get(done.event.id).data["action_runs"]
    assert [(r["action"], r["ok"]) for r in noted] == [("host.restart", True), ("host.wipe", False)]
    n.send_event(eventlog.get(done.event.id))  # the same event again (e.g. escalated): not run again
    assert handlers == [("restart", 1)]
    assert actions.run_auto(done.event, "host.restart") is None


def test_button_off_and_the_default(fake, tmp_path, handlers):
    subscribe(1, actions={"host.ping": {"mode": "off"}, "host.wipe": "off"})
    notifier(tmp_path).report(with_actions())
    assert [b["label"] for b in fake.entries[-1]["buttons"]] == ["Restart"]  # nothing set: a button
    assert handlers == []


def test_no_automatic_run_when_the_event_is_only_collected_or_resolved(fake, tmp_path, handlers):
    subscribe(1, start="08:00", end="18:00", outside="collect", resolved=True, actions={"host.restart": "auto"})
    notifier(tmp_path).send_event(with_actions(), now=MONDAY_EVENING)
    assert handlers == [] and len(digest.pending()) == 1


def test_action_modes_are_checked():
    clean = subscriptions.clean_actions
    assert clean({"a": "button", "b": {"mode": "auto", "days": ["", "0"], "start": "8:00", "end": "17:00"},
                  "c": {"mode": "off"}}) == {"b": {"mode": "auto", "days": [0], "start": "08:00", "end": "17:00"},
                                             "c": {"mode": "off"}}
    for bad, text in (({"a": "sometimes"}, "mode"), ({"": "auto"}, "action"), ("auto", "mode"),
                      ({"a": {"mode": "auto", "start": "08:00"}}, "start and an end")):
        with pytest.raises(subscriptions.SubscriptionError, match=text):
            clean(bad)


# --- the page -----------------------------------------------------------------------------------------------------
def test_the_page_with_push_summaries_conditions_and_actions(sso, fake, home, handlers):  # noqa: F811
    users = sso.test_users
    user = client_for(sso, "user")

    def post(**body):
        return user.post("/profile/notifications", json=body)

    page = user.get("/profile/notifications").get_data(as_text=True)
    assert 'data-add-kind="webpush"' in page and "data-webpush" in page and webpush.public_key() in page
    assert 'name="outside"' in page and 'value="home:away"' in page and "Nobody home" in page
    assert 'name="action_mode.host.restart"' in page and ">Restart<" in page

    sub = browser_subscription()
    answer = post(action="enable_webpush", subscription=sub, name="Firefox · Linux")
    assert answer.status_code == 200 and "on for this device" in answer.get_json()["message"]
    assert "switched on again" in post(action="enable_webpush", subscription=sub, name="").get_json()["message"]
    assert post(action="enable_webpush", subscription={"endpoint": "x"}).status_code == 400
    (device,) = subscriptions.channels_of(users["user"])
    page = user.get("/profile/notifications").get_data(as_text=True)
    assert f'data-channel-endpoint="{device.settings["endpoint"]}"' in page and sub["endpoint"] not in page

    assert post(action="save_base", severity="warning", channels=["", str(device.id)], days=["", "0", "1"],
                start="08:00", end="18:00", outside="collect", digest_time="07:00", conditions=["", "home:away"],
                **{"action_mode.host.restart": "auto", "action_days.host.restart": ["", "0"],
                   "action_start.host.restart": "", "action_end.host.restart": "",
                   "action_mode.host.ping": "button", "action_days.host.ping": ["", "0", "1", "2", "3", "4", "5", "6"],
                   "action_start.host.ping": "", "action_end.host.ping": ""}).status_code == 200
    (rule,) = subscriptions.rules_of(users["user"])
    assert (rule.outside, rule.digest_time, rule.conditions) == ("collect", "07:00", ({"provider": "home",
                                                                                        "value": "away"},))
    assert rule.actions == {"host.restart": {"mode": "auto", "days": [0]}}
    assert post(action="save_base", severity="warning", channels=[str(device.id)]).status_code == 200
    assert subscriptions.rules_of(users["user"])[0].actions == rule.actions  # a form without them keeps them
    assert post(action="save_base", severity="warning", channels=[str(device.id)],
                **{"action_mode.host.restart": "sometimes"}).status_code == 400
    assert post(action="save_rule", kind="monitor|", conditions="nope:x").status_code == 400

    assert post(action="disable_webpush", endpoint=device.settings["endpoint"]).status_code == 200
    assert subscriptions.channels_of(users["user"]) == []
    german = client_for(sso, "user")
    german.environ_base["HTTP_ACCEPT_LANGUAGE"] = "de"
    page = german.get("/profile/notifications").get_data(as_text=True)
    assert "Auf diesem Gerät einschalten" in page and "Ausserhalb dieser Zeit" in page and "ß" not in page
    subscriptions.delete_rule(users["user"], rule.id)


def test_notifications_service_loads_the_modules_and_connects_events(monkeypatch):
    """The modules' channel kinds are known in the notifications service, and their send() may make NATS requests."""
    from flaskspark.core import events, modules
    from flaskspark.core.services.notifications import service as notifications_service

    calls = []
    monkeypatch.setattr(modules, "load", lambda cfg: calls.append(("load", cfg)) or [])
    monkeypatch.setattr(events, "init", lambda user, name="": calls.append(("init", user, name)))
    notifications_service.prepare(cfg="cfg")
    assert calls == [("load", "cfg"), ("init", "notify", "notifications")]
    calls.clear()
    monkeypatch.setattr(modules, "load", lambda cfg: (_ for _ in ()).throw(RuntimeError("broken")))
    notifications_service.prepare(cfg="cfg")  # a broken module: the core's channels still work
    assert calls == [("init", "notify", "notifications")]
