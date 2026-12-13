"""Events into the application's event stream, from anywhere: a script on another host, a cron job, a service that is
not part of the application. Only the standard library and nats-py (imported when it is needed); no configuration of
an application, no database.

    from flaskspark.core import eventclient

    msg = eventclient.make("backup", "backup.failed", "Backup failed", severity="critical", key="backup:db",
                           summary="The copy did not pass its check.", details=[("Size", "0 B")])
    eventclient.send(msg)                       # "nats", "gateway" or "spooled"
    eventclient.send(eventclient.make("backup", "backup.failed", "Backup failed", key="backup:db", resolve=True))

The stream: JetStream stream STREAM ("EVENTS") with the subjects `events.<source>` (one per source, so NATS
permissions can allow each source its own subject only). A message is an event as JSON (make(), validate()):

    {"v": 1, "id": "<32 hex>", "ts": 1765000000.0, "source": "backup", "type": "backup.failed",
     "severity": "critical", "title": "Backup failed", "subject": "", "summary": "", "key": "backup:db",
     "params": {}, "details": [["Size", "0 B"]], "links": [["Logs", "https://…"]], "actions": [], "data": {},
     "resolve": false}

It goes out with the header Nats-Msg-Id: <id>, so JetStream keeps a message sent twice (e.g. from the spool) once
within DUPLICATE_WINDOW. `resolve: true` says the problem of this source and key is over (summary optional).

send(): publishes the message (first what waits in the spool); when NATS can't take it, it posts it to the event
gateway (EVENT_GATEWAY_URL, optional), else it keeps it in the spool (a file per message in EVENT_SPOOL_DIR) and
the next send() or flush() publishes it. Nothing is lost while the host can write its spool.

Environment (all optional):
    NATS_URL                 the NATS servers, comma separated (default nats://127.0.0.1:4222)
    NATS_EVENTS_USER         NATS user of the sources (with NATS_EVENTS_PASSWORD); without: anonymous
    NATS_EVENTS_PASSWORD
    EVENT_SOURCE             the default source of the command line
    EVENT_SPOOL_DIR          the spool (default $STATE_DIRECTORY, else ~/.local/state/flaskspark-event)
    EVENT_GATEWAY_URL        the event gateway, e.g. https://events.example.org (the generic endpoint
                             <url>/events/<source> is used when NATS is not reachable)
    EVENT_GATEWAY_TOKEN      the gateway's token of the source

The command line (flaskspark-event, see main()):
    flaskspark-event send --source backup --type backup.failed --severity critical --title "Backup failed" \\
        [--key backup:db] [--subject db1] [--summary TEXT] [--detail LABEL=VALUE]... [--link LABEL=URL]... \\
        [--data JSON] [--resolve]
    flaskspark-event run --source backup --type backup.run --key backup:db [--title NAME] -- /usr/local/bin/backup
    flaskspark-event flush
    flaskspark-event spool

Beyond events, for a script that works with the application over NATS (same connection and user):
    flaskspark-event send ... --action security.shutdown="Shut down"[:auto]   an action of the event (a button)
    flaskspark-event kv event_actions homelab [--cache FILE]   a key-value entry; --cache keeps a copy and answers from
                                                               it while NATS can't be reached
    flaskspark-event request eventlog.maintenance '{"op": "list"}'   a NATS request, prints the answer
    flaskspark-event serve securitycheck.shutdown -- /usr/local/bin/handler   answers requests: the handler gets the
                                                               request on stdin, its stdout (JSON) is the answer
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .module import N_  # marks the English source texts (translated where the events are shown)

log = logging.getLogger(__name__)

STREAM = "EVENTS"  # the JetStream stream of the events
PREFIX = "events"  # its subjects: events.<source>
SUBJECTS = f"{PREFIX}.>"
CONSUMER = "notifications"  # the durable consumer of the application (its notifications service)
DONE_BUCKET = "events_done"  # key-value: event ids the application has processed
FALLBACK_BUCKET = "events_fallback"  # key-value: event ids the gateway sent over its emergency path
MAX_AGE = 7 * 86400.0  # seconds a message stays in the stream
MAX_BYTES = 1024 ** 3  # bytes the stream may hold (the oldest go first)
DUPLICATE_WINDOW = 3600.0  # seconds JetStream keeps a message id (Nats-Msg-Id) against a second copy
VERSION = 1

CRITICAL, WARNING, INFO, LOG = "critical", "warning", "info", "log"
SEVERITIES = (CRITICAL, WARNING, INFO, LOG)

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # a source (one subject token) and an event id (a key-value key)
TEXT_MAX = 2000  # characters of a title, subject or type
SUMMARY_MAX = 20000
MESSAGE_MAX = 256 * 1024  # bytes of a message as JSON
LIST_MAX = 100  # details, links, actions


class InvalidEvent(ValueError):
    """A message that is no valid event."""


def subject(source: str) -> str:
    """The subject of a source's events: events.<source>."""
    if not NAME_RE.match(source or ""):
        raise InvalidEvent(f"invalid source {source!r} (letters, digits, '_' and '-', at most 64)")
    return f"{PREFIX}.{source}"


