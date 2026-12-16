"""The event stream from outside: the client (flaskspark.core.eventclient: messages, spool, command line, wrapping a
run), the event gateway (flaskspark.core.gateway: configuration, adapters with sample payloads, HTTP with tokens and
limits, the emergency path) and the intake of the notifications service (flaskspark.core.eventlog.intake). The parts
on NATS run against a real nats-server (skipped without one)."""
from __future__ import annotations

import asyncio
import io
import json
import time

import pytest

from flaskspark.core import bus, eventclient, i18n
from flaskspark.core.config import Config
from flaskspark.core.eventlog import intake as event_intake
from flaskspark.core.gateway import adapters
from flaskspark.core.gateway.config import ConfigError, GatewayConfig, SmtpAccount, Source
from flaskspark.core.gateway.fallback import CLAIM_TIMEOUT, EmergencySender, Fallback
from flaskspark.core.gateway.server import Gateway

from tests.core.test_nats_services import SERVER, _start

CLOSED = "nats://127.0.0.1:1"  # nothing listens there


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 60))


@pytest.fixture()
def spool(tmp_path):
    return eventclient.Spool(tmp_path / "spool")


# --- messages ---------------------------------------------------------------------------------------------------------
def test_a_message_is_validated_and_normalised():
    msg = eventclient.make("backup", "backup.failed", "Backup failed", severity="CRITICAL", key="backup:db",
                           details={"Size": 0}, links=[("Logs", "https://logs.example")])
    assert msg["severity"] == "critical" and msg["details"] == [["Size", "0"]]
    assert msg["links"] == [["Logs", "https://logs.example"]] and len(msg["id"]) == 32 and msg["v"] == 1
    assert eventclient.subject("backup") == "events.backup"
    assert eventclient.source_of("events.backup") == "backup"
    assert eventclient.source_of("events.a.b") is None and eventclient.source_of("ev.backup") is None
    resolved = eventclient.make("backup", "", "", key="backup:db", resolve=True)
    assert resolved["resolve"] and resolved["type"] == "resolved" and resolved["title"] == "backup:db"


@pytest.mark.parametrize("bad", [
    {"source": "a.b", "type": "t", "title": "x"},
    {"source": "", "type": "t", "title": "x"},
    {"source": "s", "type": "", "title": "x"},
    {"source": "s", "type": "t", "title": "x", "severity": "fatal"},
    {"source": "s", "type": "t", "title": "x", "resolve": True},
    {"source": "s", "type": "t", "title": "x", "id": "../etc"},
    {"source": "s", "type": "t", "title": "x", "details": "nope"},
    {"source": "s", "type": "t", "title": "x", "data": {"big": "x" * (eventclient.MESSAGE_MAX + 1)}},
    {"source": "s", "type": "t", "title": "x", "actions": [{"label": "no name"}]},
    "not an object",
])
def test_invalid_messages_are_refused(bad):
    with pytest.raises(eventclient.InvalidEvent):
        eventclient.validate(bad)


# --- the client without NATS: spool, gateway --------------------------------------------------------------------------
def test_without_nats_an_event_is_spooled_oldest_first(spool):
    env = {"NATS_URL": CLOSED}
    first = eventclient.make("backup", "backup.failed", "First", ts=1000.0)
    second = eventclient.make("backup", "backup.failed", "Second", ts=2000.0)
    assert run(eventclient.send_async(second, spool, env, timeout=0.5)) == "spooled"
    assert run(eventclient.send_async(first, spool, env, timeout=0.5)) == "spooled"
    assert [m["title"] for m in spool.messages()] == ["First", "Second"] and len(spool) == 2


def test_without_nats_the_gateway_takes_it(spool, monkeypatch):
    posted = []
    monkeypatch.setattr(eventclient, "post_to_gateway", lambda msg, url, token: posted.append((msg, url, token)) or True)
    env = {"NATS_URL": CLOSED, "EVENT_GATEWAY_URL": "https://gateway.example", "EVENT_GATEWAY_TOKEN": "t"}
    msg = eventclient.make("backup", "backup.failed", "Failed")
    assert run(eventclient.send_async(msg, spool, env, timeout=0.5)) == "gateway"
    assert posted[0][1:] == ("https://gateway.example", "t") and len(spool) == 0


def test_the_spool_location(monkeypatch, tmp_path):
    assert eventclient.spool_dir({"EVENT_SPOOL_DIR": str(tmp_path)}) == tmp_path
    assert eventclient.spool_dir({"STATE_DIRECTORY": f"{tmp_path}:/other"}) == tmp_path / "spool"
    assert eventclient.nats_options({"NATS_URL": "nats://a:1, nats://b:2", "NATS_EVENTS_USER": "u",
                                     "NATS_EVENTS_PASSWORD": "p"}) == {
        "servers": ["nats://a:1", "nats://b:2"], "user": "u", "password": "p"}


