"""Notifications: messages of the application's processes to people (an alert, a finished report), over channels.

    notifier = notify.Notifier()
    notifier.send("Backup failed", "The database copy did not pass its check.", priority=notify.HIGH)

- A channel (NotificationChannel) is a way a message reaches people; the core brings NtfyChannel (an ntfy server,
  configured from the environment: NTFY_URL, NTFY_TOPIC, NTFY_TOKEN optional). Modules add channels of their own with
  register_channel() (in Module.register()). channels() are the configured ones; without any, send() only logs.
- Delivery: with the notifications service switched on (config.yaml `notifications: {enabled: true}`), a message
  goes into the durable work queue (job kind KIND, flaskspark.core.queue) and the service delivers it, with retries
  (flaskspark.core.services.notifications). Otherwise, when the queue can't take it (no NATS, a process without
  events.init) or for a Notifier with queue=False (the guardian: it reports on the system the queue runs on), it goes
  out at once; a message that can't be sent then waits in the outbox (STATE_DIR/notify/outbox.jsonl, shared by the
  processes under a file lock) and is sent later, before the next message or on flush().
- A message delivered more than LATE_AFTER seconds after it was written ("queued", else "ts") says so in its title;
  an event's message counts from when it was sent, not from when the problem began.
- Categories and their mute switches belong to the module that sends: it hands the Notifier a check
  `enabled(category)`; the core knows none.
- Texts: title and message may be English source texts (N_(), with %(name)s for `params`): send() translates them into
  the application's language (flaskspark.core.i18n: config.yaml notifications.language, else the first of
  app.locales); a text that is no source text stays as it is.
- History (opt-in, config.yaml `notifications.history: true`): every message sent goes into the event log
  (flaskspark.core.eventlog, type "notification", muted ones too, marked); history() reads the latest.
- Events (flaskspark.core.eventlog): report(event) stores an event and, when it is new or became more severe, sends
  it to the users whose subscriptions ask for it (flaskspark.core.eventlog.subscriptions: their own rules and
  channels, «Profile › Notifications»), rendered for each channel (eventlog.render: one look everywhere, buttons as
  signed links when config.yaml `eventlog.base_url` is set); resolve(source, key) sends the resolved message to those
  who got the problem and asked for it. LOG events are only stored; without a rule nobody gets anything. Events no
  longer go to the global channels (those of the environment): they are for send() only. A user channel's message
  goes through the queue like the others (job channel "user:<id>"), a toast (immediate kind) at once. What a rule
  collects outside its window goes into the summary (eventlog.digest, sent by the notifications service); actions a
  rule runs automatically run once per event before the messages are rendered (eventlog.actions.run_auto), the others
  are buttons as the rule says. The run of a job started by hand (eventlog.jobs.claim_start) goes to the user who
  started it, an ok run as an info (by their rules; without one for its severity, their next more severe base rule).

A message: {ts, title, message, priority (1 min ... 5 urgent, ntfy's scale), tags, click, category, buttons
[{label, url}] (optional)}.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

KIND = "notify"  # the job kind in the work queue
OUTBOX = "outbox.jsonl"
OUTBOX_MAX_AGE = 24 * 3600.0  # a message older than this is dropped (in the outbox and in the queue)
LATE_AFTER = 120  # seconds: a message delivered later than this says so in its title
HISTORY_TYPE = "notification"  # the event type of a sent message in the event log
MIN, LOW, DEFAULT, HIGH, URGENT = 1, 2, 3, 4, 5


class Undeliverable(Exception):
    """A channel refuses a message for good (e.g. it is malformed): never tried again."""


class NotificationChannel(ABC):
    """A way a notification reaches people. deliver() raises when it did not go out (the caller tries again later),
    Undeliverable when it never will."""

    kind: str = ""
    render_kind: str = "text"  # how events are rendered for it (flaskspark.core.eventlog.render.LIMITS)

    @abstractmethod
    def deliver(self, entry: dict, title: str | None = None) -> None:
        """Send one message {ts, title, message, priority, tags, click}; title overrides entry["title"] (e.g. late)."""


class NtfyChannel(NotificationChannel):
    """An ntfy server and topic (with an access token, optional)."""

    kind = "ntfy"
    render_kind = "ntfy"

    def __init__(self, url: str, topic: str, token: str = "", timeout: float = 15.0, post=None):
        if not url or not topic:
            raise ValueError("ntfy needs a URL and a topic")
        self.endpoint = f"{url.rstrip('/')}/{topic}"
        self.token = token
        self.timeout = timeout
        self._post = post

    @classmethod
    def from_env(cls, environ=None) -> NtfyChannel | None:
        """The channel of NTFY_URL / NTFY_TOPIC / NTFY_TOKEN, None without URL or topic."""
        env = os.environ if environ is None else environ
        if not env.get("NTFY_URL") or not env.get("NTFY_TOPIC"):
            return None
        return cls(env["NTFY_URL"], env["NTFY_TOPIC"], env.get("NTFY_TOKEN", ""))

    def headers(self, entry: dict, title: str | None = None) -> dict:
        headers = {"Title": (title or entry["title"]).encode("utf-8"), "Priority": str(entry.get("priority") or DEFAULT)}
        if entry.get("tags"):
            headers["Tags"] = ",".join(entry["tags"])
        if entry.get("click"):
            headers["Click"] = entry["click"]
        if entry.get("buttons"):
            # «http» buttons: ntfy calls the (signed) link itself; quoted labels may hold commas
            headers["Actions"] = "; ".join(
                'http, "{}", {}, method=POST, clear=true'.format(b["label"].replace('"', "'"), b["url"])
                for b in entry["buttons"]).encode("utf-8")
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def deliver(self, entry: dict, title: str | None = None) -> None:
        import httpx

        post = self._post or httpx.post
        try:
            r = post(self.endpoint, content=entry["message"].encode("utf-8"), headers=self.headers(entry, title),
                     timeout=self.timeout)
            r.raise_for_status()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if 400 <= code < 500 and code != 429:
                raise Undeliverable(f"ntfy refused the message ({code})") from exc
            raise


_factories: list[Callable[[], NotificationChannel | None]] = [NtfyChannel.from_env]


def register_channel(factory: Callable[[], NotificationChannel | None]) -> None:
    """A further kind of channel: `factory()` returns the configured channel, or None when it isn't configured."""
    if factory not in _factories:
        _factories.append(factory)