def source_of(subject_: str) -> str | None:
    """The source of a subject events.<source> (None for another subject)."""
    parts = (subject_ or "").split(".")
    if len(parts) == 2 and parts[0] == PREFIX and NAME_RE.match(parts[1]):
        return parts[1]
    return None


def new_id() -> str:
    return uuid.uuid4().hex


def _text(value, limit: int = TEXT_MAX) -> str:
    return "" if value is None else str(value)[:limit]


def _pairs(value, name: str) -> list[list[str]]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = list(value.items())
    if not isinstance(value, (list, tuple)):
        raise InvalidEvent(f"{name}: a list of [label, value] pairs")
    out = []
    for item in value[:LIST_MAX]:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise InvalidEvent(f"{name}: a list of [label, value] pairs")
        out.append([_text(item[0], 200), _text(item[1])])
    return out


def validate(msg: dict) -> dict:
    """The message as the stream keeps it (normalised: known fields, types, limits); raises InvalidEvent."""
    if not isinstance(msg, dict):
        raise InvalidEvent("an event is a JSON object")
    source = msg.get("source")
    subject(source)  # a valid source
    resolve = bool(msg.get("resolve"))
    type_ = _text(msg.get("type")).strip()
    title = _text(msg.get("title")).strip()
    key = msg.get("key")
    key = _text(key, 500).strip() or None if key is not None else None
    if resolve:
        if not key:
            raise InvalidEvent("resolving needs a key")
        type_, title = type_ or "resolved", title or key
    if not type_ or not title:
        raise InvalidEvent("an event needs a type and a title")
    severity = (msg.get("severity") or INFO).lower()
    if severity not in SEVERITIES:
        raise InvalidEvent(f"unknown severity {severity!r} (one of {', '.join(SEVERITIES)})")
    event_id = str(msg.get("id") or new_id())
    if not NAME_RE.match(event_id):
        raise InvalidEvent("invalid id (letters, digits, '_' and '-', at most 64)")
    try:
        ts = float(msg.get("ts") or time.time())
    except (TypeError, ValueError) as exc:
        raise InvalidEvent("ts: seconds since the epoch") from exc
    params, data = msg.get("params") or {}, msg.get("data") or {}
    if not isinstance(params, dict) or not isinstance(data, dict):
        raise InvalidEvent("params and data are JSON objects")
    actions = msg.get("actions") or []
    if not isinstance(actions, list) or not all(isinstance(a, dict) and a.get("name") for a in actions):
        raise InvalidEvent("actions: a list of {name, label, auto}")
    out = {
        "v": VERSION, "id": event_id, "ts": ts, "source": source, "type": type_, "severity": severity, "title": title,
        "subject": _text(msg.get("subject")), "summary": _text(msg.get("summary"), SUMMARY_MAX), "key": key,
        "params": {str(k): v for k, v in params.items()}, "details": _pairs(msg.get("details"), "details"),
        "links": _pairs(msg.get("links"), "links"),
        "actions": [{"name": _text(a["name"], 100), "label": _text(a.get("label") or a["name"], 200),
                     "auto": bool(a.get("auto"))} for a in actions[:LIST_MAX]],
        "data": data, "resolve": resolve,
    }
    if len(dumps(out)) > MESSAGE_MAX:
        raise InvalidEvent(f"the event is larger than {MESSAGE_MAX} bytes")
    return out