# --- wrapping a run, the command line ---------------------------------------------------------------------------------
def test_a_failed_run_is_a_problem_and_a_good_one_resolves_it():
    out = io.StringIO()
    failed = eventclient.run_command(["sh", "-c", "echo one; echo two; exit 3"], echo=out)
    assert failed["exit_code"] == 3 and failed["output"] == "one\ntwo" and out.getvalue() == "one\ntwo\n"
    msg = eventclient.run_event("backup", "backup.run", failed, name="Nightly backup", key="backup:nightly")
    assert msg["severity"] == "critical" and msg["key"] == "backup:nightly" and not msg["resolve"]
    assert msg["title"] == "%(name)s failed" and msg["params"]["name"] == "Nightly backup"
    assert msg["params"]["code"] == 3 and ["Output", "one\ntwo"] in msg["details"]
    assert msg["data"]["exit_code"] == 3 and msg["data"]["duration"] >= 0
    good = eventclient.run_command(["true"], echo=io.StringIO())
    resolved = eventclient.run_event("backup", "backup.run", good, key="backup:nightly")
    assert resolved["resolve"] and resolved["key"] == "backup:nightly" and resolved["params"]["name"] == "true"
    assert eventclient.run_event("backup", "backup.run", good)["severity"] == "log"
    assert eventclient.run_event("backup", "backup.run", good, success_severity="none") is None
    missing = eventclient.run_command(["/nonexistent/command"], echo=io.StringIO())
    assert missing["exit_code"] == 127


def test_a_good_run_with_a_key_is_a_run_too():
    """The jobs (flaskspark.core.eventlog.jobs) count the runs: a good run resolves the problem and is reported."""
    good = eventclient.run_command(["true"], echo=io.StringIO())
    msgs = eventclient.run_events("backup", "job.run", good, key="backup:nightly", subject="backup")
    assert [(m["resolve"], m["key"], m["severity"]) for m in msgs] == [(True, "backup:nightly", "info"),
                                                                       (False, None, "log")]
    assert msgs[1]["subject"] == "backup" and msgs[1]["data"]["duration"] >= 0
    assert len(eventclient.run_events("backup", "job.run", good, key="k", success_severity="none")) == 1
    failed = eventclient.run_command(["false"], echo=io.StringIO())
    assert [m["severity"] for m in eventclient.run_events("backup", "job.run", failed, key="k")] == ["critical"]


def test_run_texts_are_translated_where_they_are_shown():
    from flaskspark.core.eventlog import Event, render

    i18n.set_directories([i18n.core_locales()])
    try:
        result = {"command": "backup", "exit_code": 2, "started": time.time(), "ended": time.time(), "duration": 75,
                  "output": ""}
        msg = eventclient.run_event("backup", "backup.run", result, name="Backup")
        event = Event(**{k: msg[k] for k in ("source", "type", "title", "severity", "summary", "params", "details")})
        shown = render.render(event, "text", locale="de")
        assert shown.title == "Backup: Backup fehlgeschlagen"
        assert "Exit-Code 2 nach 1 min 15 s." in shown.text and "Befehl: backup" in shown.text
    finally:
        i18n.reset()


