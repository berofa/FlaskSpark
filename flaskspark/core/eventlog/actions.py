"""Actions of events through signed links (flaskspark.core.eventlog): a button in a channel outside the application
(ntfy, mail) carries a link with a token; the token names the event and the action, expires and works once.

    token = actions.sign(event.id, "shutdown")          # into the link
    result = actions.use(token, user_id=None)          # the link was opened: check, mark used, run the handler

The handler of an action is registered by the module that offers it (register(name, handler, label)); it gets the
event and returns a short text for the person. Running it where the work happens (e.g. over NATS at the source) is the
handler's business. registered() lists the actions with a handler (the rules on «Profile › Notifications» offer a mode
for each of them).

Modes per rule (flaskspark.core.eventlog.subscriptions.Rule.actions): BUTTON (a signed link in the message, the
default), AUTO (run_auto(): when a rule delivers the event, once per event and action, recorded in
core_event_action_runs; the result goes into the event's data["action_runs"]), OFF.

Token: base64url(JSON {e, a, x, n}) + "." + base64url(HMAC-SHA256), with flaskspark.core.secrets.signing_key("eventlog")
(APP_SECRET_KEY, or APP_SECRET_KEY_EVENTLOG). n is a random nonce: a used one is stored (core_event_action_uses).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from .. import db, secrets
from .model import Event

SECRET_NAME = "eventlog"
AUTO, BUTTON, OFF = "auto", "button", "off"
MODES = (AUTO, BUTTON, OFF)
VALID_FOR = 24 * 3600.0  # seconds a link works by default
KEEP_USED = 7 * 24 * 3600.0  # used nonces are kept this long (longer than any link is valid)

_handlers: dict[str, Callable[[Event, int | None], str]] = {}
_labels: dict[str, str] = {}


class ActionError(Exception):
    """A link that does not work: forged, expired, used, its event gone, or no handler for its action."""


@dataclass
class ActionRequest:
    event_id: str
    action: str
    expires: float
    nonce: str


def register(name: str, handler: Callable[[Event, int | None], str], label: str | None = None) -> None:
    """The handler of an action: handler(event, user_id) -> text for the person (raises to refuse). label: how the
    action is named on the page of the rules (an English source text; default: the name)."""
    _handlers[name] = handler
    _labels[name] = label or name


def registered() -> dict[str, str]:
    """The actions with a handler: name -> label (an English source text), by name."""
    return {name: _labels.get(name, name) for name in sorted(_handlers)}


def handler(name: str) -> Callable | None:
    return _handlers.get(name)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sig(payload: str, key: bytes | None) -> str:
    return _b64(hmac.new(key or secrets.signing_key(SECRET_NAME), payload.encode(), hashlib.sha256).digest())


def sign(event_id: str, action: str, valid_for: float = VALID_FOR, now: float | None = None,
         key: bytes | None = None) -> str:
    """A token for running `action` on the event, valid for `valid_for` seconds, once."""
    payload = _b64(json.dumps({"e": event_id, "a": action, "x": round((now or time.time()) + valid_for),
                               "n": uuid.uuid4().hex}, separators=(",", ":")).encode())
    return f"{payload}.{_sig(payload, key)}"


def verify(token: str, now: float | None = None, key: bytes | None = None) -> ActionRequest:
    """The request of a token; ActionError when it is forged or expired (not whether it was used: use())."""
    try:
        payload, sig = token.split(".", 1)
    except ValueError as exc:
        raise ActionError("not a token") from exc
    if not hmac.compare_digest(sig, _sig(payload, key)):
        raise ActionError("signature does not match")
    try:
        data = json.loads(_unb64(payload))
        request = ActionRequest(str(data["e"]), str(data["a"]), float(data["x"]), str(data["n"]))
    except (ValueError, KeyError, TypeError) as exc:
        raise ActionError("not a token") from exc
    if (now or time.time()) > request.expires:
        raise ActionError("expired")
    return request


def use(token: str, user_id: int | None = None, now: float | None = None, key: bytes | None = None,
        url: str | None = None) -> str:
    """Run the action of a link: verify it, mark it used (a second use fails), call the handler. Returns its text."""
    from ..models import EventActionUse
    from .store import get

    now = now or time.time()
    request = verify(token, now, key)
    run = _handlers.get(request.action)
    if run is None:
        raise ActionError(f"no handler for the action {request.action!r}")
    event = get(request.event_id, url)
    if event is None:
        raise ActionError("the event is gone")
    try:
        with db.for_module(db.CORE, url).session() as s:
            s.execute(db.delete(EventActionUse).where(EventActionUse.used < now - KEEP_USED))
            s.add(EventActionUse(nonce=request.nonce, event_id=request.event_id, action=request.action, used=now,
                                 user_id=user_id))
    except db.IntegrityError as exc:
        raise ActionError("already used") from exc
    return run(event, user_id)


def run(event_id: str, action: str, user_id: int | None = None, key: bytes | None = None,
        url: str | None = None) -> str:
    """Run an action of an event from inside the application (a button on a page; the caller checks the user's
    rights): like a link used at once, recorded the same way. Raises ActionError."""
    from .store import get

    event = get(event_id, url)
    if event is None:
        raise ActionError("the event is gone")
    if action not in {a.name for a in event.actions}:
        raise ActionError(f"the event has no action {action!r}")
    return use(sign(event_id, action, valid_for=60, key=key), user_id, key=key, url=url)


@dataclass
class AutoRun:
    """An action a rule ran automatically: ok and the handler's text (or the error)."""

    action: str
    ok: bool
    result: str


