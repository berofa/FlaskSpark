"""The event log (flaskspark.core.eventlog): storing, keys and status, severities set by an admin, incidents,
retention, rendering for the channels, signed action links and their page, events through the Notifier."""
from __future__ import annotations

import time

import pytest

from flaskspark.core import eventlog, notify
from flaskspark.core.config import Config
from flaskspark.core.eventlog import Action, Event, actions, render

KEY = b"k" * 32


@pytest.fixture()
def log(app):
    """An empty event log (the demo app's database)."""
    from flaskspark.core import db
    from flaskspark.core.models import EventActionUse, EventRow, EventSeverity

    def clear():
        with db.for_module(db.CORE).session() as s:
            for model in (EventRow, EventSeverity, EventActionUse):
                s.execute(db.delete(model))

    clear()
    eventlog.store._last_prune = time.time()  # no pruning in between unless a test asks for it
    yield
    clear()


def problem(**kw) -> Event:
    data = {"source": "monitor", "type": "host.down", "subject": "web", "key": "host.down:web",
            "severity": eventlog.WARNING, "title": "Host not reachable", "summary": "No answer for 2 minutes."}
    return Event(**{**data, **kw})


# --- storing ------------------------------------------------------------------------------------------------------
def test_an_event_without_a_key_has_nothing_to_resolve(log):
    done = eventlog.report(Event(source="home", type="washer.done", title="Washing machine done"))
    assert done.created and done.event.status == eventlog.NONE and done.event.severity == eventlog.INFO
    assert eventlog.get(done.event.id).title == "Washing machine done"


def test_the_same_key_updates_the_open_event_and_the_severity_only_rises(log):
    first = eventlog.report(problem(ts=100.0))
    again = eventlog.report(problem(ts=160.0, severity=eventlog.INFO, summary="Still no answer."))
    assert not again.created and not again.escalated and again.event.id == first.event.id
    assert again.event.count == 2 and again.event.last_ts == 160.0 and again.event.severity == eventlog.WARNING
    assert again.event.summary == "Still no answer."
    worse = eventlog.report(problem(ts=220.0, severity=eventlog.CRITICAL))
    assert worse.escalated and worse.event.severity == eventlog.CRITICAL and worse.event.count == 3
    assert len(eventlog.query(source="monitor")) == 1


def test_resolved_and_reported_again_is_a_new_event(log):
    first = eventlog.report(problem())
    resolved = eventlog.resolve("monitor", "host.down:web", summary="Back after %(minutes)s minutes.",
                                params={"minutes": 4})
    assert resolved.status == eventlog.RESOLVED and resolved.resolved_ts and resolved.params == {"minutes": 4}
    assert eventlog.resolve("monitor", "host.down:web") is None  # nothing active any more
    second = eventlog.report(problem())
    assert second.created and second.event.id != first.event.id


def test_acknowledged_stays_active(log):
    first = eventlog.report(problem())
    ack = eventlog.acknowledge(first.event.id, user_id=7)
    assert ack.status == eventlog.ACKNOWLEDGED and ack.acknowledged_by == 7
    assert not eventlog.report(problem()).created
    assert eventlog.acknowledge("missing") is None


def test_reported_as_resolved_right_away(log):
    done = eventlog.report(problem(), resolved=True)
    assert done.event.status == eventlog.RESOLVED and done.event.resolved_ts


def test_an_event_needs_source_type_title_and_a_known_severity(log):
    with pytest.raises(eventlog.EventError):
        eventlog.report(Event(source="", type="x", title="y"))
    with pytest.raises(eventlog.EventError):
        eventlog.report(Event(source="x", type="y", title="z", severity="urgent"))