def make(source: str, type_: str, title: str, severity: str = INFO, key: str | None = None, subject: str = "",
         summary: str = "", params: dict | None = None, details=None, links=None, actions=None,
         data: dict | None = None, resolve: bool = False, id: str | None = None, ts: float | None = None) -> dict:
    """A valid message (see validate())."""
    return validate({"source": source, "type": type_, "title": title, "severity": severity, "key": key,
                     "subject": subject, "summary": summary, "params": params or {}, "details": details or [],
                     "links": links or [], "actions": actions or [], "data": data or {}, "resolve": resolve,
                     "id": id, "ts": ts})


def dumps(msg: dict) -> bytes:
    return json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode()


def loads(data: bytes) -> dict:
    try:
        found = json.loads(data)
    except (TypeError, ValueError) as exc:
        raise InvalidEvent("not JSON") from exc
    return validate(found)


# --- NATS ---------------------------------------------------------------------------------------------------------------
def nats_options(environ=None) -> dict:
    """{servers, user, password} from NATS_URL and NATS_EVENTS_USER / NATS_EVENTS_PASSWORD."""
    env = os.environ if environ is None else environ
    out = {"servers": [s.strip() for s in (env.get("NATS_URL") or "nats://127.0.0.1:4222").split(",") if s.strip()]}
    if env.get("NATS_EVENTS_USER"):
        out.update(user=env["NATS_EVENTS_USER"], password=env.get("NATS_EVENTS_PASSWORD", ""))
    return out


async def connect(timeout: float = 3.0, environ=None, **options):
    """A short connection for sending (no reconnects, quiet when it fails)."""
    import nats

    async def quiet(*_):
        pass

    # max_reconnect_attempts=1: nats-py gives up on each server after a second attempt (0 would try forever)
    params = dict(name="flaskspark-event", connect_timeout=timeout, max_reconnect_attempts=1, reconnect_time_wait=0.1,
                  allow_reconnect=False, disconnected_cb=quiet, reconnected_cb=quiet, error_cb=quiet,
                  inbox_prefix="_INBOX.events")
    servers = nats_options(environ)
    deadline = timeout * (2 * len(servers["servers"]) + 1)
    return await asyncio.wait_for(nats.connect(**{**params, **servers, **options}), deadline)


async def publish(nc, msg: dict, timeout: float = 3.0) -> bool:
    """Publish one message into the stream; True once JetStream has it (also when it had it already: a duplicate)."""
    ack = await nc.jetstream(timeout=timeout).publish(subject(msg["source"]), dumps(msg), timeout=timeout,
                                                      headers={"Nats-Msg-Id": msg["id"]})
    return ack is not None


async def ensure_stream(js, name: str = STREAM, max_age: float = MAX_AGE, max_bytes: int = MAX_BYTES,
                        replicas: int = 1) -> bool:
    """Create the stream when it is missing (an existing one is left as it is). True when it was created."""
    from nats.js.api import DiscardPolicy, RetentionPolicy, StorageType, StreamConfig
    from nats.js.errors import NotFoundError

    try:
        await js.stream_info(name)
        return False
    except NotFoundError:
        pass
    config = StreamConfig(name=name, subjects=[SUBJECTS], retention=RetentionPolicy.LIMITS, storage=StorageType.FILE,
                          max_age=max_age, max_bytes=max_bytes, discard=DiscardPolicy.OLD,
                          duplicate_window=DUPLICATE_WINDOW, num_replicas=max(1, replicas))
    try:
        await js.add_stream(config)
    except Exception:  # noqa: BLE001 - another process created it in between
        await js.stream_info(name)
        return False
    log.info("event stream %s created", name)
    return True


# --- the spool ------------------------------------------------------------------------------------------------------------
def spool_dir(environ=None) -> Path:
    env = os.environ if environ is None else environ
    if env.get("EVENT_SPOOL_DIR"):
        return Path(env["EVENT_SPOOL_DIR"]).expanduser()
    if env.get("STATE_DIRECTORY"):  # systemd StateDirectory=
        return Path(env["STATE_DIRECTORY"].split(":")[0]) / "spool"
    return Path("~/.local/state/flaskspark-event").expanduser()


