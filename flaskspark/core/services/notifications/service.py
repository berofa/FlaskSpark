"""Notifications service: delivers the notifications from the durable work queue (job kind flaskspark.core.notify.KIND)
over their channel (flaskspark.core.notify.NotificationChannel; the core's: ntfy): a global one (from the environment,
for Notifier.send()) by its kind, or a user's own (job channel "user:<id>", flaskspark.core.eventlog.subscriptions),
read from the database for every message (gone, switched off or its kind not available: skipped).

Switched on in config.yaml (`notifications: {enabled: true}`); off by default, so an application without a channel is
not affected. The processes queue every message (flaskspark.core.notify.Notifier); this service takes them, highest
priority first, and delivers them. A channel down: the job comes again later (growing pauses), for as long as the
message is valid (a day). A message that goes out more than notify.LATE_AFTER seconds after it was written says so in
its title. A message a channel refuses for good (notify.Undeliverable) is dropped with a log line. Several instances
may run (other hosts too): each message goes to one.

Summaries (flaskspark.core.eventlog.digest): every minute the service sends the summaries that are due (the events a
rule collected outside its window), one message per user and channel, delivered directly; one that can't go out is
tried again a minute later. Several instances: each summary goes out once (the rows are taken out first).

Channel kinds of modules (flaskspark.core.eventlog.channels): the service loads the modules (their Module.register()
registers the kinds and condition providers) and connects flaskspark.core.events as its NATS user, so a kind's send()
may ask the service of its module (events.request); the subjects it asks need the user's NATS rights.

Events from outside (flaskspark.core.eventlog.intake, config.yaml `notifications.intake.enabled`): the service takes the
event stream (EVENTS, subjects events.<source>; written by the event gateway and flaskspark.core.eventclient) with a
durable consumer and reports every event through the Notifier, acked once it is processed. Set up in a task of its
own (tried again until it works), so the deliveries never wait for it.

NATS user "notify" (NATS_NOTIFY_USER / NATS_NOTIFY_PASSWORD): the stream JOBS (consumers notify-p1..3), the bucket
jobs_done and its heartbeat ms.notifications.heartbeat; plus the request subjects of the modules' channel kinds; with
the intake the stream EVENTS (its consumer), the bucket events_done and reading the bucket events_fallback.
"""

from __future__ import annotations

import asyncio
import logging

from flaskspark.core import notify
from flaskspark.core.eventlog import digest, intake as event_intake
from flaskspark.core.queue import Job, Skip, Worker
from flaskspark.core.service import AsyncService

log = logging.getLogger(__name__)


class NotificationsService(AsyncService):
    NAME, NATS_USER = "notifications", "notify"
    START_RETRY = 5.0  # the stream needs NATS with JetStream: wait for it

    def __init__(self, nc, channels: list[notify.NotificationChannel] | None = None,
                 intake: event_intake.Intake | None = None):
        self.nc = nc
        self.intake = intake
        self.channels = {c.kind: c for c in (notify.channels() if channels is None else channels)}
        self.worker = Worker(nc, notify.KIND, self.deliver, ack_wait=60.0, max_tries=1000)
        self.tasks: list[asyncio.Task] = []

    async def deliver(self, job: Job) -> None:
        entry = job.payload
        if not entry.get("title") or "message" not in entry:
            raise Skip("not a message")
        name = entry.get("channel") or ""
        if name.startswith(notify.USER_CHANNEL):
            channel = await asyncio.to_thread(notify.resolve_user_channel, name)
            if channel is None:
                raise Skip(f"channel {name!r} is gone, switched off or not available")
        else:
            channel = self.channels.get(name)
            if channel is None:
                raise Skip(f"no channel {name!r} configured")
        title = notify.late_title(entry)
        try:
            await asyncio.to_thread(channel.deliver, entry, title)
        except notify.Undeliverable as exc:
            log.error("%s refused %r: %s (dropped)", name, entry["title"], exc)
            raise Skip(str(exc)) from exc
        log.info("sent%s (%s): %s", " late" if title != entry["title"] else "", name, entry["title"])

    @staticmethod
    def send_digest(info, channel: notify.NotificationChannel, entry: dict) -> bool:
        """One summary over a user's channel: True when it went out (or was refused for good)."""
        try:
            channel.deliver(entry)
        except notify.Undeliverable as exc:
            log.error("user:%s refused the summary: %s (dropped)", info.id, exc)
        except Exception as exc:  # noqa: BLE001 - kept for the next round
            log.warning("user:%s: summary not sent (%s), tried again later", info.id, exc)
            return False
        return True

    async def digests(self, every: float = digest.DIGEST_EVERY) -> None:
        """Send the summaries that are due, every `every` seconds."""
        while True:
            try:
                await asyncio.to_thread(digest.flush, None, None, self.send_digest)
            except Exception as exc:  # noqa: BLE001 - e.g. the database is busy: next round
                log.warning("notification summaries: %s", exc)
            await asyncio.sleep(every)

    def details(self) -> dict:
        # the users' own channels (subscriptions) are read per message: the service is fine without global ones
        return {**self.worker.stats, "channels": sorted(self.channels), "user_channels": True, "ok": True,
                **(self.intake.details() if self.intake is not None else {})}

    @classmethod
    async def create(cls, nc) -> NotificationsService:
        from flaskspark.core import config

        prepare()
        cfg = config.load()
        return cls(nc, intake=event_intake.Intake(nc, cfg) if event_intake.enabled(cfg) else None)

    async def start(self) -> None:
        if not self.channels:
            # the users' own channels still work; messages for a global channel are skipped
            log.warning("no global notification channel configured (e.g. NTFY_URL and NTFY_TOPIC): only the users' "
                        "own channels are served")
        await self.worker.start()
        self.tasks = [asyncio.create_task(self.worker.run()), asyncio.create_task(self.digests())]
        if self.intake is not None:
            self.tasks.append(asyncio.create_task(self.intake.run()))

    async def stop(self) -> None:
        self.worker.stop()
        if self.intake is not None:
            self.intake.stop()
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def prepare(cfg=None) -> None:
    """What the users' channels need in this process: the modules' channel kinds and condition providers (registered
    in Module.register() when the modules are loaded) and a connection for their NATS requests (flaskspark.core.events:
    a kind whose send asks the service of its module, e.g. a messenger)."""
    from flaskspark.core import config, events, modules

    try:
        modules.load(cfg if cfg is not None else config.load())
    except Exception as exc:  # noqa: BLE001 - the core's channels still work
        log.warning("modules not loaded, their channel kinds are not available here: %s", exc)
    events.init(NotificationsService.NATS_USER, name=NotificationsService.NAME)


main = NotificationsService.main