def run_auto(event: Event, action: str, user_id: int | None = None, rule_id: int | None = None,
             now: float | None = None, url: str | None = None) -> AutoRun | None:
    """Run an action of an event automatically, once per event and action (whoever's rule asks first: the row in
    core_event_action_runs decides; None when it ran or runs already). The result (or the error) is recorded there and
    in the event's data["action_runs"]. Never raises for the handler's errors."""
    import logging

    from ..models import EventActionRun
    from .store import note_action

    log = logging.getLogger(__name__)
    now = now or time.time()
    try:
        with db.for_module(db.CORE, url).session() as s:
            s.add(EventActionRun(event_id=event.id, action=action, ts=now, user_id=user_id, rule_id=rule_id))
    except db.IntegrityError:
        return None
    run = _handlers.get(action)
    if run is None:
        ok, result = False, f"no handler for the action {action!r}"
    else:
        try:
            ok, result = True, str(run(event, user_id) or "")
        except Exception as exc:  # noqa: BLE001 - the error is the result
            ok, result = False, str(exc) or type(exc).__name__
    (log.info if ok else log.warning)("event %s: action %s ran automatically (rule %s): %s", event.id, action, rule_id,
                                      result)
    with db.for_module(db.CORE, url).session() as s:
        row = s.get(EventActionRun, (event.id, action))
        if row is not None:
            row.ok, row.result = ok, result[:500]
    try:
        note_action(event.id, {"action": action, "ts": now, "ok": ok, "result": result[:500], "user_id": user_id,
                               "rule_id": rule_id, "auto": True}, url=url)
    except Exception as exc:  # noqa: BLE001 - the run is recorded; only the note is missing
        log.warning("event %s: action %s not noted in the event (%s)", event.id, action, exc)
    return AutoRun(action, ok, result)


def runs(event_id: str, url: str | None = None) -> list[dict]:
    """The automatic runs of an event's actions: [{action, ts, user_id, rule_id, ok, result}]."""
    from ..models import EventActionRun

    with db.for_module(db.CORE, url).session() as s:
        return [{"action": r.action, "ts": r.ts, "user_id": r.user_id, "rule_id": r.rule_id, "ok": r.ok,
                 "result": r.result}
                for r in s.scalars(db.select(EventActionRun).where(EventActionRun.event_id == event_id)
                                   .order_by(EventActionRun.ts))]