def test_the_command_line_spools_and_returns_the_exit_code(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("NATS_URL", CLOSED)
    monkeypatch.setenv("EVENT_SPOOL_DIR", str(tmp_path))
    monkeypatch.delenv("EVENT_GATEWAY_URL", raising=False)
    assert eventclient.main(["send", "--source", "backup", "--type", "backup.failed", "--severity", "critical",
                             "--title", "Backup failed", "--key", "backup:db", "--detail", "Size=0 B",
                             "--data", '{"run": 7}']) == 0
    assert capsys.readouterr().out.strip() == "spooled"
    assert eventclient.main(["run", "--source", "backup", "--type", "backup.run", "--key", "backup:db", "--",
                             "sh", "-c", "exit 4"]) == 4
    assert eventclient.main(["send", "--source", "bad.source", "--type", "t", "--title", "x"]) == 2
    assert eventclient.main(["spool"]) == 0
    listed = capsys.readouterr().out
    assert "Backup failed" in listed and "%(name)s failed" in listed
    sent = eventclient.Spool(tmp_path).messages()
    assert sent[0]["details"] == [["Size", "0 B"]] and sent[0]["data"] == {"run": 7}
    assert eventclient.main(["flush"]) == 1  # NATS not reachable


# --- adapters -----------------------------------------------------------------------------------------------------------
ALERTMANAGER = {
    "version": "4", "groupKey": "{}:{alertname=\"HostDown\"}", "status": "firing", "receiver": "events",
    "groupLabels": {"alertname": "HostDown"}, "commonLabels": {"alertname": "HostDown", "severity": "critical"},
    "commonAnnotations": {}, "externalURL": "http://alertmanager.example:9093",
    "alerts": [
        {"status": "firing", "labels": {"alertname": "HostDown", "severity": "critical", "instance": "web-1:9100",
                                        "job": "node"},
         "annotations": {"summary": "Host web-1 is down", "description": "No scrape for 5 minutes."},
         "startsAt": "2026-12-01T10:00:00.123456789Z", "endsAt": "0001-01-01T00:00:00Z",
         "generatorURL": "http://prometheus.example/graph?g0.expr=up", "fingerprint": "a1b2c3d4e5f60718"},
        {"status": "resolved", "labels": {"alertname": "DiskFull", "severity": "warning", "instance": "db-1"},
         "annotations": {}, "startsAt": "2026-12-01T09:00:00Z", "endsAt": "2026-12-01T09:30:00Z",
         "generatorURL": "", "fingerprint": "ffeeddccbbaa0099"},
    ],
}

PROXMOX = {"title": "vzdump backup status (pve1.example): backup failed",
           "message": "Details\n=======\nVMID  Name  Status\n100   web   err", "severity": "error",
           "timestamp": 1765000000, "fields": {"type": "vzdump", "hostname": "pve1", "job-id": "backup-daily"}}

KOMODO = {"id": "6750", "ts": 1765000000000, "resolved": False, "level": "CRITICAL",
          "target": {"type": "Server", "id": "66aa"},
          "data": {"type": "ServerUnreachable",
                   "data": {"id": "66aa", "name": "node-2", "region": None, "err": {"error": "timeout", "trace": []}}},
          "resolved_ts": None}


def test_alertmanager_alerts_become_events_by_fingerprint():
    firing, resolved = adapters.alertmanager(ALERTMANAGER, "alertmanager")
    assert firing["key"] == "a1b2c3d4e5f60718" and firing["severity"] == "critical" and not firing["resolve"]
    assert firing["title"] == "Host web-1 is down" and firing["summary"] == "No scrape for 5 minutes."
    assert firing["type"] == "HostDown" and firing["subject"] == "web-1:9100"
    assert firing["details"] == [["job", "node"]]  # instance = the subject: not repeated
    assert firing["links"] == []  # Prometheus and Alertmanager are internal: no links in the message
    assert firing["ts"] == pytest.approx(1796119200.123456)
    assert resolved["resolve"] and resolved["key"] == "ffeeddccbbaa0099" and resolved["severity"] == "warning"
    assert resolved["title"] == "DiskFull" and resolved["ts"] == pytest.approx(1796117400.0)
    assert [eventclient.validate({**m, "source": "alertmanager"})["key"] for m in (firing, resolved)]
    with pytest.raises(eventclient.InvalidEvent):
        adapters.alertmanager({"status": "firing"}, "alertmanager")


def test_alertmanager_severity_and_missing_fingerprint():
    body = {"alerts": [{"status": "firing", "labels": {"alertname": "X", "severity": "page"}}]}
    alert = adapters.alertmanager(body, "am")[0]
    assert alert["severity"] == "critical" and len(alert["key"]) == 16 and alert["ts"] is None
    assert adapters.alert_severity({}) == "warning" and adapters.alert_severity({"severity": "info"}) == "info"


def test_proxmox_notifications_with_the_readme_template():
    msg = adapters.proxmox(PROXMOX, "proxmox")[0]
    assert msg["severity"] == "critical" and msg["type"] == "vzdump" and msg["subject"] == "pve1"
    assert msg["summary"].startswith("Details") and msg["details"] == [["job-id", "backup-daily"]]
    assert msg["ts"] == 1765000000 and "key" not in msg
    assert adapters.proxmox({"title": "t", "severity": "notice"}, "p")[0]["severity"] == "info"
    with pytest.raises(eventclient.InvalidEvent):
        adapters.proxmox({"fields": {}}, "proxmox")


def test_komodo_alerts_open_and_resolve_by_target_and_type():
    msg = adapters.komodo(KOMODO, "komodo")[0]
    assert msg["severity"] == "critical" and msg["title"] == "Server unreachable" and msg["subject"] == "node-2"
    assert msg["key"] == "Server:66aa:ServerUnreachable" and not msg["resolve"] and msg["ts"] == 1765000000
    assert msg["details"] == [["err", '{"error": "timeout", "trace": []}']]
    done = adapters.komodo({**KOMODO, "resolved": True, "level": "OK", "resolved_ts": 1765000600000}, "komodo")[0]
    assert done["resolve"] and done["key"] == msg["key"] and done["ts"] == 1765000600
    assert adapters.komodo({**KOMODO, "level": "WARNING"}, "komodo")[0]["severity"] == "warning"
    assert adapters.words("ServerCpu") == "Server cpu" and adapters.words("AwsBuilderTerminationFailed") == \
        "Aws builder termination failed"
    with pytest.raises(eventclient.InvalidEvent):
        adapters.komodo({"data": {}}, "komodo")


def test_generic_takes_one_or_a_list():
    one = {"type": "door.open", "title": "Door open"}
    assert adapters.generic(one, "ha") == [one] and len(adapters.generic([one, one], "ha")) == 2
    with pytest.raises(eventclient.InvalidEvent):
        adapters.generic([], "ha")
    with pytest.raises(ValueError):
        adapters.get("nope")


# --- configuration ------------------------------------------------------------------------------------------------------
def test_the_configuration_from_the_environment(tmp_path):
    tokens = tmp_path / "tokens"
    tokens.write_text("# source token adapter\nhome-assistant secret3\nmon secret4 alertmanager\n")
    cfg = GatewayConfig.from_env({
        "EVENT_GATEWAY_TOKEN_ALERTMANAGER": "secret1", "EVENT_GATEWAY_TOKEN_PVE": "secret2",
        "EVENT_GATEWAY_ADAPTER_PVE": "proxmox", "EVENT_GATEWAY_TOKENS_FILE": str(tokens),
        "EVENT_GATEWAY_PORT": "9000", "EVENT_GATEWAY_FALLBACK_AFTER": "60", "EVENT_GATEWAY_NTFY_URL": "https://n",
        "EVENT_GATEWAY_NTFY_TOPIC": "alarm", "EVENT_GATEWAY_SMTP_HOST": "smtp.example",
        "EVENT_GATEWAY_SMTP_SECURITY": "starttls", "EVENT_GATEWAY_SMTP_USER": "gw@example",
        "EVENT_GATEWAY_SMTP_PASSWORD": "pw", "EVENT_GATEWAY_MAIL_TO": "ops@example",
        "STATE_DIRECTORY": str(tmp_path)})
    assert {s.name: s.adapter for s in cfg.sources.values()} == {
        "alertmanager": "alertmanager", "pve": "proxmox", "home-assistant": "generic", "mon": "alertmanager"}
    assert cfg.port == 9000 and cfg.fallback_after == 60 and cfg.ntfy and cfg.mail and cfg.fallback
    assert cfg.smtp.port == 587 and cfg.smtp.settings == {"host": "smtp.example", "port": 587,
                                                           "security": "starttls", "from": "gw@example"}
    assert cfg.spool_dir == tmp_path / "spool" and cfg.stream == "EVENTS" and cfg.consumer == "notifications"
    assert not GatewayConfig.from_env({}).fallback
    with pytest.raises(ConfigError):
        GatewayConfig.from_env({"EVENT_GATEWAY_PORT": "x"})
    with pytest.raises(ConfigError):
        GatewayConfig.from_env({"EVENT_GATEWAY_SMTP_HOST": "h", "EVENT_GATEWAY_SMTP_SECURITY": "tls"})
    with pytest.raises(ValueError):
        GatewayConfig.from_env({"EVENT_GATEWAY_TOKEN_X": "t", "EVENT_GATEWAY_ADAPTER_X": "nope"})


# --- HTTP ---------------------------------------------------------------------------------------------------------------
def gateway_config(tmp_path, **kw) -> GatewayConfig:
    return GatewayConfig(sources={"alertmanager": Source("alertmanager", "tok-am", "alertmanager"),
                                  "home": Source("home", "tok-home", "generic")},
                         spool_dir=tmp_path / "spool", max_body=4096, **kw)


async def http(gateway: Gateway, calls):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(gateway.app())) as client:
        return [await call(client) for call in calls]