def test_details_links_and_actions_are_kept(log):
    done = eventlog.report(problem(details=[("Load", 3.5), ("Since", None)], links=[("Dashboard", "https://d/x")],
                                   actions=[Action("host.shutdown", "Shut down", auto=True)], data={"vmid": 410}))
    event = eventlog.get(done.event.id)
    assert event.details == [["Load", "3.5"], ["Since", ""]] and event.links == [["Dashboard", "https://d/x"]]
    assert event.actions == [Action("host.shutdown", "Shut down", True)] and event.data == {"vmid": 410}


# --- severities set by an admin -----------------------------------------------------------------------------------
def test_an_admin_sets_the_severity_of_a_type(log):
    eventlog.set_severity("deploy", "VersionMismatch", eventlog.INFO, user_id=1)
    done = eventlog.report(Event(source="deploy", type="VersionMismatch", title="Version mismatch",
                                 severity=eventlog.WARNING))
    assert done.event.severity == eventlog.INFO and done.event.suggested == eventlog.WARNING
    assert eventlog.severities() == {("deploy", "VersionMismatch"): eventlog.INFO}
    eventlog.set_severity("deploy", "VersionMismatch", None)
    assert eventlog.severities() == {}
    with pytest.raises(eventlog.EventError):
        eventlog.set_severity("deploy", "x", "loud")


# --- query, areas, incidents --------------------------------------------------------------------------------------
def test_query_filters(log):
    eventlog.report(problem(area="servers", ts=100.0))
    eventlog.report(Event(source="trading", type="price", title="BTC", area="trading", ts=200.0))
    eventlog.report(Event(source="core", type="x", title="Admins only", ts=300.0))
    assert [e.title for e in eventlog.query()] == ["Admins only", "BTC", "Host not reachable"]
    assert [e.title for e in eventlog.query(areas=["servers"])] == ["Host not reachable"]
    assert {e.title for e in eventlog.query(areas=["trading", None])} == {"BTC", "Admins only"}
    assert eventlog.query(areas=[]) == []
    assert [e.title for e in eventlog.query(since=150.0, until=250.0)] == ["BTC"]
    assert [e.title for e in eventlog.query(status=(eventlog.OPEN,))] == ["Host not reachable"]
    assert [e.title for e in eventlog.query(severities=(eventlog.WARNING,))] == ["Host not reachable"]



def test_query_by_several_kinds(log):
    eventlog.report(problem(ts=100.0))
    eventlog.report(problem(type="disk.full", key="disk.full:web", title="Disk full", ts=110.0))
    eventlog.report(Event(source="trading", type="price", title="BTC", ts=200.0))
    eventlog.report(Event(source="backup", type="failed", title="Backup failed", ts=300.0))

    def titles(**kw):
        return {e.title for e in eventlog.query(**kw)}

    # a pair, a whole source (type None) and a pair of another source together
    assert titles(kinds=[("monitor", "host.down"), ("trading", "price")]) == {"Host not reachable", "BTC"}
    assert titles(kinds=[("monitor", None), ("backup", "failed")]) == {"Host not reachable", "Disk full", "Backup failed"}
    assert titles(kinds=[("monitor", None), ("monitor", "disk.full")]) == {"Host not reachable", "Disk full"}
    assert titles(kinds=iter([("trading", "price"), ("trading", "price")])) == {"BTC"}  # any iterable, repeats once
    assert titles(kinds=[("monitor", "missing")]) == set()
    assert eventlog.query(kinds=[]) == []  # nothing chosen: nothing (None: no filter)
    assert len(eventlog.query(kinds=None)) == 4
    # with the other filters: all must match
    assert titles(kinds=[("monitor", None), ("trading", None)], source="monitor") == {"Host not reachable", "Disk full"}
    assert titles(kinds=[("monitor", None)], since=105.0) == {"Disk full"}

