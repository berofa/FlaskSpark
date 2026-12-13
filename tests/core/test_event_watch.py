"""The watch off site (flaskspark.core.gateway.watch): an alarm once when heartbeats stop, reminders, one message when
they are back, its settings from the environment, and a run against a NATS server."""
from __future__ import annotations

import asyncio
import json

import pytest

from flaskspark.core.gateway.config import ConfigError
from flaskspark.core.gateway.watch import Watch, WatchConfig, WatchSender, run
from tests.core.test_nats_services import SERVER, _start

ENV = {"EVENT_WATCH_SERVICES": "notifications, guardian", "EVENT_WATCH_NTFY_URL": "https://ntfy.example.org",
       "EVENT_WATCH_NTFY_TOPIC": "alarm", "EVENT_WATCH_AFTER": "60", "EVENT_WATCH_REMIND_HOURS": "1",
       "EVENT_WATCH_NAME": "home"}


def test_settings_from_the_environment():
    cfg = WatchConfig.from_env(ENV)
    assert cfg.services == ("notifications", "guardian") and cfg.after == 60 and cfg.remind == 3600
    assert cfg.sender.ntfy_topic == "alarm" and cfg.name == "home"
    with pytest.raises(ConfigError):
        WatchConfig.from_env({k: v for k, v in ENV.items() if k != "EVENT_WATCH_SERVICES"})
    with pytest.raises(ConfigError):
        WatchConfig.from_env({k: v for k, v in ENV.items() if "NTFY" not in k})
    with pytest.raises(ConfigError):
        WatchConfig.from_env({**ENV, "EVENT_WATCH_AFTER": "soon"})


def test_an_alarm_once_reminders_and_back():
    watch = Watch(WatchConfig.from_env(ENV), started=1000.0)
    assert watch.check(1030.0) == []  # judges only after its own start + after
    watch.heard("notifications", 1050.0)
    watch.heard("guardian", 1050.0)
    watch.heard("unknown", 1050.0)
    assert watch.check(1100.0) == []
    watch.heard("guardian", 1100.0)
    [alarm] = watch.check(1115.0)  # notifications silent for 65 s
    assert (alarm["type"], alarm["severity"], alarm["params"]["services"]) == ("heartbeat.missing", "critical",
                                                                              "notifications")
    assert watch.check(1200.0) == []  # once (guardian is silent now too: the same alarm)
    [reminder] = watch.check(1115.0 + 3600)
    assert reminder["title"] == "Still no sign of life: %(name)s"
    assert reminder["params"]["services"] == "notifications, guardian"
    watch.heard("notifications", 5000.0)
    assert watch.check(5001.0) == []  # guardian still silent
    watch.heard("guardian", 5002.0)
    [back] = watch.check(5003.0)
    assert (back["type"], back["severity"]) == ("heartbeat.back", "info")
    assert watch.check(5004.0) == []


def test_a_service_never_heard_counts_as_silent():
    watch = Watch(WatchConfig.from_env(ENV), started=0.0)
    watch.heard("guardian", 59.0)
    [alarm] = watch.check(61.0)
    assert alarm["params"]["services"] == "notifications"


def test_the_message_says_it_comes_from_the_watch():
    sender = WatchSender(WatchConfig.from_env({**ENV, "EVENT_WATCH_LANGUAGE": "de"}).sender)
    watch = Watch(WatchConfig.from_env(ENV), started=0.0)
    [alarm] = watch.check(100.0)
    entry = sender.entry(alarm, "ntfy", 0.0)
    assert "Lebenszeichen" in entry["title"] and "Wächter ausser Haus" in entry["message"]
    assert "sos" in entry["tags"]


class Sent:
    def __init__(self):
        self.msgs = []

    def send(self, msg, waited):
        self.msgs.append(msg)
        return "ntfy"


def test_a_run_on_nats(tmp_path_factory, monkeypatch):
    if SERVER is None:
        pytest.skip("no nats-server")
    process, url = _start(tmp_path_factory, jetstream=False)
    monkeypatch.setenv("NATS_URL", url)
    try:
        cfg = WatchConfig.from_env({**ENV, "EVENT_WATCH_AFTER": "0.6", "EVENT_WATCH_CHECK": "0.1",
                                    "EVENT_WATCH_SERVICES": "notifications"})
        sent = Sent()

        async def scenario():
            import nats

            stop = asyncio.Event()
            task = asyncio.create_task(run(cfg, sender=sent, stop=stop))
            nc = await nats.connect(url)
            for _ in range(10):  # beats for a second: no alarm
                await nc.publish("ms.notifications.heartbeat", json.dumps({"service": "notifications"}).encode())
                await asyncio.sleep(0.1)
            assert sent.msgs == []
            await asyncio.sleep(1.0)  # silent: the alarm
            assert [m["type"] for m in sent.msgs] == ["heartbeat.missing"]
            await nc.publish("ms.notifications.heartbeat", b"{}")
            await nc.flush()
            await asyncio.sleep(0.3)
            assert [m["type"] for m in sent.msgs] == ["heartbeat.missing", "heartbeat.back"]
            stop.set()
            await task
            await nc.close()

        asyncio.run(scenario())
    finally:
        process.terminate()
        process.wait(10)