def test_tokens_limits_and_health_without_nats(tmp_path):
    gateway = Gateway(gateway_config(tmp_path))
    event = {"type": "door.open", "title": "Door open", "source": "someone-else"}

    async def post(client, path, body=event, **kw):
        r = await client.post(path, data=body if isinstance(body, (bytes, str)) else json.dumps(body), **kw)
        return r.status, await r.json()

    results = run(http(gateway, [
        lambda c: post(c, "/events/home"),
        lambda c: post(c, "/events/home", headers={"Authorization": "Bearer wrong"}),
        lambda c: post(c, "/events/nobody", headers={"Authorization": "Bearer tok-home"}),
        lambda c: post(c, "/events/home", headers={"Authorization": "Bearer tok-am"}),
        lambda c: post(c, "/events/home", headers={"Authorization": "Bearer tok-home"}),
        lambda c: post(c, "/events/home/tok-home"),
        lambda c: post(c, "/events/home?token=tok-home"),
        lambda c: post(c, "/events/home/tok-home", body=b"{not json"),
        lambda c: post(c, "/events/home/tok-home", body={"type": "x"}),
        lambda c: post(c, "/events/home/tok-home", body="x" * 5000),
        lambda c: post(c, "/events/alertmanager", body=ALERTMANAGER, headers={"Authorization": "Bearer tok-am"}),
        lambda c: c.get("/health"),
    ]))
    assert [r[0] for r in results[:4]] == [401, 401, 401, 401]
    assert results[0][1] == results[2][1] == {"error": "unauthorized"}
    assert [r[0] for r in results[4:7]] == [202, 202, 202]
    assert results[4][1]["accepted"] == 1 and results[4][1]["spooled"] == 1
    assert [r[0] for r in results[7:10]] == [400, 400, 413]
    assert results[10][0] == 202 and results[10][1]["accepted"] == 2
    health = results[11]
    assert health.status == 503
    kept = gateway.spool.messages()
    assert len(kept) == 5 and {m["source"] for m in kept} == {"home", "alertmanager"}  # the token's source
    assert gateway.stats["refused"] == 4 and gateway.stats["invalid"] == 2