def test_incidents_hold_their_events(log):
    node = eventlog.report(problem(subject="node-1", key="host.down:node-1", severity=eventlog.CRITICAL)).event
    guests = [eventlog.report(problem(subject=g, key=f"host.down:{g}", ts=time.time() + i)).event
              for i, g in enumerate(["web", "db"])]
    assert all(eventlog.attach(g.id, node.id) for g in guests)
    assert [e.subject for e in eventlog.children(node.id)] == ["web", "db"]
    assert [e.subject for e in eventlog.query(top_level=True)] == ["node-1"]
    assert not eventlog.attach("missing", node.id) and not eventlog.attach(guests[0].id, "missing")
    with pytest.raises(eventlog.EventError):
        eventlog.attach(node.id, node.id)
    assert eventlog.attach(guests[0].id, None) and len(eventlog.children(node.id)) == 1


# --- retention ----------------------------------------------------------------------------------------------------
def test_old_resolved_and_keyless_events_go_active_problems_stay(log):
    day = 86400
    now = 1_000 * day
    eventlog.report(Event(source="s", type="t", title="old log", severity=eventlog.LOG, ts=now - 31 * day))
    eventlog.report(Event(source="s", type="t", title="new log", severity=eventlog.LOG, ts=now - 29 * day))
    eventlog.report(problem(title="old open", ts=now - 999 * day))
    eventlog.report(problem(title="old resolved", key="k2", ts=now - 400 * day), resolved=True)
    cfg = Config({"eventlog": {"retention_days": {"warning": 300, "info": "many"}}})
    assert eventlog.retention(cfg)["warning"] == 300 and eventlog.retention(cfg)["info"] == 90
    assert eventlog.prune(cfg, now=now) == 2
    assert {e.title for e in eventlog.query()} == {"new log", "old open"}


# --- rendering ----------------------------------------------------------------------------------------------------
def test_one_look_for_every_channel(log):
    event = eventlog.report(problem(details=[("Load", "3.5")], links=[("Status", "https://s/web")])).event
    msg = render.render(event, "ntfy", locale="en")
    assert msg.title == "Host not reachable" and msg.priority == 4 and msg.tags == ["warning"]
    assert msg.text == "Concerns: web\nNo answer for 2 minutes.\n\nLoad: 3.5" and msg.click == "https://s/web"
    render.source_label("monitor", "Monitoring")
    render.subject_label("monitor", "Host")
    try:
        assert render.render(event, "mail", locale="en").title == "Host not reachable"
        assert render.render(event, "mail", locale="en").text.startswith("Host: web\n")
        assert render.heading_of(event, locale="en") == "Monitoring: web: Host not reachable"
    finally:
        render._source_labels.clear()
        render._subject_labels.clear()
    again = eventlog.report(problem(severity=eventlog.CRITICAL)).event
    msg = render.render(again, "text", locale="en", now=again.ts)
    assert msg.priority == 5 and msg.tags == ["rotating_light"] and "2 times since" in msg.text
    gone = eventlog.resolve("monitor", "host.down:web")
    msg = render.render(gone, "ntfy", locale="en", now=gone.resolved_ts)
    assert msg.title == "Host not reachable" and msg.tags == ["white_check_mark"]
    # resolved: no summary and details of the state that is over, but when it began and ended
    assert msg.text.splitlines()[:2] == ["Problem resolved", "Concerns: web"] and "Load" not in msg.text
    assert msg.text.splitlines()[2].startswith("Began ") and msg.text.endswith(", after 0 min")
    de = render.render(gone, "ntfy", locale="de", now=gone.resolved_ts)
    assert de.title == "Host not reachable" and de.text.startswith("Problem behoben\nBetrifft: web\nBegonnen ")


def test_durations():
    assert render.duration(299, "en") == "5 min"
    assert render.duration(2 * 3600 + 300, "de") == "2 Std. 5 Min."
    assert render.duration(3 * 86400 + 4 * 3600, "en") == "3 d 4 h"


