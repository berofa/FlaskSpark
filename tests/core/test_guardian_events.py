"""#12: the guardian's findings are events (source "guardian"): the event log keeps, notifies and resolves them by the
users' rules and maintenance; only what the event log's delivery itself depends on (NATS, the notification queue,
the notifications service, the guardian failing) still goes straight to the channels (the emergency way)."""

from __future__ import annotations

from flaskspark.core.config import Config
from flaskspark.core.services.guardian.base import CRITICAL, WARNING, Finding, GuardCheck, GuardContext, settings
from flaskspark.core.services.guardian.guard import EMERGENCY, Guard, is_emergency

NOW = 1_800_000_000.0


class Direct:
    def __init__(self):
        self.sent = []

    def send(self, title, message, **kw):
        self.sent.append(title)

    def flush(self):
        return True


class Reporter:
    def __init__(self, fail=False):
        self.reported, self.resolved, self.fail = [], [], fail

    def report(self, event):
        if self.fail:
            raise OSError("database locked")
        event.check()
        self.reported.append(event)

    def resolve(self, source, key, summary=None, params=None):
        self.resolved.append((source, key))


class Findings(GuardCheck):
    def __init__(self):
        self.now = []

    def run(self, ctx):
        return list(self.now)


def guard(tmp_path, reporter, nats_ok=True):
    check = Findings()
    g = Guard(Config({}), Direct(), checks=[check], state_file=tmp_path / "findings.json", reporter=reporter,
              context=lambda cfg, opt, now: GuardContext(cfg, opt, now, read_nats=lambda: {"ok": nats_ok}))
    return g, check


def test_a_finding_becomes_an_event_and_is_resolved_by_the_log(tmp_path):
    reporter = Reporter()
    g, check = guard(tmp_path, reporter)
    check.now = [Finding("service:mail", CRITICAL, "%(label)s: no heartbeat", "No instance of %(name)s.",
                         params={"label": "Mail", "name": "flaskspark-mail"})]
    sent = g.run_once(NOW)
    assert [s["via"] for s in sent] == ["event"] and g.notifier.sent == []
    (event,) = reporter.reported
    assert (event.source, event.type, event.subject, event.key, event.severity) == (
        "guardian", "service", "flaskspark-mail", "guardian:service:mail", CRITICAL)
    assert event.title == "%(label)s: no heartbeat" and event.params["name"] == "flaskspark-mail"
    # no reminders of its own: the event log and the users' rules decide
    assert g.run_once(NOW + 10 * 3600) == [] and len(reporter.reported) == 1
    check.now = []
    g.run_once(NOW + 11 * 3600)
    assert reporter.resolved == [("guardian", "guardian:service:mail")] and g.notifier.sent == []


def test_the_emergency_way_stays_direct(tmp_path):
    reporter = Reporter()
    g, check = guard(tmp_path, reporter)
    check.now = [Finding("notify:stuck", CRITICAL, "Notifications pile up", "x"),
                 Finding("service:notifications", CRITICAL, "no heartbeat", "x"),
                 Finding("service:mail", WARNING, "slow", "x")]
    sent = {s["title"]: s["via"] for s in g.run_once(NOW)}
    assert sent == {"Notifications pile up": "direct", "no heartbeat": "direct", "slow": "event"}
    assert g.notifier.sent == ["Guardian: Notifications pile up", "Guardian: no heartbeat"]
    assert [e.key for e in reporter.reported] == ["guardian:service:mail"]
    assert is_emergency("nats:down") and is_emergency("guard:failing") and not is_emergency("nats:degraded")
    assert "notify:" in EMERGENCY


def test_without_nats_or_when_the_log_fails_everything_goes_direct(tmp_path):
    g, check = guard(tmp_path, Reporter(), nats_ok=False)
    check.now = [Finding("service:mail", WARNING, "slow", "x")]
    assert [s["via"] for s in g.run_once(NOW)] == ["direct"]
    check.now = []
    assert [s["level"] for s in g.run_once(NOW + 60)] == ["resolved"]  # resolved the way it went

    failing = Reporter(fail=True)
    (tmp_path / "x").mkdir()
    g, check = guard(tmp_path / "x", failing)
    check.now = [Finding("service:mail", WARNING, "slow", "x")]
    assert [s["via"] for s in g.run_once(NOW)] == ["direct"] and g.notifier.sent == ["Guardian: slow"]


def test_without_a_reporter_as_before(tmp_path):
    g, check = guard(tmp_path, None)
    check.now = [Finding("service:mail", WARNING, "slow", "x")]
    assert [s["via"] for s in g.run_once(NOW)] == ["direct"]


def test_the_services_are_monitored_objects():
    from flaskspark.core.module import ServiceInfo
    from flaskspark.core.services.guardian.guard import service_objects

    found = service_objects([ServiceInfo("mail", "Mail", "x:main"), ServiceInfo("web", "Web", "x:main")])
    assert found == [{"key": "flaskspark-mail", "kind": "service", "name": "Mail"},
                     {"key": "flaskspark-web", "kind": "service", "name": "Web"}]


def test_settings_unchanged():
    assert settings(Config({}))["interval"] == 30