def test_health_says_what_the_gateway_knows(tmp_path):
    gateway = Gateway(gateway_config(tmp_path))
    state = gateway.state()
    assert state == {"ok": False, "nats": False, "spool": 0, "sources": 2, "accepted": 0, "spooled": 0,
                     "refused": 0, "invalid": 0, "fallback": None}


# --- the emergency sender -----------------------------------------------------------------------------------------------
class Channel:
    def __init__(self, fail=False):
        self.entries, self.fail = [], fail

    def deliver(self, entry, title=None):
        if self.fail:
            raise RuntimeError("down")
        self.entries.append(entry)


def critical(**kw) -> dict:
    return eventclient.make(**{"source": "alertmanager", "type_": "HostDown", "title": "Host web-1 is down",
                               "severity": "critical", "key": "fp1", "subject": "web-1",
                               "summary": "No scrape for 5 minutes.", **kw})


def sender(tmp_path, healthy=True, ntfy_fail=False, mail_fail=False, language="en"):
    cfg = GatewayConfig(ntfy_url="https://ntfy.example", ntfy_topic="alarm", smtp=SmtpAccount("smtp.example"),
                        mail_to="ops@example", language=language, spool_dir=tmp_path)
    ntfy, mail = Channel(ntfy_fail), Channel(mail_fail)
    return EmergencySender(cfg, ntfy=ntfy, mail=mail, healthy=lambda: healthy), ntfy, mail


def test_alertmanager_details_leave_out_labels_that_repeat_the_subject():
    body = {"status": "firing", "alerts": [{"status": "firing", "fingerprint": "f1", "labels": {
        "alertname": "WebsiteDown", "severity": "warning", "instance": "https://n8n.example.org",
        "target": "https://n8n.example.org/", "object": "n8n.example.org", "job": "blackbox_http", "kind": "website"},
        "annotations": {"summary": "https://n8n.example.org not reachable"}}]}
    [event] = adapters.alertmanager(body, "alertmanager")
    assert event["details"] == [["job", "blackbox_http"], ["kind", "website"]] and event["links"] == []


def test_the_emergency_path_prefers_a_healthy_ntfy_then_mail(tmp_path):
    s, ntfy, mail = sender(tmp_path)
    assert s.send(critical(), 400) == "ntfy" and not mail.entries
    entry = ntfy.entries[0]
    assert entry["title"] == "Alertmanager: Host web-1 is down" and entry["priority"] == 5
    assert "sos" in entry["tags"] and entry["message"].startswith("No scrape for 5 minutes.")
    assert entry["message"].endswith("has not processed this event for 7 minutes.")
    s, ntfy, mail = sender(tmp_path, healthy=False)
    assert s.send(critical(), 400) == "mail" and not ntfy.entries and mail.entries
    s, ntfy, mail = sender(tmp_path, ntfy_fail=True)
    assert s.send(critical(), 400) == "mail"
    s, ntfy, mail = sender(tmp_path, ntfy_fail=True, mail_fail=True)
    assert s.send(critical(), 400) is None


def test_the_emergency_message_in_german(tmp_path):
    i18n.set_directories([i18n.core_locales()])
    try:
        s, ntfy, _mail = sender(tmp_path, language="de")
        s.send(critical(), 61)
        assert ntfy.entries[0]["message"].endswith(
            "Vom Event-Gateway gesendet: Die Anwendung hat dieses Ereignis seit 1 Minuten nicht verarbeitet.")
    finally:
        i18n.reset()


def test_ntfy_health_endpoint(tmp_path, monkeypatch):
    import httpx

    cfg = GatewayConfig(ntfy_url="https://ntfy.example/", ntfy_topic="alarm", spool_dir=tmp_path)
    calls = []

    def get(url, timeout):
        calls.append(url)
        return httpx.Response(200, json={"healthy": answers.pop(0)}, request=httpx.Request("GET", url))

    answers = [True, False]
    monkeypatch.setattr(httpx, "get", get)
    s = EmergencySender(cfg)
    assert s.ntfy_healthy() and not s.ntfy_healthy() and calls[0] == "https://ntfy.example/v1/health"
    monkeypatch.setattr(httpx, "get", lambda url, timeout: (_ for _ in ()).throw(httpx.ConnectError("no")))
    assert not s.ntfy_healthy()


# --- the intake without NATS ----------------------------------------------------------------------------------------------
def test_the_intake_takes_the_source_from_the_subject_and_maps_the_area():
    intake = event_intake.Intake(None, opts={"sources": {"alertmanager": {"area": "ops"},
                                                         "home": {"auto_actions": True}}})
    body = json.dumps({**critical(actions=[{"name": "host.restart", "label": "Restart", "auto": True}]),
                       "source": "home", "area": "secret", "user_id": 1, "ts": time.time() + 3600}).encode()
    msg = intake.message_of("events.alertmanager", body)
    event = intake.to_event(msg, {"ts": 1.0, "via": "ntfy"})
    assert event.source == "alertmanager" and event.area == "ops" and event.user_id is None
    assert event.actions[0].auto is False and event.data["fallback"] == {"ts": 1.0, "via": "ntfy"}
    assert event.ts <= time.time() and event.id == msg["id"] and event.key == "fp1"
    home = intake.to_event(intake.message_of("events.home", body))
    assert home.area is None and home.actions[0].auto is True and "fallback" not in home.data
    with pytest.raises(eventclient.InvalidEvent):
        intake.message_of("job.notify.p1", body)
    with pytest.raises(eventclient.InvalidEvent):
        intake.message_of("events.home", b"[1]")
    assert not event_intake.enabled(Config({})) and event_intake.enabled(
        Config({"notifications": {"intake": {"enabled": True}}}))