def test_the_subject_is_named_once_and_urls_without_scheme():
    render.source_label("alertmanager", "Alertmanager")
    try:
        event = Event(source="alertmanager", type="WebsiteDown", subject="https://n8n.example.org",
                      title="https://n8n.example.org not reachable", summary="No answer for 3 minutes.",
                      details=[("instance", "https://n8n.example.org"), ("job", "blackbox_http"), ("kind", "website"),
                               ("object", "n8n.example.org"), ("target", "https://n8n.example.org/")])
        event.check()
        msg = render.render(event, "ntfy", locale="en")
        assert msg.title == "n8n.example.org not reachable" and not msg.text.startswith("Concerns")
        assert render.heading_of(event, "en") == "Alertmanager: n8n.example.org not reachable"
        other = Event(source="alertmanager", type="t", subject="http://web", title="Website down")
        assert render.render(other, "ntfy", locale="en").title == "Website down"
        assert render.render(other, "ntfy", locale="en").text == "Concerns: web"
        assert render.heading_of(other, "en") == "Alertmanager: web: Website down"
        render.hide_details("alertmanager", "job", "kind", "instance", "target")
        assert render.render(event, "ntfy", locale="en").text == "No answer for 3 minutes.\n\nobject: n8n.example.org"
        short = Event(source="monitor", type="t", subject="web", title="website slow")
        assert render.heading_of(short, "en") == "Monitor: web: website slow"
        job = Event(source="homelab", type="job.run", subject="homelab-update", title="Homelab-Update failed")
        assert render.heading_of(job, "en") == "Homelab-Update failed"
        run = Event(source="homelab", type="job.run", subject="homelab-appcheck", title="App updates", summary="6 hosts")
        assert render.render(run, "ntfy", locale="en").text == "6 hosts"  # a job's name is no subject worth a line
    finally:
        render._source_labels.clear()
        render._hidden_details.clear()


def test_texts_are_translated(log):
    event = Event(source="backup", type="failed", title="Problem resolved")
    assert render.render(event, "text", locale="de").title == "Problem behoben"


def test_long_texts_are_cut_within_the_limit():
    event = Event(source="s", type="t", title="Many changes",
                  details=[(f"/tmp/some/long/path/number/{n}", "new executable") for n in range(200)])
    event.check()
    msg = render.render(event, "ntfy", locale="en")
    assert len(msg.text.encode()) <= 4096 and msg.text.endswith("…")
    assert render.render(event, "mail", locale="en").text.count("\n") == 199  # no limit


def test_buttons_are_signed_links_within_the_channels_limit(log, monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "test-key")
    event = eventlog.report(problem(actions=[Action(f"a{n}", f"Action {n}") for n in range(4)])).event
    msg = render.render(event, "ntfy", locale="en", action_url=lambda t: f"https://app/eventlog/action/{t}")
    assert [b["label"] for b in msg.buttons] == ["Action 0", "Action 1", "Action 2"]
    assert "More actions in the application: Action 3" in msg.text
    req = actions.verify(msg.buttons[0]["url"].rsplit("/", 1)[1])
    assert (req.event_id, req.action) == (event.id, "a0")
    text = render.render(event, "text", locale="en", action_url=lambda t: f"https://app/x/{t}").text
    assert "Action 0: https://app/x/" in text  # no buttons in chat messages: the links in the text
    assert render.render(event, "ntfy", locale="en").buttons == []  # without action_url


# --- actions ------------------------------------------------------------------------------------------------------
def test_a_signed_link_runs_its_action_once(log):
    ran = []
    actions.register("host.shutdown", lambda event, user: ran.append((event.subject, user)) or "Shut down.")
    event = eventlog.report(problem()).event
    token = actions.sign(event.id, "host.shutdown", key=KEY)
    assert actions.use(token, user_id=3, key=KEY) == "Shut down." and ran == [("web", 3)]
    with pytest.raises(actions.ActionError, match="already used"):
        actions.use(token, key=KEY)
    assert ran == [("web", 3)]