def channels() -> list[NotificationChannel]:
    """The configured channels (one per kind)."""
    out: dict[str, NotificationChannel] = {}
    for factory in _factories:
        try:
            channel = factory()
        except Exception as exc:  # noqa: BLE001 - a broken setting must not stop the others
            log.warning("notification channel not configured: %s", exc)
            continue
        if channel is not None and channel.kind not in out:
            out[channel.kind] = channel
    return list(out.values())


def queued(cfg) -> bool:
    """The notifications service is switched on (config.yaml notifications.enabled): messages go through the queue."""
    return bool(cfg is not None and (cfg.section("notifications") or {}).get("enabled", False))


def job_priority(priority: int) -> int:
    """Queue priority of a message's priority: urgent and high first, the quiet ones last."""
    from . import queue

    return queue.HIGH if priority >= HIGH else queue.NORMAL if priority == DEFAULT else queue.LOW


def clock(ts: float, now: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts)
    today = datetime.fromtimestamp(now) if now else datetime.now()
    return dt.strftime("%H:%M") if dt.date() == today.date() else dt.strftime("%Y-%m-%d %H:%M")


def late_title(entry: dict, now: float | None = None) -> str:
    from . import i18n
    from .module import N_

    now = now or time.time()
    written = entry.get("queued") or entry["ts"]
    if now - written > LATE_AFTER:
        return i18n.gettext(N_("%(title)s (late, %(time)s)"), title=entry["title"], time=clock(written, now))
    return entry["title"]


# --- the users' own channels (flaskspark.core.eventlog.subscriptions) -----------------------------------------------
USER_CHANNEL = "user:"  # a job's or outbox entry's channel "user:<id>": a user's channel (core_notify_channels)


def user_channel(channel_id: int) -> str:
    return f"{USER_CHANNEL}{channel_id}"