# --- on NATS ------------------------------------------------------------------------------------------------------------
needs_nats = pytest.mark.skipif(SERVER is None, reason="no nats-server")


@pytest.fixture(scope="module")
def nats_url(tmp_path_factory):
    if SERVER is None:
        pytest.skip("no nats-server")
    process, url = _start(tmp_path_factory, jetstream=True)
    yield url
    process.terminate()
    process.wait(10)


@pytest.fixture()
def stream(nats_url):
    """An empty stream EVENTS, no consumer, no buckets."""
    async def reset():
        nc = await bus.connect("test", servers=[nats_url], max_reconnect_attempts=0)
        js = nc.jetstream()
        for name in ("EVENTS",):
            try:
                await js.delete_stream(name)
            except Exception:  # noqa: BLE001
                pass
        for bucket in (eventclient.DONE_BUCKET, eventclient.FALLBACK_BUCKET):
            try:
                await js.delete_key_value(bucket)
            except Exception:  # noqa: BLE001
                pass
        await eventclient.ensure_stream(js)
        await nc.close()
    run(reset())
    return nats_url


async def stream_messages(url: str) -> list[dict]:
    nc = await bus.connect("test", servers=[url], max_reconnect_attempts=0)
    js = nc.jetstream()
    info = await js.stream_info("EVENTS")
    out = []
    for seq in range(info.state.first_seq, info.state.last_seq + 1):
        try:
            out.append(json.loads((await js.get_msg("EVENTS", seq)).data))
        except Exception:  # noqa: BLE001
            pass
    await nc.close()
    return out


@needs_nats
def test_the_client_publishes_and_flushes_its_spool(stream, spool):
    waiting = eventclient.make("backup", "backup.failed", "Waited", ts=1000.0)
    assert run(eventclient.send_async(waiting, spool, {"NATS_URL": CLOSED}, timeout=0.5)) == "spooled"
    msg = eventclient.make("backup", "backup.failed", "Now")
    assert run(eventclient.send_async(msg, spool, {"NATS_URL": stream})) == "nats"
    assert run(eventclient.send_async(msg, spool, {"NATS_URL": stream})) == "nats"  # again: kept once
    assert [m["title"] for m in run(stream_messages(stream))] == ["Waited", "Now"] and len(spool) == 0


@needs_nats
def test_the_gateway_writes_into_the_stream_and_flushes_its_spool(stream, tmp_path):
    gateway = Gateway(gateway_config(tmp_path))
    gateway.spool.add(eventclient.make("home", "door.open", "Before"))

    async def main():
        gateway.nc = await bus.connect("test", servers=[stream], max_reconnect_attempts=0)
        try:
            assert await gateway.flush() == 1
            r = await http(gateway, [lambda c: c.post("/events/home/tok-home",
                                                      json={"type": "door.open", "title": "After"})])
            assert r[0].status == 202
            assert gateway.state()["ok"] and gateway.state()["nats"]
        finally:
            await gateway.nc.close()
    run(main())
    found = run(stream_messages(stream))
    assert [m["title"] for m in found] == ["Before", "After"] and found[1]["source"] == "home"


class Recorder:
    def __init__(self, fail: int = 0):
        self.reported, self.resolved, self.fail = [], [], fail

    def report(self, event):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("database busy")
        self.reported.append(event)

    def resolve(self, source, key, summary=None, params=None):
        self.resolved.append((source, key, summary))


async def publish_raw(nc, subject: str, body: bytes):
    await nc.jetstream().publish(subject, body)