def test_forged_expired_and_unknown_links_do_nothing(log):
    event = eventlog.report(problem()).event
    token = actions.sign(event.id, "host.shutdown", key=KEY)
    with pytest.raises(actions.ActionError, match="signature"):
        actions.verify(token, key=b"other" * 8)
    payload, sig = token.split(".")
    with pytest.raises(actions.ActionError):
        actions.verify(payload[:-2] + "xx." + sig, key=KEY)
    with pytest.raises(actions.ActionError, match="expired"):
        actions.verify(actions.sign(event.id, "x", valid_for=10, now=100.0, key=KEY), now=111.0, key=KEY)
    with pytest.raises(actions.ActionError, match="no handler"):
        actions.use(actions.sign(event.id, "nobody.handles.this", key=KEY), key=KEY)
    actions.register("noop", lambda event, user: "ok")
    with pytest.raises(actions.ActionError, match="gone"):
        actions.use(actions.sign("missing", "noop", key=KEY), key=KEY)
    with pytest.raises(actions.ActionError):
        actions.verify("nonsense")


def test_the_page_of_a_link_asks_first_and_runs_on_post(log, client, monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "test-key")
    ran = []
    actions.register("demo.restart", lambda event, user: ran.append(event.id) or "Restarted.")
    event = eventlog.report(problem(actions=[Action("demo.restart", "Restart")])).event
    token = actions.sign(event.id, "demo.restart")
    page = client.get(f"/eventlog/action/{token}")
    assert page.status_code == 200 and b"<form method=\"post\">" in page.data and b"Restart" in page.data
    assert ran == []  # opening the link runs nothing
    done = client.post(f"/eventlog/action/{token}", headers={"Accept": "application/json"})
    assert done.status_code == 200 and done.get_json() == {"ok": True, "message": "Restarted."}
    again = client.post(f"/eventlog/action/{token}", headers={"Accept": "application/json"})
    assert again.status_code == 410 and again.get_json()["ok"] is False
    assert client.get("/eventlog/action/forged.token").status_code == 410
    assert ran == [event.id]


# --- through the Notifier -----------------------------------------------------------------------------------------
class Channel(notify.NotificationChannel):
    kind, render_kind = "fake", "ntfy"

    def __init__(self):
        self.entries = []

    def deliver(self, entry, title=None):
        self.entries.append(entry)


@pytest.fixture()
def subscribed(log, monkeypatch):
    """User 1 subscribed to every severity (with «resolved») over a channel of the kind "fake" (a Channel); the user
    may see everything."""
    from flaskspark.core.eventlog import channels, subscriptions
    from flaskspark.core.models import NotifyChannel, NotifyRule, NotifySent

    channel = Channel()
    monkeypatch.setitem(channels._kinds, "fake", channels.ChannelKind("fake", "Fake", build=lambda c: channel,
                                                                      render_kind="ntfy"))
    monkeypatch.setattr(subscriptions, "user_areas", lambda user_id, cfg=None, url=None: None)
    from flaskspark.core import db

    def clear():
        with db.for_module(db.CORE).session() as s:
            for model in (NotifyChannel, NotifyRule, NotifySent):
                s.execute(db.delete(model))

    clear()
    mine = subscriptions.add_channel(1, "fake", "Phone")
    for severity in subscriptions.BASE_SEVERITIES:
        subscriptions.save_rule(1, {"severity": severity, "channels": [mine.id], "resolved": True})
    yield channel
    clear()