class Spool:
    """Messages that wait for NATS: one file per message (<ts>-<id>.json), written atomically, oldest first. Several
    processes may share it: a message file is taken by renaming it before it is sent."""

    def __init__(self, directory: Path | str | None = None):
        self.dir = Path(directory) if directory is not None else spool_dir()

    def add(self, msg: dict) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{msg['ts']:017.6f}-{msg['id']}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(dumps(msg))
        os.replace(tmp, path)
        return path

    def files(self) -> list[Path]:
        try:
            return sorted(p for p in self.dir.iterdir() if p.suffix == ".json")
        except FileNotFoundError:
            return []

    def __len__(self) -> int:
        return len(self.files())

    def messages(self) -> list[dict]:
        out = []
        for path in self.files():
            try:
                out.append(loads(path.read_bytes()))
            except (OSError, InvalidEvent):
                continue
        return out

    async def flush(self, nc, timeout: float = 3.0) -> int:
        """Publish what waits, oldest first; stops at the first message NATS does not take. Returns how many went."""
        sent = 0
        for path in self.files():
            taken = path.with_suffix(".sending")
            try:
                os.replace(path, taken)
            except FileNotFoundError:
                continue  # another process took it
            try:
                msg = loads(taken.read_bytes())
            except (OSError, InvalidEvent) as exc:
                log.warning("event spool: %s dropped (%s)", path.name, exc)
                taken.unlink(missing_ok=True)
                continue
            try:
                await publish(nc, msg, timeout)
            except Exception:
                os.replace(taken, path)
                raise
            taken.unlink(missing_ok=True)
            sent += 1
        return sent


def post_to_gateway(msg: dict, url: str, token: str, timeout: float = 10.0) -> bool:
    """POST one message to the event gateway's generic endpoint (<url>/events/<source>); True when it took it."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(f"{url.rstrip('/')}/events/{msg['source']}", data=dumps(msg), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - an http(s) URL of the admin
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError) as exc:
        log.warning("event gateway: not reached (%s)", exc)
        return False


async def send_async(msg: dict, spool: Spool | None = None, environ=None, timeout: float = 3.0,
                     connect_options: dict | None = None) -> str:
    """Send one message: "nats" (published, the spool flushed before), "gateway" (posted to the event gateway) or
    "spooled" (kept for later). Raises OSError only when it can't be spooled either."""
    env = os.environ if environ is None else environ
    msg = validate(msg)
    spool = spool if spool is not None else Spool(spool_dir(env))
    try:
        nc = await connect(timeout, env, **(connect_options or {}))
    except Exception as exc:  # noqa: BLE001 - NATS not reachable
        log.info("NATS not reachable (%s)", exc)
    else:
        try:
            flushed = await spool.flush(nc, timeout)
            if flushed:
                log.info("event spool: %s sent", flushed)
            await publish(nc, msg, timeout)
            return "nats"
        except Exception as exc:  # noqa: BLE001 - no JetStream, no rights, timeout
            log.info("NATS did not take the event (%s)", exc)
        finally:
            try:
                await nc.close()
            except Exception:  # noqa: BLE001
                pass
    if env.get("EVENT_GATEWAY_URL") and env.get("EVENT_GATEWAY_TOKEN"):
        if await asyncio.to_thread(post_to_gateway, msg, env["EVENT_GATEWAY_URL"], env["EVENT_GATEWAY_TOKEN"]):
            return "gateway"
    spool.add(msg)
    return "spooled"


def send(msg: dict, spool: Spool | None = None, environ=None, timeout: float = 3.0) -> str:
    """send_async() from synchronous code (a script)."""
    return asyncio.run(send_async(msg, spool, environ, timeout))


async def flush_async(spool: Spool | None = None, environ=None, timeout: float = 3.0) -> int:
    """Publish what waits in the spool; returns how many went (raises when NATS is not reachable)."""
    spool = spool if spool is not None else Spool(spool_dir(environ))
    if not spool.files():
        return 0
    nc = await connect(timeout, environ)
    try:
        return await spool.flush(nc, timeout)
    finally:
        await nc.close()


# --- wrapping a run -------------------------------------------------------------------------------------------------------
# --- key-value, requests, answering ------------------------------------------------------------------------------------
async def kv_get(bucket: str, key: str, timeout: float = 3.0, environ=None) -> bytes | None:
    """An entry of a key-value bucket (None: no such key)."""
    from nats.js.errors import KeyNotFoundError

    nc = await connect(timeout, environ)
    try:
        kv = await nc.jetstream(timeout=timeout).key_value(bucket)
        try:
            entry = await kv.get(key)
        except KeyNotFoundError:
            return None
        return entry.value
    finally:
        await nc.close()