@needs_nats
def test_the_intake_reports_resolves_drops_and_never_twice(stream):
    recorder = Recorder(fail=1)

    async def main():
        nc = await bus.connect("test", servers=[stream], max_reconnect_attempts=0)
        intake = event_intake.Intake(nc, opts={"sources": {"alertmanager": {"area": "ops"}}}, notifier=recorder)
        try:
            await intake.start()
            js = nc.jetstream()
            kv = await js.create_key_value(bucket=eventclient.FALLBACK_BUCKET)
            first = critical()
            await kv.put(first["id"], bus.dumps({"state": "sent", "via": "mail", "ts": 5.0}))
            await eventclient.publish(nc, first)
            await eventclient.publish(nc, critical(key="fp2", resolve=True, summary="Back"))
            await publish_raw(nc, "events.alertmanager", b"not json")
            # the same event again under another message id: a redelivery after a crash
            await publish_raw(nc, "events.alertmanager", eventclient.dumps(first))
            results = []
            for _ in range(20):
                for msg in await intake.sub.fetch(10, timeout=1):
                    results.append(await intake.handle(msg))
                if len(results) >= 4:
                    break
            # the first failed, so its copy is processed (it carries the fallback note)
            assert results == ["failed", "processed", "invalid", "processed"]
            assert recorder.resolved == [("alertmanager", "fp2", "Back")] and len(recorder.reported) == 1
            # the failed one comes again after its pause (5 s): processed already, so not again
            for _ in range(20):
                msgs = []
                try:
                    msgs = await intake.sub.fetch(10, timeout=1)
                except Exception:  # noqa: BLE001 - nothing yet
                    pass
                for msg in msgs:
                    results.append(await intake.handle(msg))
                if len(results) >= 5:
                    break
            assert results[4] == "duplicate" and len(recorder.reported) == 1
            event = recorder.reported[0]
            assert event.area == "ops" and event.data["fallback"] == {"ts": 5.0, "via": "mail"}
            assert intake.stats == {"processed": 2, "duplicates": 1, "invalid": 1, "failed": 1}
            # once more, as JetStream would after a crash between processing and ack: not processed again
            await publish_raw(nc, "events.alertmanager", eventclient.dumps(first))
            msg = (await intake.sub.fetch(1, timeout=2))[0]
            assert await intake.handle(msg) == "duplicate" and len(recorder.reported) == 1
            await nc.flush()
            info = await js.consumer_info("EVENTS", "notifications")
            assert info.num_ack_pending == 0 and info.num_pending == 0
            assert intake.details()["intake"]["ready"]
        finally:
            intake.stop()
            await nc.close()
    run(main())


@needs_nats
def test_the_intake_stores_through_the_notifier(stream, app, monkeypatch):
    """The real Notifier: the event lands in the event log of the demo application with the area of its source."""
    from flaskspark.core import db, eventlog
    from flaskspark.core.models import EventRow

    monkeypatch.setenv("APP_SECRET_KEY", "a key for the tests")
    cfg = Config({"notifications": {"intake": {"enabled": True, "sources": {"alertmanager": {"area": "demo"}}}}})

    async def main():
        nc = await bus.connect("test", servers=[stream], max_reconnect_attempts=0)
        intake = event_intake.Intake(nc, cfg)
        try:
            await intake.start()
            msg = critical()
            await eventclient.publish(nc, msg)
            fetched = await intake.sub.fetch(1, timeout=2)
            assert await intake.handle(fetched[0]) == "processed"
            return msg
        finally:
            await nc.close()
    eventlog.store._last_prune = time.time()
    msg = run(main())
    try:
        stored = eventlog.get(msg["id"])
        assert stored.source == "alertmanager" and stored.area == "demo" and stored.severity == "critical"
        assert stored.status == "open" and stored.key == "fp1"
    finally:
        with db.for_module(db.CORE).session() as s:
            s.execute(db.delete(EventRow).where(EventRow.id == msg["id"]))


class FakeSender:
    def __init__(self, answers=None):
        self.sent, self.answers = [], list(answers or [])

    def send(self, msg, waited):
        via = self.answers.pop(0) if self.answers else "ntfy"
        if via:
            self.sent.append(msg["title"])
        return via


@needs_nats
def test_the_emergency_path_sends_critical_events_once_across_gateways(stream, tmp_path):
    cfg = GatewayConfig(spool_dir=tmp_path, fallback_after=300, ntfy_url="https://n", ntfy_topic="t")
    later = lambda: time.time() + 600  # noqa: E731 - the gateways look ten minutes later

    async def main():
        nc = await bus.connect("test", servers=[stream], max_reconnect_attempts=0)
        js = nc.jetstream()
        try:
            for msg in (critical(title="Down"), critical(title="Info", severity="info"),
                        critical(title="Over", resolve=True), critical(title="Second")):
                await eventclient.publish(nc, msg)
            one, two = FakeSender(), FakeSender()
            a, b = Fallback(cfg, one, "a", now=later), Fallback(cfg, two, "b", now=later)
            assert await asyncio.gather(a.check(js), b.check(js)) in ([2, 0], [0, 2], [1, 1])
            assert sorted(one.sent + two.sent) == ["Down", "Second"]
            assert a.state["consumer"] is False
            # a third gateway that starts later sends nothing again
            three = FakeSender()
            assert await Fallback(cfg, three, "c", now=later).check(js) == 0 and not three.sent
            # nothing waits too long yet: nothing to do
            assert await Fallback(cfg, FakeSender(), "d").check(js) == 0
            kv = await js.key_value(eventclient.FALLBACK_BUCKET)
            keys = await kv.keys()
            assert len(keys) == 2
            assert {bus.loads((await kv.get(k)).value)["state"] for k in keys} == {"sent"}
        finally:
            await nc.close()
    run(main())