def resolve_user_channel(name: str, cfg=None) -> NotificationChannel | None:
    """The NotificationChannel of "user:<id>"; None when it is gone, switched off or its kind is not available."""
    from .eventlog import subscriptions

    try:
        info = subscriptions.load_channel(int(name[len(USER_CHANNEL):]))
    except (TypeError, ValueError):
        return None
    if info is None or not info.enabled:
        return None
    return subscriptions.build(info, cfg)


def user_language(user_id: int, url: str | None = None) -> str | None:
    """The language a user chose in the application (the personal setting core.language), None: the application's."""
    from . import db
    from .models import UserSetting

    try:
        with db.for_module(db.CORE, url).session() as s:
            row = s.scalars(db.select(UserSetting).where(UserSetting.user_id == user_id,
                                                         UserSetting.key == "core.language")).first()
            return (row.value or {}).get("code") if row is not None else None
    except Exception:  # noqa: BLE001 - the application's language then
        return None


# --- the history (opt-in): in the event log --------------------------------------------------------------------------
def history_enabled(cfg) -> bool:
    return bool(cfg is not None and (cfg.section("notifications") or {}).get("history", False))


def severity_of(priority: int) -> str:
    """The event log's severity of a message's priority."""
    from . import eventlog

    return (eventlog.CRITICAL if priority >= URGENT else eventlog.WARNING if priority == HIGH
            else eventlog.INFO if priority == DEFAULT else eventlog.LOG)


def record(entry: dict, muted: bool = False, source: str = "notifications", url: str | None = None) -> None:
    """A sent message into the event log (never raises)."""
    from . import eventlog

    try:
        eventlog.report(eventlog.Event(
            source=source, type=HISTORY_TYPE, subject=entry.get("category") or "", title=entry["title"],
            summary=entry["message"], severity=severity_of(entry.get("priority") or DEFAULT), ts=entry["ts"],
            data={"priority": entry.get("priority"), "tags": entry.get("tags") or [], "click": entry.get("click"),
                  "category": entry.get("category"), "muted": muted}), url=url)
    except Exception as exc:  # noqa: BLE001 - the history must never stop a message
        log.warning("notification history not written: %s", exc)


def history(limit: int = 100, url: str | None = None) -> list[dict]:
    """The latest messages of the history, newest first ({ts, title, message, priority, tags, click, category, muted})."""
    from . import eventlog

    out = []
    for event in eventlog.query(type_=HISTORY_TYPE, limit=limit, url=url):
        entry = {"ts": event.ts, "title": event.title, "message": event.summary,
                 **{k: event.data.get(k) for k in ("priority", "tags", "click", "category")}}
        if event.data.get("muted"):
            entry["muted"] = True
        out.append(entry)
    return out


