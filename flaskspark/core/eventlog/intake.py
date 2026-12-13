"""Events from outside into the event log: the notifications service takes the event stream (JetStream stream
EVENTS, subjects events.<source>, written by the event gateway and by flaskspark.core.eventclient) with a durable
consumer and hands every message to Notifier.report() (or resolve()): stored, matched with the subscriptions, sent.

config.yaml:

    notifications:
      enabled: true
      intake:
        enabled: true            # off by default
        stream: EVENTS           # created when it is missing (limits: max_age_days, max_bytes)
        consumer: notifications  # the durable consumer (the event gateway watches it for its emergency path)
        max_age_days: 7
        max_bytes: 1073741824
        sources:                 # per source (the second token of the subject): the area of its events, and
          monitoring: {area: ops}  # whether its actions may run automatically (auto_actions, default false)

- The source of an event is the one of its subject (events.<source>), whatever the message says: a source can only
  report for itself (NATS permissions give each its own subject). The area comes from `sources` (none: the admins
  only); a message's own area and user are ignored.
- A message is acked only after it was processed; a failure comes again after a growing pause (at least once).
- Idempotent: the id of every processed message goes into the key-value bucket DONE_BUCKET (events_done, kept as
  long as the stream keeps messages); a message delivered again (after a crash between processing and ack) is acked
  without processing it a second time.
- When the event gateway sent the event over its emergency path already (bucket events_fallback), the stored event
  says so in data["fallback"] ({ts, via}); it is still processed and sent the normal way.
- A message that is no valid event is dropped (terminated) with a log line.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from .. import bus, eventclient
from ..queue import retry_delay
from .model import Action, Event

log = logging.getLogger(__name__)

FETCH = 10  # messages per pull
FETCH_WAIT = 1.0  # seconds a pull waits when nothing is there
ACK_WAIT = 120.0  # seconds a message may take before JetStream delivers it again
START_RETRY = 10.0  # seconds between attempts to set the stream and consumer up


def settings(cfg) -> dict:
    """notifications.intake of config.yaml ({} without)."""
    if cfg is None:
        return {}
    return dict((cfg.section("notifications") or {}).get("intake") or {})


def enabled(cfg) -> bool:
    return bool(settings(cfg).get("enabled", False))


class Intake:
    """The consumer of the event stream in the notifications service.

        intake = Intake(nc, cfg)        # notifier: default flaskspark.core.notify.Notifier(cfg)
        task = asyncio.create_task(intake.run())
        ...
        intake.stop()
    """

    def __init__(self, nc, cfg=None, notifier=None, opts: dict | None = None):
        opts = settings(cfg) if opts is None else opts
        self.nc, self.cfg = nc, cfg
        self.stream = str(opts.get("stream") or eventclient.STREAM)
        self.consumer = str(opts.get("consumer") or eventclient.CONSUMER)
        self.max_age = float(opts.get("max_age_days") or eventclient.MAX_AGE / 86400) * 86400
        self.max_bytes = int(opts.get("max_bytes") or eventclient.MAX_BYTES)
        self.sources = {str(k): dict(v or {}) for k, v in (opts.get("sources") or {}).items()}
        self._notifier = notifier
        self.sub = self.done = self.fallback = None
        self.ready = False
        self.error = ""
        self.stopped = asyncio.Event()
        self.stats = {"processed": 0, "duplicates": 0, "invalid": 0, "failed": 0}

    @property
    def notifier(self):
        if self._notifier is None:
            from ..notify import Notifier

            self._notifier = Notifier(self.cfg)
        return self._notifier

    async def start(self) -> None:
        """The stream (when missing), the bucket of processed ids and the durable consumer."""
        from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy
        from nats.js.errors import BucketNotFoundError

        js = self.nc.jetstream()
        await eventclient.ensure_stream(js, self.stream, self.max_age, self.max_bytes, bus.replicas())
        try:
            self.done = await js.key_value(eventclient.DONE_BUCKET)
        except BucketNotFoundError:
            self.done = await js.create_key_value(bucket=eventclient.DONE_BUCKET, ttl=self.max_age, history=1,
                                                  replicas=bus.replicas())
        config = ConsumerConfig(durable_name=self.consumer, ack_policy=AckPolicy.EXPLICIT, ack_wait=ACK_WAIT,
                                max_deliver=-1, deliver_policy=DeliverPolicy.ALL,
                                filter_subject=eventclient.SUBJECTS)
        self.sub = await js.pull_subscribe(eventclient.SUBJECTS, durable=self.consumer, stream=self.stream,
                                           config=config)
        self.ready, self.error = True, ""
        log.info("event intake: stream %s, consumer %s", self.stream, self.consumer)

    async def run(self) -> None:
        """Set up (again and again until it works), then take messages until stop()."""
        from nats.errors import TimeoutError as NatsTimeout

        while not self.stopped.is_set() and not self.ready:
            try:
                await self.start()
            except Exception as exc:  # noqa: BLE001 - no JetStream yet, no rights: the deliveries go on meanwhile
                self.error = str(exc)[:200]
                log.warning("event intake not ready (%s), again in %.0f s", exc, START_RETRY)
                await self._sleep(START_RETRY)
        while not self.stopped.is_set():
            try:
                msgs = await self.sub.fetch(FETCH, timeout=FETCH_WAIT)
            except (NatsTimeout, asyncio.TimeoutError):
                continue
            except Exception as exc:  # noqa: BLE001 - NATS away: again
                self.error = str(exc)[:200]
                log.warning("event intake: %s", exc)
                await self._sleep(1.0)
                continue
            self.error = ""
            for msg in msgs:
                await self.handle(msg)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stopped.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    def stop(self) -> None:
        self.stopped.set()

    async def handle(self, msg) -> str:
        """One message: "processed", "duplicate", "invalid" or "failed" (delivered again later)."""
        try:
            message = self.message_of(msg.subject, msg.data)
        except eventclient.InvalidEvent as exc:
            self.stats["invalid"] += 1
            log.error("event intake: %s dropped, not a valid event: %s", msg.subject, exc)
            await msg.term()
            return "invalid"
        if await self._is_done(message["id"]):
            self.stats["duplicates"] += 1
            log.info("event intake: %s processed already", message["id"])
            await msg.ack()
            return "duplicate"
        fallback = await self._fallback_of(message["id"])
        try:
            await asyncio.to_thread(self.process, message, fallback)
        except Exception as exc:  # noqa: BLE001 - e.g. the database is busy: again later
            self.stats["failed"] += 1
            tries = getattr(getattr(msg, "metadata", None), "num_delivered", 1) or 1
            delay = retry_delay(tries)
            log.warning("event intake: %s failed (try %d, again in %d s): %s", message["id"], tries, delay, exc)
            await msg.nak(delay=delay)
            return "failed"
        try:
            await self.done.put(message["id"], bus.dumps({"ts": time.time()}))
        except Exception as exc:  # noqa: BLE001 - JetStream's duplicate window still covers a second copy
            log.warning("event intake: %s not marked as processed: %s", message["id"], exc)
        await msg.ack()
        self.stats["processed"] += 1
        return "processed"

    @staticmethod
    def message_of(subject: str, data: bytes) -> dict:
        """The validated message, its source taken from the subject."""
        source = eventclient.source_of(subject)
        if source is None:
            raise eventclient.InvalidEvent(f"not an event subject: {subject}")
        try:
            found = json.loads(data)
        except (TypeError, ValueError) as exc:
            raise eventclient.InvalidEvent("not JSON") from exc
        if not isinstance(found, dict):
            raise eventclient.InvalidEvent("an event is a JSON object")
        return eventclient.validate({**found, "source": source})

    def to_event(self, message: dict, fallback: dict | None = None) -> Event:
        """The event log's Event of a message: area and automatic actions as `sources` says for its source."""
        own = self.sources.get(message["source"]) or {}
        auto = bool(own.get("auto_actions", False))
        data = dict(message["data"])
        if fallback:
            data["fallback"] = fallback
        return Event(source=message["source"], type=message["type"], title=message["title"],
                     severity=message["severity"], subject=message["subject"], summary=message["summary"],
                     key=message["key"], params=message["params"], details=message["details"],
                     links=message["links"],
                     actions=[Action(a["name"], a["label"], a["auto"] and auto) for a in message["actions"]],
                     data=data, area=own.get("area") or None, ts=min(message["ts"], time.time()),
                     id=message["id"])

    def process(self, message: dict, fallback: dict | None = None) -> None:
        """Report (or resolve) the event through the Notifier (synchronous: database and queue)."""
        if message["resolve"]:
            self.notifier.resolve(message["source"], message["key"], summary=message["summary"] or None,
                                  params=message["params"] or None)
            return
        self.notifier.report(self.to_event(message, fallback))

    async def _is_done(self, event_id: str) -> bool:
        from nats.js.errors import KeyNotFoundError

        try:
            entry = await self.done.get(event_id)
            return entry is not None and bool(entry.value)
        except KeyNotFoundError:
            return False
        except Exception as exc:  # noqa: BLE001 - not readable: process it (report() of a new id is harmless)
            log.warning("event intake: processed ids not readable: %s", exc)
            return False

    async def _fallback_of(self, event_id: str) -> dict | None:
        """What the event gateway's emergency path did with this event ({ts, via}), None: nothing."""
        from nats.js.errors import BucketNotFoundError, KeyNotFoundError

        try:
            if self.fallback is None:
                self.fallback = await self.nc.jetstream().key_value(eventclient.FALLBACK_BUCKET)
            entry = await self.fallback.get(event_id)
            found = bus.loads(entry.value) or {}
        except (BucketNotFoundError, KeyNotFoundError):
            return None
        except Exception as exc:  # noqa: BLE001 - only a note on the event
            log.debug("event intake: fallback state of %s not readable: %s", event_id, exc)
            return None
        if found.get("state") != "sent":
            return None
        return {"ts": found.get("ts"), "via": found.get("via")}

    def details(self) -> dict:
        return {"intake": {**self.stats, "ready": self.ready, "stream": self.stream, "consumer": self.consumer,
                           **({"error": self.error} if self.error else {})}}
