"""The watch (flaskspark-event-watch): a small process on another host (off site) that expects the heartbeats of the
application's services and raises the alarm over its own ntfy or mail when they stop: everything at home is gone
(power, internet) or nobody delivers the notifications any more. No database, no config.yaml; configured from the
environment like the event gateway's emergency path.

It listens on the services' heartbeat subjects (ms.<service>.heartbeat, flaskspark.core.directory), typically on a
NATS of its own that the application's cluster reaches as a leaf node with an account that carries only these
subjects. When none of a watched service's heartbeats came for EVENT_WATCH_AFTER seconds it sends one alarm
(critical) naming every silent service, a reminder every EVENT_WATCH_REMIND_HOURS, and one message when all are back.
Right after its own start it waits EVENT_WATCH_AFTER before it judges (a service it never heard of counts as silent
then).

Environment:
    NATS_URL, NATS_EVENTS_USER, NATS_EVENTS_PASSWORD   its NATS (flaskspark.core.eventclient.nats_options)
    EVENT_WATCH_SERVICES       the services to watch, comma separated (e.g. notifications,guardian)
    EVENT_WATCH_AFTER          seconds without a heartbeat before the alarm (default 300)
    EVENT_WATCH_REMIND_HOURS   repeat a lasting alarm (default 6; 0: never)
    EVENT_WATCH_CHECK          seconds between checks (default 30)
    EVENT_WATCH_NAME           how the alarm names what is watched (default "home")
    EVENT_WATCH_LANGUAGE, EVENT_WATCH_NTFY_URL, EVENT_WATCH_NTFY_TOPIC, EVENT_WATCH_NTFY_TOKEN, EVENT_WATCH_SMTP_*,
    EVENT_WATCH_MAIL_TO        where the alarm goes: as the gateway's EVENT_GATEWAY_* (ntfy when healthy, else mail)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from dataclasses import dataclass, field

from .. import eventclient
from ..module import N_
from .config import PREFIX as GATEWAY_PREFIX
from .config import ConfigError, GatewayConfig
from .fallback import EmergencySender

log = logging.getLogger(__name__)

PREFIX = "EVENT_WATCH_"
SOURCE = "watch"


@dataclass
class WatchConfig:
    services: tuple[str, ...]
    after: float = 300.0
    remind: float = 6 * 3600.0
    check: float = 30.0
    name: str = "home"
    sender: GatewayConfig = field(default_factory=GatewayConfig)

    @classmethod
    def from_env(cls, environ=None) -> WatchConfig:
        env = os.environ if environ is None else environ

        def number(name: str, default: float) -> float:
            raw = (env.get(PREFIX + name) or "").strip()
            try:
                return float(raw) if raw else default
            except ValueError:
                raise ConfigError(f"{PREFIX}{name}: not a number ({raw!r})") from None

        services = tuple(s.strip() for s in (env.get(PREFIX + "SERVICES") or "").split(",") if s.strip())
        if not services:
            raise ConfigError(f"{PREFIX}SERVICES: the services to watch (e.g. notifications,guardian)")
        # where the alarm goes: the gateway's settings under this prefix
        sender = GatewayConfig.from_env({GATEWAY_PREFIX + k[len(PREFIX):]: v for k, v in env.items()
                                         if k.startswith(PREFIX)})
        if not sender.fallback:
            raise ConfigError(f"{PREFIX}NTFY_URL and {PREFIX}NTFY_TOPIC, or {PREFIX}SMTP_HOST and {PREFIX}MAIL_TO")
        return cls(services=services, after=number("AFTER", 300.0), remind=number("REMIND_HOURS", 6.0) * 3600,
                   check=number("CHECK", 30.0), name=(env.get(PREFIX + "NAME") or "home").strip(), sender=sender)


def _clock(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "–"


class Watch:
    """The state: the last heartbeat per service and the alarm. check() returns the messages to send (event
    messages, flaskspark.core.eventclient.make)."""

    def __init__(self, cfg: WatchConfig, started: float | None = None):
        self.cfg = cfg
        self.started = started if started is not None else time.time()
        self.seen: dict[str, float] = {}
        self.alarm: float | None = None  # when the alarm went out
        self.reminded: float | None = None
        self.silent_since: float | None = None

    def heard(self, service: str, ts: float | None = None) -> None:
        if service in self.cfg.services:
            self.seen[service] = ts if ts is not None else time.time()

    def silent(self, now: float) -> list[str]:
        if now - self.started < self.cfg.after:
            return []
        return [s for s in self.cfg.services if now - self.seen.get(s, self.started) >= self.cfg.after]

    def check(self, now: float | None = None) -> list[dict]:
        now = now if now is not None else time.time()
        silent = self.silent(now)
        params = {"name": self.cfg.name, "services": ", ".join(silent),
                  "minutes": round(self.cfg.after / 60)}
        if silent:
            last = max((self.seen[s] for s in silent if s in self.seen), default=None)
            params["last"] = _clock(last)
            if self.alarm is None:
                self.alarm = self.reminded = now
                self.silent_since = last
                return [eventclient.make(SOURCE, "heartbeat.missing", N_("No sign of life: %(name)s"),
                                         severity=eventclient.CRITICAL,
                                         summary=N_("No heartbeat of %(services)s for %(minutes)s minutes (the last "
                                                    "%(last)s)."), params=params)]
            if self.cfg.remind and now - (self.reminded or now) >= self.cfg.remind:
                self.reminded = now
                params["since"] = _clock(self.silent_since or self.alarm)
                return [eventclient.make(SOURCE, "heartbeat.missing", N_("Still no sign of life: %(name)s"),
                                         severity=eventclient.CRITICAL,
                                         summary=N_("No heartbeat of %(services)s since %(since)s."), params=params)]
            return []
        if self.alarm is not None:
            params["since"] = _clock(self.silent_since or self.alarm)
            self.alarm = self.reminded = self.silent_since = None
            return [eventclient.make(SOURCE, "heartbeat.back", N_("Sign of life again: %(name)s"),
                                     severity=eventclient.INFO,
                                     summary=N_("All heartbeats are back (silent since %(since)s)."), params=params)]
        return []


class WatchSender(EmergencySender):
    """The emergency sender with the watch's note."""

    NOTE = N_("Sent by the watch off site.")

    def note(self, waited: float) -> str:
        from .. import i18n

        return i18n.gettext(self.NOTE, locale=self.cfg.language)