class Notifier:
    def __init__(self, cfg=None, queue: bool = True, enabled: Callable[[str], bool] | None = None,
                 channels_: list[NotificationChannel] | None = None, outbox_dir: Path | None = None,
                 click: str = ""):
        """queue: through the work queue when the notifications service is on; enabled: the sending module's mute
        switches (category -> on?); channels_: instead of the configured ones (tests); outbox_dir: default
        STATE_DIR/notify."""
        if cfg is None:
            from . import config

            cfg = config.load()
        self.cfg = cfg
        self.queue = queue and queued(cfg)
        self.history = history_enabled(cfg)
        self.enabled = enabled
        self.channels = channels() if channels_ is None else list(channels_)
        self.click = click or (cfg.section("notifications") or {}).get("click", "")
        self._outbox_dir = outbox_dir
        self.sent: list[dict] = []

    @property
    def outbox_dir(self) -> Path:
        if self._outbox_dir is None:
            from . import paths

            self._outbox_dir = paths.state_dir("notify")
        return self._outbox_dir

    def send(self, title: str, message: str, priority: int = DEFAULT, tags: list[str] | None = None,
             click: str | None = None, category: str | None = None, key: str | None = None,
             params: dict | None = None) -> bool:
        """Send (or queue) a message over every channel. title and message: source texts (with %(name)s of `params`)
        translated into the application's language, or texts as they are. key: the same key is not sent twice (through
        the queue, within its duplicate window). True when every channel has it (sent, queued or waiting in the
        outbox)."""
        from . import i18n

        title = i18n.gettext(title, cfg=self.cfg, **(params or {}))
        message = i18n.gettext(message, cfg=self.cfg, **(params or {}))
        entry = {"ts": time.time(), "title": title, "message": message, "priority": priority, "tags": tags or [],
                 "click": click or self.click, "category": category}
        self.sent.append(entry)
        muted = self.enabled is not None and category and not self.enabled(category)
        if self.history:
            record(entry, muted=bool(muted))
        if muted:
            log.info("muted (%s): %s", category, title)
            return True
        return self._dispatch(lambda channel: entry, key, title)

    def _dispatch(self, entry_for: Callable[[NotificationChannel], dict], key: str | None, title: str) -> bool:
        """Every channel its entry: queued, sent, or kept in the outbox."""
        if not self.channels:
            log.info("no notification channel: %s", title)
            return False
        ok = True
        for channel in self.channels:
            entry = entry_for(channel)
            if self.queue and self._submit(channel, entry, key):
                log.info("queued (%s): %s", channel.kind, entry["title"])
                continue
            # Older messages first, so the order stays; while they can't go out, this one waits too.
            if self.flush() and self._deliver(channel, entry):
                log.info("sent (%s): %s", channel.kind, entry["title"])
            else:
                ok = self._keep(channel, entry) and ok
        return ok

    # --- events (flaskspark.core.eventlog) -------------------------------------------------------------------------
    def report(self, event, resolved: bool = False, url: str | None = None):
        """Store an event in the event log and send it to its subscribers when it is new or became more severe
        (not LOG events, not muted types: `enabled(event.type)`), unless it belongs to an incident, waits for the
        collection window or falls into a maintenance (eventlog.incidents). Returns eventlog.Reported."""
        from . import eventlog

        from .eventlog import incidents

        done = eventlog.report(event, resolved=resolved, cfg=self.cfg, url=url)
        if incidents.on_report(done, cfg=self.cfg, url=url):
            self.send_event(incidents.message(done.event, url=url), url=url)
        self._tell_starter(done, url)
        return done

    def _tell_starter(self, done, url: str | None = None) -> None:
        """A job's run that answers a start by hand (eventlog.jobs.claim_start): the user who started it gets it, an
        ok run (log) as an info, by their own rules (without a rule for its severity: their base rule of the next more
        severe one). Not again when their rules deliver it anyway (a new or more severe problem); never someone else's
        event."""
        from . import eventlog
        from .eventlog import jobs, subscriptions

        event = done.event
        if event.type != jobs.RUN_TYPE:
            return
        try:
            user_id = jobs.claim_start(event, url=url)
        except Exception as exc:  # noqa: BLE001 - e.g. the database is busy: the run stays in the log
            log.warning("job %s: the start by hand not checked: %s", event.subject, exc)
            return
        if user_id is None or event.user_id not in (None, user_id):
            return
        own = replace(event, user_id=user_id, severity=eventlog.more_severe(event.severity, eventlog.INFO))
        if event.severity != eventlog.LOG and (done.created or done.escalated):
            try:
                found = subscriptions.plan(replace(event, user_id=user_id), cfg=self.cfg, url=url)
            except Exception as exc:  # noqa: BLE001 - send_event says so too
                log.warning("job %s: subscriptions not readable: %s", event.subject, exc)
                return
            if found.send or found.collect:
                return  # their rules deliver it as it is
        self.send_event(own, url=url, fallback=True)

    def resolve(self, source: str, key: str, summary: str | None = None, params: dict | None = None,
                user_id: int | None = None, url: str | None = None):
        """The problem of this source and key (and user: user_id, as in eventlog.resolve) is over: resolved in the
        event log and told to the subscribers who got the problem and asked for «resolved» (not for LOG events).
        Returns the event or None."""
        from . import eventlog

        from .eventlog import incidents

        event = eventlog.resolve(source, key, summary, params, user_id=user_id, url=url)
        if event is not None and incidents.on_resolve(event, cfg=self.cfg, url=url):
            self.send_event(event, url=url)
        return event

    def send_event(self, event, url: str | None = None, now: float | None = None, fallback: bool = False) -> bool:
        """Send an event (as it is, not stored again) to its subscribers (eventlog.subscriptions.plan), rendered for
        each channel in its user's language, with the actions as each rule says (a button, run automatically once, or
        neither); keep it for the summary where a rule collects it. True when every channel has it (sent, queued, in
        the outbox or collected). fallback: an event the user asked for (subscriptions.match())."""
        from .eventlog import RESOLVED, digest, render, subscriptions

        if self.enabled is not None and not self.enabled(event.type):
            log.info("muted (%s): %s", event.type, event.title)
            return True
        resolved = event.status == RESOLVED
        now = now or time.time()
        try:
            found = subscriptions.plan(event, resolved=resolved, now=now, cfg=self.cfg, url=url, fallback=fallback)
        except Exception as exc:  # noqa: BLE001 - e.g. the tables before the migration: the event stays in the log
            log.warning("event not sent (subscriptions not readable): %s", exc)
            return False
        if not found.send and not found.collect:
            log.info("no subscriber: %s", event.title)
            return True
        base = ((self.cfg.section("eventlog") or {}).get("base_url") or "").rstrip("/") if self.cfg else ""
        action_url = (lambda token: f"{base}/eventlog/action/{token}") if base else None
        key = f"event:{event.id}:{event.status}:{event.count}"
        when = datetime.fromtimestamp(now)
        done = {} if resolved else self._run_auto(event, found.send, when, url, now)
        ok, reached = True, set()
        for user_id, info, rule in found.send:
            channel = subscriptions.build(info, self.cfg)
            if channel is None:
                continue
            locale = user_language(user_id, url)
            msg = render.render(self._as_rule_shows(event, rule, when), channel.render_kind, locale=locale,
                                click="" if event.links else self.click, action_url=action_url)
            text = msg.text
            if done:
                from . import i18n
                from .module import N_

                lines = [i18n.gettext(N_("Done automatically: %(action)s (%(result)s)") if run.ok
                                      else N_("Failed automatically: %(action)s (%(result)s)"), locale=locale,
                                      action=self._action_label(event, name, locale), result=run.result or "-")
                         for name, run in done.items()]
                text = render.cut("\n".join(([text, ""] if text else []) + lines),
                                  render.LIMITS.get(channel.render_kind, render.Limits()).text_bytes)
            entry = {"ts": event.last_ts or event.ts, "queued": time.time(), "title": msg.title, "message": text,
                     "priority": msg.priority, "tags": msg.tags, "click": msg.click, "category": event.type,
                     "severity": event.severity, "event_id": event.id, "user_id": user_id}
            if msg.buttons:
                entry["buttons"] = msg.buttons
            if self._send_user(channel, info, entry, key):
                reached.add(user_id)
            else:
                ok = False
        for user_id, info, rule in found.collect:
            try:
                digest.collect(user_id, info.id, rule, event, render.heading_of(event, user_language(user_id, url)),
                               resolved=resolved, now=now, url=url)
                reached.add(user_id)
            except Exception as exc:  # noqa: BLE001 - the event stays in the log
                log.warning("event not collected for user %s: %s", user_id, exc)
                ok = False
        for user_id in reached:
            try:
                subscriptions.record_sent(user_id, event, resolved=resolved, now=now, url=url)
            except Exception as exc:  # noqa: BLE001 - the message went out; only the record is missing
                log.warning("notification to user %s not recorded: %s", user_id, exc)
        return ok

    @staticmethod
    def _as_rule_shows(event, rule, when):
        """The event with only the actions this rule shows as buttons."""
        from .eventlog import actions

        if not event.actions or rule is None:
            return event
        return replace(event, actions=[a for a in event.actions if rule.action_mode(a, when) == actions.BUTTON])

    @staticmethod
    def _action_label(event, name: str, locale: str | None) -> str:
        from . import i18n

        label = next((a.label for a in event.actions if a.name == name), name)
        return i18n.gettext(label, locale=locale)

    @staticmethod
    def _run_auto(event, deliveries, when, url, now) -> dict:
        """Run the actions the delivering rules run automatically, once per event and action (the first rule that
        asks runs it): action name -> eventlog.actions.AutoRun (only the ones run now)."""
        from .eventlog import actions

        done, rules = {}, {}
        if not event.actions:
            return done
        for _user_id, _info, rule in deliveries:
            if rule is not None:
                rules.setdefault(rule.id, rule)
        for action in event.actions:
            for rule in rules.values():
                if rule.action_mode(action, when) != actions.AUTO:
                    continue
                try:
                    run = actions.run_auto(event, action.name, user_id=rule.user_id, rule_id=rule.id, now=now, url=url)
                except Exception as exc:  # noqa: BLE001 - e.g. the table before the migration: no automatic run
                    log.warning("event %s: action %s not run automatically: %s", event.id, action.name, exc)
                    run = None
                if run is not None:
                    done[action.name] = run
                break
        return done

    def _send_user(self, channel: NotificationChannel, info, entry: dict, key: str) -> bool:
        """One user channel's message: at once (an immediate kind, e.g. toast), queued, sent, or kept in the outbox."""
        from .eventlog import channels as channel_kinds

        name = user_channel(info.id)
        kind = channel_kinds.get(info.kind)
        if kind is not None and kind.immediate:
            return self._deliver(channel, entry)
        if self.queue and self._submit_as(name, entry, f"{key}:{name}"):
            log.info("queued (%s): %s", name, entry["title"])
            return True
        if self.flush() and self._deliver(channel, entry):
            log.info("sent (%s): %s", name, entry["title"])
            return True
        return self._keep_as(name, entry)

    def _submit(self, channel: NotificationChannel, entry: dict, key: str | None) -> bool:
        return self._submit_as(channel.kind, entry, f"{key}:{channel.kind}" if key else None)

    def _submit_as(self, name: str, entry: dict, key: str | None) -> bool:
        from . import jobs

        return jobs.submit(KIND, {**entry, "channel": name}, priority=job_priority(entry["priority"]),
                           valid_for=OUTBOX_MAX_AGE, key=key)

    def _deliver(self, channel: NotificationChannel, entry: dict, title: str | None = None) -> bool:
        try:
            channel.deliver(entry, title)
            return True
        except Undeliverable as exc:
            log.error("%s refused %r: %s (dropped)", channel.kind, entry["title"], exc)
            return True  # never again: as good as sent for the order of the others
        except Exception as exc:  # noqa: BLE001 - the server or the network down
            log.warning("%s: not sent (%s): %s", channel.kind, entry["title"], exc)
            return False

    def flush(self) -> bool:
        """Send what waits in the outbox for this notifier's channels; False when one of them could not go out."""
        path = self.outbox_dir / OUTBOX
        if not path.is_file():
            return True
        by_kind = {c.kind: c for c in self.channels}
        with self._outbox() as (waiting, keep):
            for k, entry in enumerate(waiting):
                if time.time() - entry["ts"] > OUTBOX_MAX_AGE:
                    log.warning("notification outbox: dropped (too old): %s", entry["title"])
                    continue
                name = entry.get("channel") or ""
                if name.startswith(USER_CHANNEL):
                    channel = resolve_user_channel(name, self.cfg)
                    if channel is None:
                        log.warning("notification outbox: dropped (%s is gone): %s", name, entry["title"])
                        continue
                else:
                    channel = by_kind.get(name)
                if channel is None:
                    keep.append(entry)  # another process's channel: it sends it
                    continue
                if not self._deliver(channel, entry, late_title(entry)):
                    keep.extend(waiting[k:])
                    return False
                log.info("sent late (%s): %s", channel.kind, entry["title"])
        return True

    def _keep(self, channel: NotificationChannel, entry: dict) -> bool:
        return self._keep_as(channel.kind, entry)

    def _keep_as(self, name: str, entry: dict) -> bool:
        try:
            with self._outbox() as (waiting, keep):
                keep.extend(waiting + [{**entry, "channel": name}])
        except OSError as exc:
            log.error("notification lost (%s): %s", exc, entry["title"])
            return False
        log.warning("notification outbox: %s waits", entry["title"])
        return True

    @contextmanager
    def _outbox(self):
        """The waiting messages under a file lock (several processes share it); `keep` is written back."""
        path = self.outbox_dir / OUTBOX
        with path.open("a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            waiting = []
            for line in f:
                try:
                    waiting.append(json.loads(line))
                except ValueError:
                    continue
            keep: list[dict] = []
            yield waiting, keep
            f.seek(0)
            f.truncate()
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in keep)