async def request(subject_: str, data: bytes, timeout: float = 10.0, environ=None) -> bytes:
    nc = await connect(3.0, environ)
    try:
        return (await nc.request(subject_, data, timeout=timeout)).data
    finally:
        await nc.close()


def _kv_command(args) -> int:
    try:
        value = asyncio.run(kv_get(args.bucket, args.key))
    except Exception as exc:  # noqa: BLE001 - NATS not reachable, no rights, no bucket
        if args.cache and args.cache.exists():
            print(f"NATS not reachable ({type(exc).__name__}): the copy of "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(args.cache.stat().st_mtime))}", file=sys.stderr)
            sys.stdout.write(args.cache.read_text())
            return 0
        print(f"NATS not reachable: {exc}", file=sys.stderr)
        return 1
    if value is None:
        print(f"{args.bucket}: no key {args.key}", file=sys.stderr)
        if args.cache:
            args.cache.unlink(missing_ok=True)
        return 3
    text = value.decode()
    if args.cache:
        args.cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = args.cache.with_suffix(args.cache.suffix + ".tmp")
        tmp.write_text(text)
        tmp.replace(args.cache)
    sys.stdout.write(text)
    return 0


def _request_command(args) -> int:
    try:
        answer = asyncio.run(request(args.subject, args.data.encode(), args.timeout))
    except Exception as exc:  # noqa: BLE001 - no responders, timeout, NATS not reachable
        print(f"no answer on {args.subject}: {type(exc).__name__} {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(answer.decode(errors="replace") + "\n")
    return 0


async def answer_with(cmd: list[str], data: bytes, timeout: float = 60.0) -> bytes:
    """The answer to one request: the command's stdout (JSON), else {"ok": false, "error": …}."""
    def fail(text: str) -> bytes:
        return json.dumps({"ok": False, "error": text}).encode()

    try:
        proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(data), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return fail(f"the handler took longer than {timeout:g} s")
    except OSError as exc:
        return fail(f"the handler did not start: {exc}")
    text = out.decode(errors="replace").strip()
    try:
        json.loads(text)
    except ValueError:
        tail = (err.decode(errors="replace").strip().splitlines() or [f"exit code {proc.returncode}"])[-1]
        return fail(f"the handler gave no answer: {tail}")
    return text.encode()


async def serve(subject_: str, cmd: list[str], queue: str = "", timeout: float = 60.0, environ=None,
                stop: asyncio.Event | None = None) -> None:
    """Answer the requests of a subject with a command until stopped (reconnects by itself)."""
    import nats

    async def on_request(msg):
        if msg.reply:
            await msg.respond(await answer_with(cmd, msg.data, timeout))

    async def on_error(exc):
        log.warning("NATS: %s", exc)

    nc = await nats.connect(name="flaskspark-event serve", max_reconnect_attempts=-1, reconnect_time_wait=2,
                            error_cb=on_error, inbox_prefix="_INBOX.events", **nats_options(environ))
    await nc.subscribe(subject_, queue=queue, cb=on_request)
    log.info("answering %s with %s", subject_, shlex.join(cmd))
    try:
        await (stop or asyncio.Event()).wait()
    finally:
        await nc.drain()


def run_command(command: list[str], tail: int = 20, echo=None) -> dict:
    """Run a command (its output passes through to `echo`, default stdout) and say how it went: {command, exit_code,
    started, ended, duration, output (its last `tail` lines)}."""
    echo = echo or sys.stdout
    lines: collections.deque[str] = collections.deque(maxlen=tail)
    started = time.time()
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   errors="replace")
    except OSError as exc:
        return {"command": shlex.join(command), "exit_code": 127, "started": started, "ended": time.time(),
                "duration": round(time.time() - started, 3), "output": str(exc)}
    for line in process.stdout:
        echo.write(line)
        echo.flush()
        lines.append(line.rstrip("\n"))
    code = process.wait()
    ended = time.time()
    return {"command": shlex.join(command), "exit_code": code, "started": started, "ended": ended,
            "duration": round(ended - started, 3), "output": "\n".join(lines)}


