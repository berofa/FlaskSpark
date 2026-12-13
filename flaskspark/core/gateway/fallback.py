"""The event gateway's emergency path: when the application does not take the events (its consumer hangs or is gone),
the gateway sends the critical ones itself, to a fixed address of its own configuration.

Every EVENT_GATEWAY_FALLBACK_CHECK seconds a gateway looks at the application's durable consumer (EVENTS /
notifications): the messages after its ack floor that are older than EVENT_GATEWAY_FALLBACK_AFTER seconds wait too
long (without the consumer: every message does). Of those it sends the critical ones that are not «resolve» and not
older than EVENT_GATEWAY_FALLBACK_MAX_AGE, and only those the application has not processed (bucket events_done).

- Each event once, whatever the number of gateways: a gateway claims an event by creating its key in the key-value
  bucket events_fallback (create only: one wins). After sending the key holds {state: "sent", via, ts}; when
  nothing could send it the key is removed and the next look tries again; a claim left by a gateway that died
  while sending is taken over after CLAIM_TIMEOUT seconds.
- How: rendered like the application does (flaskspark.core.eventlog.render, kinds ntfy and mail, in
  EVENT_GATEWAY_LANGUAGE) with a line saying it comes from the emergency path. ntfy first, when its health endpoint
  (/v1/health) says it is healthy; else, or when sending fails, mail over the gateway's own SMTP account.
- The application still processes the events when it catches up; its intake notes data["fallback"] = {ts, via} on
  the stored event.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from .. import bus, eventclient
from .config import GatewayConfig

log = logging.getLogger(__name__)

CLAIM_TIMEOUT = 120.0  # seconds after which a claim of a gateway that did not finish may be taken over
SCAN_LIMIT = 500  # messages one look reads at most
SENDING, SENT = "sending", "sent"


class EmergencySender:
    """Sends one event message over the gateway's ntfy (when healthy) or else its mail. Synchronous (a thread)."""

    def __init__(self, cfg: GatewayConfig, ntfy=None, mail=None, healthy=None):
        self.cfg = cfg
        self._ntfy, self._mail, self._healthy = ntfy, mail, healthy

    @property
    def ntfy(self):
        if self._ntfy is None and self.cfg.ntfy:
            from ..notify import NtfyChannel

            self._ntfy = NtfyChannel(self.cfg.ntfy_url, self.cfg.ntfy_topic, self.cfg.ntfy_token)
        return self._ntfy

    @property
    def mail(self):
        if self._mail is None and self.cfg.mail:
            from ..eventlog.channels import MailChannel

            self._mail = MailChannel(self.cfg.mail_to, account=self.cfg.smtp)
        return self._mail

    def ntfy_healthy(self) -> bool:
        """ntfy's /v1/health says {"healthy": true}."""
        if self._healthy is not None:
            return self._healthy()
        import httpx

        try:
            r = httpx.get(f"{self.cfg.ntfy_url.rstrip('/')}/v1/health", timeout=5.0)
            return r.status_code == 200 and bool((r.json() or {}).get("healthy"))
        except Exception as exc:  # noqa: BLE001 - not reachable, not JSON
            log.warning("emergency ntfy not healthy: %s", exc)
            return False

    def note(self, waited: float) -> str:
        """The line under every message: where it comes from."""
        from .. import i18n
        from ..module import N_

        return i18n.gettext(N_("Sent by the event gateway: the application has not processed this event for "
                               "%(minutes)s minutes."), locale=self.cfg.language, minutes=max(1, round(waited / 60)))

    def entry(self, msg: dict, kind: str, waited: float) -> dict:
        """The message of an event for a kind (ntfy, mail), rendered like the application does."""
        from ..eventlog import render
        from ..eventlog.model import Event

        event = Event(source=msg["source"], type=msg["type"], title=msg["title"], severity=msg["severity"],
                      subject=msg["subject"], summary=msg["summary"], key=msg["key"], params=msg["params"],
                      details=msg["details"], links=msg["links"], data=msg["data"], ts=msg["ts"], id=msg["id"])
        rendered = render.render(event, kind, locale=self.cfg.language)
        note = self.note(waited)
        text = render.cut("\n".join([rendered.text, "", note]) if rendered.text else note,
                          render.LIMITS.get(kind, render.Limits()).text_bytes)
        return {"ts": msg["ts"], "title": rendered.title, "message": text, "priority": rendered.priority,
                "tags": rendered.tags + ["sos"], "click": rendered.click}

    def send(self, msg: dict, waited: float) -> str | None:
        """"ntfy" or "mail" when it went out, None when nothing could send it."""
        if self.ntfy is not None:
            if self.ntfy_healthy():
                try:
                    self.ntfy.deliver(self.entry(msg, "ntfy", waited))
                    return "ntfy"
                except Exception as exc:  # noqa: BLE001 - mail then
                    log.warning("emergency ntfy failed for %s: %s", msg["id"], exc)
            else:
                log.warning("emergency ntfy not healthy, mail for %s", msg["id"])
        if self.mail is not None:
            try:
                self.mail.deliver(self.entry(msg, "mail", waited))
                return "mail"
            except Exception as exc:  # noqa: BLE001
                log.error("emergency mail failed for %s: %s", msg["id"], exc)
        return None


