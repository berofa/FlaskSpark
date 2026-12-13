"""Browser push (Web Push) as a kind of user channel (flaskspark.core.eventlog.channels): a browser on a device
subscribes with the Push API («Enable on this device» on «Profile › Notifications»), the subscription is kept as one
channel of the user (encrypted like every channel secret), and a message reaches the device through its browser's push
service, shown by the service worker (/sw.js, flaskspark/notify-sw.js) also when no page of the application is open.

- VAPID: the application's key pair is made once and kept in core_notify_keys (name "webpush"; the private key
  encrypted with flaskspark.core.secrets, module "notify": APP_SECRET_KEY_NOTIFY, else APP_SECRET_KEY), so every
  process and every host of the application signs with the same key. public_key() is what the browser subscribes with.
  The VAPID subject (a contact for the push services): config.yaml `notifications.webpush_subject` ("mailto:…" or an
  https URL), else `eventlog.base_url` when it is https, else "mailto:webpush@localhost" (some push services refuse
  that one: set the subject).
- One channel per device: the same subscription (its endpoint) again updates the channel; a device that another user
  had enabled is moved to the user who enables it now (the old user's channel is removed).
- A subscription the push service no longer knows (404, 410) switches the channel off (test_error says why); enabling
  on the device again switches it back on.
- Needs pywebpush (in FlaskSpark's extra "core"); without it the kind is not offered.

The message (JSON, at most about 3 KB): {title, body, url (where a click leads: the event's link, else the Notifier's
`click`, else "/"), tag (the event's id: a newer message of the same event replaces it), severity, ts, actions
[{action, title, url}] (signed action links, run by the service worker with a POST)}.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time

from .. import db, notify
from ..module import N_
from . import render
from .channels import HIDDEN, ChannelError, ChannelField, ChannelKind, UserChannel

log = logging.getLogger(__name__)

KEY_NAME = "webpush"  # the row of core_notify_keys
SECRET_NAME = "notify"
TTL = 24 * 3600  # seconds a push service keeps a message for a device that is offline
MAX_PAYLOAD = 3000  # bytes of the JSON (push services take about 4 KB after encryption)
DEFAULT_SUBJECT = "mailto:webpush@localhost"
SERVICE_WORKER = "/sw.js"
TEMPLATE = "flaskspark/notify-webpush.html"

render.register("webpush", render.Limits(text_bytes=1500, buttons=2))


def installed() -> bool:
    """pywebpush is there."""
    try:
        import py_vapid  # noqa: F401
        import pywebpush  # noqa: F401
    except ImportError:
        return False
    return True


# --- VAPID keys -------------------------------------------------------------------------------------------------------
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _box():
    from .. import secrets

    return secrets.for_module(SECRET_NAME)


def _public_of(vapid) -> str:
    from cryptography.hazmat.primitives import serialization

    return _b64(vapid.public_key.public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint))


def _key_row(url: str | None = None):
    """The application's VAPID key pair (public key, encrypted private PEM): made and stored the first time."""
    from py_vapid import Vapid

    from ..models import NotifyKey

    with db.for_module(db.CORE, url).session() as s:
        row = s.get(NotifyKey, KEY_NAME)
        if row is not None:
            return row.public, row.secret
    vapid = Vapid()
    vapid.generate_keys()
    public, secret = _public_of(vapid), _box().encrypt(vapid.private_pem().decode())
    try:
        with db.for_module(db.CORE, url).session() as s:
            s.add(NotifyKey(name=KEY_NAME, public=public, secret=secret, created=time.time()))
        log.info("web push: a new VAPID key pair was made")
        return public, secret
    except db.IntegrityError:  # another process was quicker: its pair
        with db.for_module(db.CORE, url).session() as s:
            row = s.get(NotifyKey, KEY_NAME)
            return row.public, row.secret


def public_key(url: str | None = None) -> str:
    """The application server key the browsers subscribe with (base64url, uncompressed P-256 point)."""
    return _key_row(url)[0]


def vapid(url: str | None = None):
    """The private key as a py_vapid.Vapid (flaskspark.core.secrets.SecretKeyError when the key text changed)."""
    from py_vapid import Vapid

    return Vapid.from_pem(_box().decrypt(_key_row(url)[1]).encode())


def subject(cfg=None) -> str:
    """The VAPID subject: notifications.webpush_subject, else an https eventlog.base_url, else DEFAULT_SUBJECT."""
    if cfg is None:
        from .. import config

        cfg = config.load()
    own = str((cfg.section("notifications") or {}).get("webpush_subject") or "").strip()
    if own:
        return own
    base = str((cfg.section("eventlog") or {}).get("base_url") or "").strip().rstrip("/")
    return base if base.startswith("https://") else DEFAULT_SUBJECT


# --- subscriptions ----------------------------------------------------------------------------------------------------
def endpoint_hash(endpoint: str) -> str:
    """What identifies a device's subscription in the settings (the endpoint itself stays in the secret)."""
    return hashlib.sha256(endpoint.encode()).hexdigest()