def duration_text(seconds: float) -> str:
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def run_event(source: str, type_: str, result: dict, name: str = "", key: str | None = None, subject: str = "",
              failed_severity: str = CRITICAL, success_severity: str = LOG) -> dict | None:
    """The message of a finished run: failed -> an event of failed_severity (with the key: a problem); succeeded ->
    with a key the problem is resolved, without one an event of success_severity ("none": nothing)."""
    from datetime import datetime

    name = name or result["command"].split(" ")[0].rsplit("/", 1)[-1]
    started = datetime.fromtimestamp(result["started"]).strftime("%Y-%m-%d %H:%M:%S")
    details = [(N_("Command"), result["command"]), (N_("Exit code"), result["exit_code"]), (N_("Started"), started),
               (N_("Duration"), duration_text(result["duration"]))]
    data = {k: result[k] for k in ("exit_code", "started", "ended", "duration")}
    params = {"name": name, "code": result["exit_code"], "duration": duration_text(result["duration"])}
    if result["exit_code"] != 0:
        return make(source, type_, N_("%(name)s failed"), severity=failed_severity, key=key, subject=subject,
                    summary=N_("Exit code %(code)s after %(duration)s."), params=params,
                    details=details + ([(N_("Output"), result["output"])] if result["output"] else []),
                    data={**data, "output": result["output"]})
    if key:
        return make(source, type_, N_("%(name)s finished"), key=key, subject=subject, resolve=True,
                    summary=N_("Finished after %(duration)s."), params=params, details=details, data=data)
    if success_severity == "none":
        return None
    return make(source, type_, N_("%(name)s finished"), severity=success_severity, subject=subject,
                summary=N_("Finished after %(duration)s."), params=params, details=details, data=data)


def run_events(source: str, type_: str, result: dict, name: str = "", key: str | None = None, subject: str = "",
               failed_severity: str = CRITICAL, success_severity: str = LOG) -> list[dict]:
    """The messages of a finished run (`flaskspark-event run`): run_event(), and for a good run with a key also the
    run itself (success_severity, without the key), so the run is counted (flaskspark.core.eventlog.jobs)."""
    first = run_event(source, type_, result, name=name, key=key, subject=subject, failed_severity=failed_severity,
                      success_severity=success_severity)
    msgs = [first] if first is not None else []
    if key and result["exit_code"] == 0 and success_severity != "none":
        msgs.append(run_event(source, type_, result, name=name, subject=subject, success_severity=success_severity))
    return msgs


# --- the command line -----------------------------------------------------------------------------------------------------
def _pair(text: str) -> tuple[str, str]:
    if "=" not in text:
        raise argparse.ArgumentTypeError(f"{text!r}: LABEL=VALUE")
    label, value = text.split("=", 1)
    return label.strip(), value


def _action(text: str) -> dict:
    """NAME=LABEL[:auto] (auto: the source allows it to run without asking)."""
    name, label = _pair(text)
    auto = label.endswith(":auto")
    return {"name": name, "label": label.removesuffix(":auto") or name, "auto": auto}