def test_the_notifier_tells_new_and_more_severe_events_and_their_end(subscribed, tmp_path):
    channel = subscribed
    notifier = notify.Notifier(Config({"eventlog": {"base_url": ""}}), channels_=[Channel()], outbox_dir=tmp_path)
    notifier.report(problem())
    notifier.report(problem())  # the same problem again: stored, not told again
    notifier.report(problem(severity=eventlog.CRITICAL))  # more severe: told
    notifier.report(Event(source="job", type="job.run", title="Backup done", severity=eventlog.LOG))  # only kept
    notifier.resolve("monitor", "host.down:web")
    assert [(e["title"], e["priority"]) for e in channel.entries] == [
        ("Host not reachable", 4), ("Host not reachable", 5), ("Host not reachable", 3)]
    assert channel.entries[-1]["message"].startswith("Problem resolved\nConcerns: web\nBegan ")
    assert all(abs(e["queued"] - time.time()) < 60 for e in channel.entries)  # "late" counts from here
    assert len(eventlog.query()) == 2
    assert notifier.channels[0].entries == []  # the global channels are for send() only


def test_the_notifier_adds_buttons_with_a_base_url(subscribed, tmp_path, monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "test-key")
    channel = subscribed
    notifier = notify.Notifier(Config({"eventlog": {"base_url": "https://app.example/"}}), channels_=[],
                               outbox_dir=tmp_path, enabled=lambda t: t != "muted.type")
    notifier.report(problem(actions=[Action("host.shutdown", "Shut down")]))
    (entry,) = channel.entries
    assert entry["buttons"][0]["url"].startswith("https://app.example/eventlog/action/")
    headers = notify.NtfyChannel("https://n", "t").headers(entry)
    assert headers["Actions"].decode().startswith('http, "Shut down", https://app.example/eventlog/action/')
    notifier.report(Event(source="s", type="muted.type", title="Muted"))
    assert len(channel.entries) == 1 and len(eventlog.query()) == 2


def test_the_notification_history_is_opt_in(log, tmp_path):
    channel = Channel()
    notify.Notifier(Config({}), channels_=[channel], outbox_dir=tmp_path).send("Off", "x")
    assert notify.history() == []
    on = notify.Notifier(Config({"notifications": {"history": True}}), channels_=[channel], outbox_dir=tmp_path,
                         enabled=lambda c: c != "noisy")
    on.send("First", "one", priority=notify.HIGH)
    on.send("Muted", "two", category="noisy")
    found = notify.history()
    assert [(e["title"], e.get("muted", False)) for e in found] == [("Muted", True), ("First", False)]
    assert found[1]["priority"] == notify.HIGH and found[1]["message"] == "one"
    assert notify.history(limit=1)[0]["title"] == "Muted"
    (event,) = eventlog.query(severities=(eventlog.WARNING,))
    assert event.type == notify.HISTORY_TYPE and event.status == eventlog.NONE


# --- for the pages of an application ------------------------------------------------------------------------------
def test_every_change_tells_the_browsers(log, monkeypatch):
    told = []
    monkeypatch.setattr(eventlog.store.events, "emit", lambda topic, *a, **kw: told.append(topic))
    event = eventlog.report(problem()).event
    eventlog.acknowledge(event.id)
    eventlog.acknowledge(event.id)  # nothing changes: nothing told
    other = eventlog.report(Event(source="s", type="t", title="Other")).event
    eventlog.attach(other.id, event.id)
    eventlog.resolve("monitor", "host.down:web")
    eventlog.resolve("monitor", "host.down:web")  # nothing active: nothing told
    eventlog.set_severity("s", "t", eventlog.LOG)
    eventlog.set_severity("s", "t", None)
    eventlog.set_severity("s", "t", None)  # nothing set: nothing told
    assert told == ["eventlog"] * 7


def test_subject_filter_pages_and_kinds(log):
    for n, subject in enumerate(["Web-1", "web-2", "db", "50%_full"]):
        eventlog.report(problem(subject=subject, key=f"k{n}", ts=100.0 + n, area="servers" if n else None))
    assert [e.subject for e in eventlog.query(subject="WEB")] == ["web-2", "Web-1"]
    assert [e.subject for e in eventlog.query(subject="%_")] == ["50%_full"]  # no wildcards
    assert [e.subject for e in eventlog.query(limit=2, offset=1)] == ["db", "web-2"]
    eventlog.report(Event(source="backup", type="backup.done", title="Done", area="files"))
    assert eventlog.kinds() == [("backup", "backup.done"), ("monitor", "host.down")]
    assert eventlog.kinds(areas=["files"]) == [("backup", "backup.done")]
    assert eventlog.kinds(areas=[]) == []


