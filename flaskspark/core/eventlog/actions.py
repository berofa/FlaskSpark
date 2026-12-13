"""Actions of events through signed links (flaskspark.core.eventlog): a button in a channel outside the application
(ntfy, mail) carries a link with a token; the token names the event and the action, expires and works once.

    token = actions.sign(event.id, "shutdown")          # into the link
    result = actions.use(token, user_id=None)          # the link was opened: check, mark used, run the handler

The handler of an action is registered by the module that offers it (register(name, handler)); it gets the event and
returns a short text for the person. Running it where the work happens (e.g. over NATS at the source) is the
handler's business.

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
VALID_FOR = 24 * 3600.0  # seconds a link works by default
KEEP_USED = 7 * 24 * 3600.0  # used nonces are kept this long (longer than any link is valid)

_handlers: dict[str, Callable[[Event, int | None], str]] = {}


class ActionError(Exception):
    """A link that does not work: forged, expired, used, its event gone, or no handler for its action."""


@dataclass
class ActionRequest:
    event_id: str
    action: str
    expires: float
    nonce: str


def register(name: str, handler: Callable[[Event, int | None], str]) -> None:
    """The handler of an action: handler(event, user_id) -> text for the person (raises to refuse)."""
    _handlers[name] = handler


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