def _json_object(text: str) -> dict:
    try:
        found = json.loads(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not JSON: {exc}") from exc
    if not isinstance(found, dict):
        raise argparse.ArgumentTypeError("a JSON object")
    return found


def parser(dashed: bool = False) -> argparse.ArgumentParser:
    """dashed: the command came after "--" already (main()), the options may then follow the positionals."""
    p = argparse.ArgumentParser(prog="flaskspark-event",
                                description="Send events into the application's event stream (NATS JetStream); kept "
                                            "in a local spool while NATS is not reachable.")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    def common(q, title_required: bool):
        q.add_argument("--source", default=os.environ.get("EVENT_SOURCE"), required=not os.environ.get("EVENT_SOURCE"),
                       help="the source (default EVENT_SOURCE)")
        q.add_argument("--type", required=True, dest="type_", help="the type of event, e.g. backup.failed")
        q.add_argument("--title", required=title_required)
        q.add_argument("--key", help="a problem's key: the same key updates it, --resolve ends it")
        q.add_argument("--subject", default="", help="what it is about, e.g. a host")

    s = sub.add_parser("send", help="send one event")
    common(s, title_required=False)
    s.add_argument("--severity", default=INFO, choices=SEVERITIES)
    s.add_argument("--summary", default="")
    s.add_argument("--detail", action="append", type=_pair, default=[], metavar="LABEL=VALUE")
    s.add_argument("--link", action="append", type=_pair, default=[], metavar="LABEL=URL")
    s.add_argument("--data", type=_json_object, default={}, metavar="JSON")
    s.add_argument("--resolve", action="store_true", help="the problem of --key is over")
    s.add_argument("--action", action="append", type=_action, default=[], metavar="NAME=LABEL[:auto]",
                   help="an action of the event (a button where it is shown)")

    r = sub.add_parser("run", help="run a command and report how it went (exit code, duration, output)")
    common(r, title_required=False)
    r.add_argument("--failed-severity", default=CRITICAL, choices=SEVERITIES)
    r.add_argument("--success-severity", default=LOG, choices=(*SEVERITIES, "none"),
                   help="the event of a successful run (default log, none: no event; with --key besides the resolve)")
    r.add_argument("cmd", nargs="*" if dashed else argparse.REMAINDER, help="-- the command and its arguments")

    sub.add_parser("flush", help="send what waits in the spool")
    sub.add_parser("spool", help="list what waits in the spool")

    k = sub.add_parser("kv", help="print an entry of a key-value bucket")
    k.add_argument("bucket")
    k.add_argument("key")
    k.add_argument("--cache", type=Path, help="keep a copy here and print it while NATS can't be reached")
    q = sub.add_parser("request", help="send a NATS request and print the answer")
    q.add_argument("subject")
    q.add_argument("data", nargs="?", default="{}", help="the request (JSON, default {})")
    q.add_argument("--timeout", type=float, default=10.0)
    v = sub.add_parser("serve", help="answer the NATS requests of a subject with a command")
    v.add_argument("subject")
    v.add_argument("--queue", default="", help="a queue group (one of several instances answers)")
    v.add_argument("--timeout", type=float, default=60.0, help="seconds the command may take")
    v.add_argument("cmd", nargs="*" if dashed else argparse.REMAINDER, help="-- the command: the request on stdin, the answer on stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # everything after the first "--" is the command of run/serve; the options before it in any order (argparse's
    # REMAINDER would take options after a positional as part of the command)
    command = None
    if "--" in argv:
        at = argv.index("--")
        argv, command = argv[:at], argv[at + 1:]
    args = parser(dashed=command is not None).parse_args(argv)
    if command is not None and hasattr(args, "cmd"):
        args.cmd = command
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    spool = Spool()
    try:
        if args.command == "spool":
            for msg in spool.messages():
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(msg['ts']))}  {msg['source']}  "
                      f"{msg['severity']}  {msg['title']}{'  (resolve)' if msg['resolve'] else ''}")
            return 0
        if args.command == "flush":
            try:
                print(f"sent {asyncio.run(flush_async(spool))}, waiting {len(spool)}")
                return 0
            except Exception as exc:  # noqa: BLE001
                print(f"NATS not reachable: {exc}; waiting {len(spool)}", file=sys.stderr)
                return 1
        if args.command == "kv":
            return _kv_command(args)
        if args.command == "request":
            return _request_command(args)
        if args.command == "serve":
            cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
            if not cmd:
                print("serve: the command is missing (after --)", file=sys.stderr)
                return 2
            asyncio.run(serve(args.subject, cmd, queue=args.queue, timeout=args.timeout))
            return 0
        if args.command == "send":
            msg = make(args.source, args.type_, args.title or args.key or "", severity=args.severity, key=args.key,
                       subject=args.subject, summary=args.summary, details=args.detail, links=args.link,
                       actions=args.action, data=args.data, resolve=args.resolve)
            print(send(msg, spool))
            return 0
        cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
        if not cmd:
            print("run: the command is missing (after --)", file=sys.stderr)
            return 2
        result = run_command(cmd)
        for msg in run_events(args.source, args.type_, result, name=args.title or "", key=args.key,
                              subject=args.subject, failed_severity=args.failed_severity,
                              success_severity=args.success_severity):
            print(f"flaskspark-event: {send(msg, spool)}", file=sys.stderr)
        return result["exit_code"]
    except InvalidEvent as exc:
        print(f"invalid event: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"event lost, the spool is not writable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