class Fallback:
    """Watches the application's consumer and sends what waits too long (see the module)."""

    def __init__(self, cfg: GatewayConfig, sender: EmergencySender | None = None, instance: str = "",
                 now=time.time):
        self.cfg = cfg
        self.sender = sender or EmergencySender(cfg)
        self.instance = instance or eventclient.new_id()[:12]
        self.now = now
        self.cursor = 0  # the last stream sequence this gateway looked at (older than fallback_after)
        self.claims = self.done = None
        self.state = {"checked": None, "waiting": 0, "oldest": None, "sent": 0, "failed": 0, "consumer": None,
                      "error": ""}

    async def buckets(self, js) -> None:
        from nats.js.errors import BucketNotFoundError

        if self.claims is None:
            try:
                self.claims = await js.key_value(eventclient.FALLBACK_BUCKET)
            except BucketNotFoundError:
                try:
                    self.claims = await js.create_key_value(bucket=eventclient.FALLBACK_BUCKET,
                                                            ttl=self.cfg.stream_max_age, history=1,
                                                            replicas=bus.replicas())
                except Exception:  # noqa: BLE001 - another gateway created it in between
                    self.claims = await js.key_value(eventclient.FALLBACK_BUCKET)
        if self.done is None:
            try:
                self.done = await js.key_value(eventclient.DONE_BUCKET)
            except BucketNotFoundError:
                self.done = None  # the application never processed anything

    async def processed(self, event_id: str) -> bool:
        from nats.js.errors import KeyNotFoundError

        if self.done is None:
            return False
        try:
            entry = await self.done.get(event_id)
            return entry is not None and bool(entry.value)
        except KeyNotFoundError:
            return False

    async def claim(self, event_id: str) -> bool:
        """Take the event for this gateway: True for exactly one gateway (create only, or a stale claim)."""
        from nats.js.errors import KeyNotFoundError, KeyWrongLastSequenceError

        value = bus.dumps({"state": SENDING, "ts": self.now(), "by": self.instance})
        try:
            await self.claims.create(event_id, value)
            return True
        except KeyWrongLastSequenceError:
            pass
        try:
            entry = await self.claims.get(event_id)
        except KeyNotFoundError:
            return False
        found = bus.loads(entry.value) or {}
        if found.get("state") == SENDING and self.now() - float(found.get("ts") or 0) > CLAIM_TIMEOUT:
            try:
                await self.claims.update(event_id, value, last=entry.revision)
                return True
            except KeyWrongLastSequenceError:
                return False
        return False

    async def check(self, js) -> int:
        """One look; returns how many events this gateway sent."""
        from nats.js.errors import NotFoundError

        await self.buckets(js)
        now = self.now()
        try:
            info = await js.consumer_info(self.cfg.stream, self.cfg.consumer)
            floor = (info.ack_floor.stream_seq or 0) if info.ack_floor else 0
            self.state["consumer"] = True
        except NotFoundError:
            floor = 0  # no consumer: the application takes nothing
            self.state["consumer"] = False
        stream = await js.stream_info(self.cfg.stream)
        first, last = stream.state.first_seq or 0, stream.state.last_seq or 0
        seq = max(floor + 1, first, self.cursor + 1)
        sent, waiting, oldest, scanned = 0, 0, None, 0
        while seq <= last and scanned < SCAN_LIMIT:
            try:
                raw = await js.get_msg(self.cfg.stream, seq=seq, subject=eventclient.SUBJECTS, next=True)
            except NotFoundError:
                break
            age = now - raw.time.timestamp() if raw.time else 0.0
            if age < self.cfg.fallback_after:
                break  # this one and the later ones still have time
            scanned += 1
            seq = (raw.seq or seq) + 1
            self.cursor = raw.seq or self.cursor
            try:
                msg = self.message(raw)
            except eventclient.InvalidEvent:
                continue
            if msg["severity"] != eventclient.CRITICAL or msg["resolve"] or age > self.cfg.fallback_max_age:
                continue
            if await self.processed(msg["id"]):
                continue
            waiting += 1
            oldest = max(oldest or 0, age)
            if not await self.claim(msg["id"]):
                continue
            via = await asyncio.to_thread(self.sender.send, msg, age)
            if via is None:
                self.state["failed"] += 1
                await self.claims.delete(msg["id"])
                self.cursor = min(self.cursor, (raw.seq or 1) - 1)  # look again next time
                break
            await self.claims.put(msg["id"], bus.dumps({"state": SENT, "via": via, "ts": self.now(),
                                                       "by": self.instance}))
            sent += 1
            log.warning("emergency path: %s sent over %s (%s, %.0f s waiting)", msg["id"], via, msg["title"], age)
        self.state.update(checked=now, waiting=waiting, oldest=round(oldest) if oldest else None, error="")
        self.state["sent"] += sent
        return sent

    @staticmethod
    def message(raw) -> dict:
        source = eventclient.source_of(raw.subject or "")
        if source is None:
            raise eventclient.InvalidEvent("not an event subject")
        try:
            found = json.loads(raw.data or b"")
        except ValueError as exc:
            raise eventclient.InvalidEvent("not JSON") from exc
        if not isinstance(found, dict):
            raise eventclient.InvalidEvent("not an object")
        return eventclient.validate({**found, "source": source})

    async def run(self, connection, stopped: asyncio.Event) -> None:
        """Look every fallback_check seconds while `connection()` gives a connected NATS client."""
        while not stopped.is_set():
            nc = connection()
            if nc is not None and nc.is_connected:
                try:
                    await self.check(nc.jetstream())
                except Exception as exc:  # noqa: BLE001 - no stream yet, NATS away: next time
                    self.state["error"] = str(exc)[:200]
                    log.warning("emergency path: %s", exc)
            try:
                await asyncio.wait_for(stopped.wait(), self.cfg.fallback_check)
            except asyncio.TimeoutError:
                pass