@needs_nats
def test_the_emergency_path_skips_what_the_application_took_and_retries_failures(stream, tmp_path):
    cfg = GatewayConfig(spool_dir=tmp_path, fallback_after=300, ntfy_url="https://n", ntfy_topic="t")
    later = lambda: time.time() + 600  # noqa: E731

    async def main():
        nc = await bus.connect("test", servers=[stream], max_reconnect_attempts=0)
        js = nc.jetstream()
        recorder = Recorder()
        intake = event_intake.Intake(nc, opts={}, notifier=recorder)
        try:
            await intake.start()
            taken = critical(title="Taken")
            await eventclient.publish(nc, taken)
            assert await intake.handle((await intake.sub.fetch(1, timeout=2))[0]) == "processed"
            await eventclient.publish(nc, critical(title="Stuck"))
            failing = FakeSender([None])  # neither ntfy nor mail: the claim is given back
            gateway = Fallback(cfg, failing, "a", now=later)
            assert await gateway.check(js) == 0 and gateway.state["failed"] == 1
            assert gateway.state["consumer"] is True and gateway.state["waiting"] == 1
            sender = FakeSender()
            gateway.sender = sender
            assert await gateway.check(js) == 1 and sender.sent == ["Stuck"]
            # a claim left by a gateway that died while sending is taken over after CLAIM_TIMEOUT
            kv = await js.key_value(eventclient.FALLBACK_BUCKET)
            orphan = critical(title="Orphan")
            await kv.create(orphan["id"], bus.dumps({"state": "sending", "ts": later(), "by": "gone"}))
            await eventclient.publish(nc, orphan)
            assert await Fallback(cfg, FakeSender(), "b", now=later).check(js) == 0
            much_later = lambda: time.time() + 600 + CLAIM_TIMEOUT + 1  # noqa: E731
            rescuer = FakeSender()
            assert await Fallback(cfg, rescuer, "c", now=much_later).check(js) == 1 and rescuer.sent == ["Orphan"]
        finally:
            intake.stop()
            await nc.close()
    run(main())


@needs_nats
def test_the_notifications_service_runs_the_intake(stream):
    from flaskspark.core.services.notifications.service import NotificationsService

    recorder = Recorder()

    async def main():
        nc = await bus.connect("test", servers=[stream], max_reconnect_attempts=0)
        intake = event_intake.Intake(nc, opts={}, notifier=recorder)
        service = NotificationsService(nc, channels=[], intake=intake)
        try:
            await service.start()
            await eventclient.publish(nc, critical(title="Through the service"))
            for _ in range(50):
                if recorder.reported:
                    break
                await asyncio.sleep(0.1)
            assert [e.title for e in recorder.reported] == ["Through the service"]
            assert service.details()["intake"]["processed"] == 1 and service.details()["intake"]["ready"]
        finally:
            await service.stop()
            await nc.close()
    run(main())


def test_the_gateway_command_checks_its_configuration(monkeypatch, capsys, tmp_path):
    from flaskspark.core.gateway import server

    monkeypatch.setenv("EVENT_GATEWAY_TOKEN_KOMODO", "secret")
    monkeypatch.setenv("EVENT_GATEWAY_SPOOL_DIR", str(tmp_path))
    try:
        assert server.main(["--check"]) == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown["sources"] == {"komodo": "komodo"} and shown["port"] == 8190 and not shown["ntfy"]
        assert "secret" not in json.dumps(shown)
        monkeypatch.setenv("EVENT_GATEWAY_PORT", "nope")
        assert server.main(["--check"]) == 2
    finally:
        bus.ENV_FILE = None
        i18n.reset()


def test_the_same_webhook_gives_the_same_ids_so_several_gateways_store_it_once():
    """A source may post to every gateway: JetStream keeps a message id once (duplicate window), so the adapters
    derive the id from the content, and a change (resolved, another start) gives a new one."""
    first = [m["id"] for m in adapters.alertmanager(ALERTMANAGER, "alertmanager")]
    again = [m["id"] for m in adapters.alertmanager(json.loads(json.dumps(ALERTMANAGER)), "alertmanager")]
    assert first == again and len(set(first)) == len(first) and all(first)
    assert adapters.alertmanager(ALERTMANAGER, "other")[0]["id"] != first[0]  # per source
    assert adapters.proxmox(PROXMOX, "proxmox")[0]["id"] == adapters.proxmox(dict(PROXMOX), "proxmox")[0]["id"]
    assert adapters.proxmox({**PROXMOX, "timestamp": 1}, "proxmox")[0]["id"] != adapters.proxmox(PROXMOX,
                                                                                                 "proxmox")[0]["id"]
    alert = {"ts": 1700000000000, "resolved": False, "level": "CRITICAL", "target": {"type": "Server", "id": "s1"},
             "data": {"type": "ServerUnreachable", "data": {"id": "s1", "name": "web"}}}
    opened = adapters.komodo(alert, "komodo")[0]["id"]
    assert opened == adapters.komodo(dict(alert), "komodo")[0]["id"]
    assert adapters.komodo({**alert, "resolved": True, "resolved_ts": 1700000100000}, "komodo")[0]["id"] != opened
