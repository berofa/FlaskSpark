"""flaskspark-event beyond events: actions of an event, an entry of a key-value bucket (with a local copy for when NATS
is down), a request and answering requests with a command. The NATS parts run against a real nats-server."""
from __future__ import annotations

import asyncio
import json
import sys

import pytest

from flaskspark.core import bus, eventclient
from tests.core.test_nats_services import SERVER, _start

CLOSED = "nats://127.0.0.1:1"


def test_actions_on_the_command_line(monkeypatch, tmp_path):
    monkeypatch.setenv("NATS_URL", CLOSED)
    monkeypatch.setenv("EVENT_SPOOL_DIR", str(tmp_path))
    assert eventclient.main(["send", "--source", "homelab", "--type", "security.alarm", "--title", "Odd port",
                             "--severity", "critical", "--action", "security.shutdown=Shut down:auto",
                             "--action", "ack=Acknowledge"]) == 0
    [msg] = eventclient.Spool(tmp_path).messages()
    assert msg["actions"] == [{"name": "security.shutdown", "label": "Shut down", "auto": True},
                              {"name": "ack", "label": "Acknowledge", "auto": False}]


def test_without_nats_kv_answers_from_its_copy(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("NATS_URL", CLOSED)
    cache = tmp_path / "rules.json"
    assert eventclient.main(["kv", "event_actions", "homelab", "--cache", str(cache)]) == 1
    cache.write_text('{"rules": []}')
    assert eventclient.main(["kv", "event_actions", "homelab", "--cache", str(cache)]) == 0
    out = capsys.readouterr()
    assert out.out == '{"rules": []}' and "the copy of" in out.err
    assert eventclient.main(["request", "x.y", "{}", "--timeout", "0.5"]) == 1


def test_a_handler_answers(tmp_path):
    good = [sys.executable, "-c", "import json,sys; r=json.load(sys.stdin); print(json.dumps({'ok': True, 'got': r}))"]
    assert json.loads(asyncio.run(eventclient.answer_with(good, b'{"host": "web1"}'))) == {
        "ok": True, "got": {"host": "web1"}}
    silent = [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(2)"]
    assert json.loads(asyncio.run(eventclient.answer_with(silent, b"{}"))) == {
        "ok": False, "error": "the handler gave no answer: boom"}
    slow = [sys.executable, "-c", "import time; time.sleep(5)"]
    assert "longer than" in json.loads(asyncio.run(eventclient.answer_with(slow, b"{}", timeout=0.3)))["error"]
    assert "did not start" in json.loads(asyncio.run(eventclient.answer_with(["/nonexistent"], b"{}")))["error"]


@pytest.fixture(scope="module")
def nats_url(tmp_path_factory):
    if SERVER is None:
        pytest.skip("no nats-server")
    process, url = _start(tmp_path_factory, jetstream=True)
    yield url
    process.terminate()
    process.wait(10)


def test_kv_request_and_serve_on_nats(nats_url, monkeypatch, tmp_path, capsys):
    env = {"NATS_URL": nats_url}
    monkeypatch.setenv("NATS_URL", nats_url)

    async def put():
        nc = await bus.connect("test", servers=[nats_url], max_reconnect_attempts=0)
        kv = await nc.jetstream().create_key_value(bucket="event_actions", history=1)
        await kv.put("homelab", b'{"rules": [1]}')
        await nc.close()

    asyncio.run(put())
    assert asyncio.run(eventclient.kv_get("event_actions", "homelab", environ=env)) == b'{"rules": [1]}'
    assert asyncio.run(eventclient.kv_get("event_actions", "none", environ=env)) is None
    cache = tmp_path / "copy.json"
    assert eventclient.main(["kv", "event_actions", "homelab", "--cache", str(cache)]) == 0
    assert cache.read_text() == '{"rules": [1]}' and capsys.readouterr().out == '{"rules": [1]}'
    assert eventclient.main(["kv", "event_actions", "none", "--cache", str(cache)]) == 3
    assert not cache.exists()

    handler = [sys.executable, "-c", "import json,sys; r=json.load(sys.stdin); print(json.dumps({'ok': True, **r}))"]

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(eventclient.serve("test.shutdown", handler, environ=env, stop=stop))
        await asyncio.sleep(0.3)
        answer = await eventclient.request("test.shutdown", b'{"host": "web1"}', timeout=10, environ=env)
        stop.set()
        await task
        return json.loads(answer)

    assert asyncio.run(main()) == {"ok": True, "host": "web1"}


def test_options_after_the_subject_do_not_become_the_command(monkeypatch):
    seen = {}

    async def serve(subject, cmd, queue="", timeout=60.0, environ=None, stop=None):
        seen.update(subject=subject, cmd=cmd, timeout=timeout)

    monkeypatch.setattr(eventclient, "serve", serve)
    assert eventclient.main(["serve", "a.b", "--timeout", "5", "--", "/bin/handler", "--flag"]) == 0
    assert seen == {"subject": "a.b", "cmd": ["/bin/handler", "--flag"], "timeout": 5.0}
    assert eventclient.main(["serve", "--timeout", "7", "a.b", "--", "/bin/handler"]) == 0
    assert seen == {"subject": "a.b", "cmd": ["/bin/handler"], "timeout": 7.0}