def clean_subscription(value) -> str:
    """A browser's PushSubscription (toJSON(): {endpoint, keys: {p256dh, auth}}; a dict or its JSON) as compact JSON,
    checked; ChannelError when it is none."""
    data = value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except ValueError:
            data = None
    keys = data.get("keys") if isinstance(data, dict) else None
    endpoint = data.get("endpoint") if isinstance(data, dict) else None
    if (not isinstance(endpoint, str) or not endpoint.startswith("https://") or not isinstance(keys, dict)
            or not all(isinstance(keys.get(k), str) and keys.get(k) for k in ("p256dh", "auth"))):
        raise ChannelError(N_("This is not a push subscription of a browser."))
    return json.dumps({"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}},
                      separators=(",", ":"))


def _check_hash(value: str) -> str:
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ChannelError(N_("This is not a push subscription of a browser."))
    return value


def enable(user_id: int, subscription, name: str = "", cfg=None, url: str | None = None) -> tuple[UserChannel, bool]:
    """Keep a device's subscription as the user's channel: (channel, created). The same subscription again updates and
    switches on the user's channel; another user's channel of it is removed (the device is this user's now)."""
    from ..models import NotifyChannel
    from . import subscriptions

    clean = clean_subscription(subscription)
    digest = endpoint_hash(json.loads(clean)["endpoint"])
    settings = {"subscription": clean, "endpoint": digest}
    mine, others = None, []
    with db.for_module(db.CORE, url).session() as s:
        for row in s.scalars(db.select(NotifyChannel).where(NotifyChannel.kind == KIND.key)):
            if (row.settings or {}).get("endpoint") != digest:
                continue
            if row.user_id == user_id and mine is None:
                mine = row.id
            else:
                others.append((row.user_id, row.id))
    for other_user, other_id in others:
        log.info("web push: a device moved from user %s to user %s", other_user, user_id)
        subscriptions.delete_channel(other_user, other_id, url)
    if mine is not None:
        return subscriptions.update_channel(user_id, mine, name=name or None, settings=settings, enabled=True,
                                            url=url), False
    return subscriptions.add_channel(user_id, KIND.key, name, settings, cfg, url), True


def disable(user_id: int, endpoint: str, url: str | None = None) -> bool:
    """Remove the user's channel of a device (its endpoint hash); False when there is none."""
    from . import subscriptions

    for channel in subscriptions.channels_of(user_id, url):
        if channel.kind == KIND.key and channel.settings.get("endpoint") == endpoint:
            subscriptions.delete_channel(user_id, channel.id, url)
            return True
    return False


# --- the channel ------------------------------------------------------------------------------------------------------
def urgency(priority: int) -> str:
    """The Urgency header (RFC 8030) of a message's priority."""
    return "high" if priority >= notify.HIGH else "normal" if priority == notify.DEFAULT else "low"


def payload(entry: dict, title: str | None = None) -> str:
    """The JSON a device gets (at most MAX_PAYLOAD bytes: the text is cut first)."""
    data = {"title": title or entry["title"], "body": entry.get("message") or "", "url": entry.get("click") or "/",
            "tag": entry.get("event_id") or "", "severity": entry.get("severity") or "", "ts": entry.get("ts"),
            "actions": [{"action": f"a{n}", "title": b["label"], "url": b["url"]}
                        for n, b in enumerate(entry.get("buttons") or [])]}
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    while len(text.encode()) > MAX_PAYLOAD and data["body"]:
        room = len(data["body"].encode()) - (len(text.encode()) - MAX_PAYLOAD) - 16
        data["body"] = render.cut(data["body"], room) if room > 16 else ""
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return text


class WebPushChannel(notify.NotificationChannel):
    """A device's browser: the message through its push service (pywebpush), signed with the application's VAPID key."""

    kind = "webpush"
    render_kind = "webpush"

    def __init__(self, channel: UserChannel, send=None, cfg=None, timeout: float = 15.0):
        self.channel, self.timeout, self.cfg = channel, timeout, cfg
        self._send = send

    def deliver(self, entry: dict, title: str | None = None) -> None:
        from pywebpush import WebPushException, webpush

        info = json.loads(self.channel.secret)
        send = self._send or webpush
        try:
            send(subscription_info=info, data=payload(entry, title), vapid_private_key=vapid(),
                 vapid_claims={"sub": subject(self.cfg)}, ttl=TTL, timeout=self.timeout,
                 headers={"Urgency": urgency(int(entry.get("priority") or notify.DEFAULT))})
        except WebPushException as exc:
            code = getattr(exc.response, "status_code", None)
            if code in (404, 410):
                from . import subscriptions

                subscriptions.disable_channel(self.channel.id, f"the browser's subscription expired ({code})")
                raise notify.Undeliverable(f"the browser's subscription expired ({code})") from exc
            if code is not None and 400 <= code < 500 and code != 429:
                raise notify.Undeliverable(f"the push service refused the message ({code})") from exc
            raise


KIND = ChannelKind(
    "webpush", N_("Browser on this device"), icon="window", render_kind="webpush", available=lambda cfg: installed(),
    fields=(ChannelField("subscription", N_("Subscription"), HIDDEN, max_length=4000, check=clean_subscription),
            ChannelField("endpoint", N_("Device"), HIDDEN, max_length=64, check=_check_hash)),
    secret="subscription", add_template=TEMPLATE, build=lambda c: WebPushChannel(c))