def test_an_action_runs_from_a_page_once_per_click(log):
    ran = []
    actions.register("page.restart", lambda event, user: ran.append(user) or "Restarted.")
    event = eventlog.report(problem(actions=[Action("page.restart", "Restart")])).event
    assert actions.run(event.id, "page.restart", user_id=4, key=KEY) == "Restarted."
    assert actions.run(event.id, "page.restart", user_id=4, key=KEY) == "Restarted."  # a new click, a new run
    assert ran == [4, 4]
    with pytest.raises(actions.ActionError, match="no action"):
        actions.run(event.id, "host.shutdown", key=KEY)
    with pytest.raises(actions.ActionError, match="gone"):
        actions.run("missing", "page.restart", key=KEY)


# --- events of one user -------------------------------------------------------------------------------------------
def test_an_event_of_one_user_keeps_its_user_and_its_own_key(log):
    mine = eventlog.report(problem(user_id=7, ts=100.0))
    assert mine.event.user_id == 7 and eventlog.get(mine.event.id).user_id == 7
    again = eventlog.report(problem(user_id=7, ts=160.0))
    assert not again.created and again.event.id == mine.event.id and again.event.user_id == 7
    other = eventlog.report(problem(user_id=8, ts=170.0))  # the same key of another user: another problem
    everyone = eventlog.report(problem(ts=180.0))
    assert other.created and everyone.created and everyone.event.user_id is None
    assert eventlog.resolve("monitor", "host.down:web", user_id=8).id == other.event.id
    assert eventlog.get(mine.event.id).status == eventlog.OPEN
    assert eventlog.resolve("monitor", "host.down:web").id == everyone.event.id


def test_a_page_shows_a_user_their_own_events_and_those_of_nobody(log):
    eventlog.report(Event(source="s", type="mine", title="Mine", user_id=1, area="a"))
    eventlog.report(Event(source="s", type="theirs", title="Theirs", user_id=2, area="a"))
    eventlog.report(Event(source="s", type="all", title="All", area="a"))
    assert {e.title for e in eventlog.query(areas=["a"], for_user=1)} == {"Mine", "All"}
    assert {e.title for e in eventlog.query(user_id=2)} == {"Theirs"}
    assert {e.title for e in eventlog.query()} == {"Mine", "Theirs", "All"}  # admins: everything
    assert eventlog.kinds(["a"], for_user=1) == [("s", "all"), ("s", "mine")]


def test_the_events_own_link_wins_over_the_notifiers_click(log, tmp_path, monkeypatch):
    from flaskspark.core.eventlog import subscriptions
    from flaskspark.core.eventlog.channels import UserChannel

    sent = []

    class Channel:
        render_kind = "ntfy"
        kind = "fake"

        def deliver(self, entry, title=None):
            sent.append(entry)

    info = UserChannel(id=1, user_id=1, kind="fake", name="", settings={}, enabled=True)
    monkeypatch.setattr(subscriptions, "plan", lambda event, **kw: subscriptions.Plan(send=[(1, info, None)]))
    monkeypatch.setattr(subscriptions, "build", lambda info, cfg=None: Channel())
    monkeypatch.setattr(subscriptions, "record_sent", lambda *a, **kw: None)
    notifier = notify.Notifier(Config({}), channels_=[], outbox_dir=tmp_path, click="https://app/")
    notifier.report(problem(key=None, links=[("Chart", "https://app/chart/BTC")]))
    notifier.report(problem(key=None, type="other"))
    assert [e["click"] for e in sent] == ["https://app/chart/BTC", "https://app/"]