async def run(cfg: WatchConfig, sender: EmergencySender | None = None, stop: asyncio.Event | None = None) -> None:
    """Listen and check until `stop` is set (or forever)."""
    import nats

    sender = sender or WatchSender(cfg.sender)
    stop = stop or asyncio.Event()
    watch = Watch(cfg)

    async def heard(msg):
        try:
            data = json.loads(msg.data or b"{}")
        except ValueError:
            data = {}
        service = data.get("service") or msg.subject.split(".")[1]
        watch.heard(service)

    async def quiet(*_):
        pass

    nc = await nats.connect(**eventclient.nats_options(), name="flaskspark-event-watch", max_reconnect_attempts=-1,
                            reconnect_time_wait=5, error_cb=quiet, inbox_prefix="_INBOX.watch")
    try:
        for service in cfg.services:
            await nc.subscribe(f"ms.{service}.heartbeat", cb=heard)
        log.info("watching %s (alarm after %s s)", ", ".join(cfg.services), cfg.after)
        while not stop.is_set():
            for msg in watch.check():
                via = await asyncio.to_thread(sender.send, msg, 0.0)
                log.warning("%s: %s via %s", msg["type"], msg["params"].get("services") or "-", via or "nothing")
            try:
                await asyncio.wait_for(stop.wait(), cfg.check)
            except asyncio.TimeoutError:
                pass
    finally:
        await nc.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="flaskspark-event-watch",
                                     description="expect heartbeats over NATS, alarm over ntfy or mail when they stop")
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = WatchConfig.from_env()
    except ConfigError as exc:
        print(f"flaskspark-event-watch: {exc}", flush=True)
        return 2

    async def serve():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await run(cfg, stop=stop)

    asyncio.run(serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
