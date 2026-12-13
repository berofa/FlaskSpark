"""The kinds of a user's own notification channels (flaskspark.core.eventlog.subscriptions): what a user may add on
«Profile › Notifications», its fields, and how a stored channel becomes a NotificationChannel (flaskspark.core.notify).

Built in:

- ntfy: an ntfy server and topic, an access token optional (kept encrypted) -> notify.NtfyChannel.
- mail: an address; sent over the application's SMTP account (Module.APP_ACCOUNT_TYPES of the core: «Settings ›
  Accounts»). Offered only while such an account is active; without it existing mail channels are skipped.
- toast: a message in the user's open pages (flaskspark.core.events: ev.user.<id>.notify), delivered at once, never
  queued; nothing reaches a user without an open page.
- webpush: a browser's push subscription (flaskspark.core.eventlog.webpush), one per device, added on the page with
  «Enable on this device»; shown by the service worker also without an open page.

A module adds a kind in Module.register() (the built-in kinds are registered the same way):

    channels.register(channels.ChannelKind(
        "signal", N_("Signal"),
        fields=(channels.ChannelField("number", N_("Number")),
                channels.ChannelField("group", N_("Group"), channels.SELECT, options=lambda cfg: groups(cfg)),
                channels.ChannelField("api_key", N_("API key"), channels.PASSWORD)),
        secret="api_key",                                     # kept encrypted, never shown back
        send=lambda channel, entry, title: post(channel.settings["number"], title or entry["title"], channel.secret),
        test=None))                                           # default: the test message through send/build

- build(UserChannel) -> a NotificationChannel, or send(UserChannel, entry, title) for a plain function (one of them).
- fields: ChannelField(key, label, kind, required, placeholder, max_length, options, check, help); kind SELECT takes
  options: (value, label) pairs or a function cfg -> pairs, computed when the page is rendered and when a value is
  checked; HIDDEN is never shown in a form (set by a script, e.g. the browser's push subscription).
- test(UserChannel, entry): how «Send test» reaches the channel (default: the same way as a message).
- add_template: a template of its own on the page instead of the generic form (e.g. a button that asks the browser).
- available(cfg): may the kind be used now (else it is not offered and its channels are skipped).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from email.message import EmailMessage

from .. import notify
from ..module import N_

log = logging.getLogger(__name__)

SECRET_NAME = "notify"  # flaskspark.core.secrets.for_module(): APP_SECRET_KEY_NOTIFY, else APP_SECRET_KEY
TEXT, URL, EMAIL, PASSWORD, SELECT, HIDDEN = "text", "url", "email", "password", "select", "hidden"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ChannelError(ValueError):
    """A setting of a channel that does not fit; template and params: the English source text for gettext."""

    def __init__(self, template: str, **params):
        self.template, self.params = template, params
        super().__init__(template % params if params else template)


Options = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ChannelField:
    """A field of a kind: key, label (an English source text), kind (text, url, email, password, select, hidden),
    required, placeholder, max_length, options (select: (value, label) pairs or a function cfg -> pairs, labels English
    source texts), check (value -> the cleaned value, raises ChannelError), help (an English source text)."""

    key: str
    label: str
    kind: str = TEXT
    required: bool = True
    placeholder: str = ""
    max_length: int = 300
    options: Options | Callable[[object], object] = ()
    check: Callable[[str], str] | None = None
    help: str = ""

    def choices(self, cfg=None) -> list[tuple[str, str]]:
        """The options of a select now ([] when they can't be computed: logged)."""
        found = self.options
        if callable(found):
            if cfg is None:
                from .. import config

                cfg = config.load()
            try:
                found = found(cfg)
            except Exception as exc:  # noqa: BLE001 - e.g. a service that is down: no options now
                log.warning("notification channel field %s: no options (%s)", self.key, exc)
                return []
        return [(str(value), str(label)) for value, label in (found or ())]

    def clean(self, value, cfg=None) -> str:
        text = "" if value is None else str(value).strip()
        if not text:
            if self.required:
                raise ChannelError(N_("%(label)s is missing."), label=self.label)
            return ""
        if len(text) > self.max_length:
            raise ChannelError(N_("%(label)s is too long."), label=self.label)
        if self.kind == URL and not re.match(r"^https?://[^\s/]+", text):
            raise ChannelError(N_("%(label)s must start with http:// or https://."), label=self.label)
        if self.kind == EMAIL and not EMAIL_RE.match(text):
            raise ChannelError(N_("%(label)s is not a valid e-mail address."), label=self.label)
        if self.kind == SELECT and text not in {v for v, _label in self.choices(cfg)}:
            raise ChannelError(N_("%(label)s: choose one of the options."), label=self.label)
        if self.check is not None:
            text = self.check(text)
        return text


@dataclass(frozen=True)
class UserChannel:
    """A user's stored channel, as the kinds build it: its settings and its secret (decrypted on access)."""

    id: int
    user_id: int
    kind: str
    name: str
    settings: dict
    enabled: bool = True
    tested: float | None = None
    test_error: str | None = None
    secret_enc: str | None = field(default=None, repr=False)

    @property
    def secret(self) -> str:
        """The secret field in plain text ("" without; flaskspark.core.secrets.SecretKeyError when the key changed)."""
        if not self.secret_enc:
            return ""
        from .. import secrets

        return secrets.for_module(SECRET_NAME).decrypt(self.secret_enc)


def _always(cfg) -> bool:
    return True


class SentBy(notify.NotificationChannel):
    """A NotificationChannel around a kind's plain send(UserChannel, entry, title) function."""

    def __init__(self, kind: ChannelKind, channel: UserChannel):
        self.kind, self.render_kind = kind.key, kind.render_kind
        self.channel, self._send = channel, kind.send

    def deliver(self, entry: dict, title: str | None = None) -> None:
        self._send(self.channel, entry, title)


@dataclass(frozen=True)
class ChannelKind:
    """A kind of user channel. build(UserChannel) -> a NotificationChannel, or send(UserChannel, entry, title) (one of
    them). secret: the key of the field kept encrypted (never shown back). immediate: delivered at once in the process
    that reports (not queued). available(cfg): may it be used now (else it is not offered and its channels are
    skipped). test(UserChannel, entry): how «Send test» reaches it (default: like a message). add_template: a template
    of its own for adding a channel on the page (instead of the generic form); it gets `kind` and `cfg`."""

    key: str
    label: str
    build: Callable[[UserChannel], notify.NotificationChannel] | None = None
    fields: tuple[ChannelField, ...] = ()
    secret: str | None = None
    render_kind: str = "text"
    immediate: bool = False
    available: Callable[[object], bool] = _always
    icon: str = "bell"
    send: Callable[[UserChannel, dict, str | None], None] | None = None
    test: Callable[[UserChannel, dict], None] | None = None
    add_template: str | None = None

    def __post_init__(self):
        if not self.key or len(self.key) > 32 or not re.match(r"^[a-z0-9_.-]+$", self.key):
            raise ValueError(f"a channel kind's key is 1 to 32 of a-z, 0-9, _ . - (not {self.key!r})")
        if (self.build is None) == (self.send is None):
            raise ValueError(f"channel kind {self.key}: give build or send (one of them)")
        if self.secret is not None and self.secret not in {f.key for f in self.fields}:
            raise ValueError(f"channel kind {self.key}: the secret {self.secret!r} is not one of its fields")

    def channel(self, channel: UserChannel) -> notify.NotificationChannel:
        """The NotificationChannel of a stored channel of this kind."""
        return self.build(channel) if self.build is not None else SentBy(self, channel)

    def form_fields(self) -> tuple[ChannelField, ...]:
        """The fields a form shows (not the hidden ones)."""
        return tuple(f for f in self.fields if f.kind != HIDDEN)

    def clean(self, data: dict, previous: dict | None = None, cfg=None) -> tuple[dict, str | None]:
        """The settings (without the secret) and the secret (None: keep the stored one) of the form's data."""
        settings, secret = {}, None
        for f in self.fields:
            if f.key == self.secret:
                value = f.clean(data.get(f.key), cfg) if str(data.get(f.key) or "").strip() else ""
                secret = value or None
                continue
            raw = data.get(f.key, (previous or {}).get(f.key))
            settings[f.key] = f.clean(raw, cfg)
        return settings, secret

    def usable(self, cfg) -> bool:
        try:
            return bool(self.available(cfg))
        except Exception as exc:  # noqa: BLE001 - e.g. the tables before the migration
            log.warning("notification channel kind %s: not available (%s)", self.key, exc)
            return False


# --- toast: the user's open pages -------------------------------------------------------------------------------------
TOAST_TOPIC = "notify"  # events.emit topic: ev.user.<id>.notify


class ToastChannel(notify.NotificationChannel):
    """A message in the user's open pages (the layout's script shows it as a toast)."""

    kind = "toast"
    render_kind = "text"

    def __init__(self, user_id: int):
        self.user_id = user_id

    def deliver(self, entry: dict, title: str | None = None) -> None:
        from .. import events

        events.emit(TOAST_TOPIC, user_id=self.user_id, title=title or entry["title"], message=entry.get("message", ""),
                    priority=entry.get("priority") or notify.DEFAULT, severity=entry.get("severity") or "",
                    click=entry.get("click") or "")


# --- mail: over the application's SMTP account ------------------------------------------------------------------------
def smtp_account(cfg=None):
    """The application's active SMTP account (Settings › Accounts), None without."""
    from .. import accounts, db

    return accounts.for_module(db.CORE, cfg).app_account("smtp")


class MailChannel(notify.NotificationChannel):
    """A plain text mail to an address, sent over the application's SMTP account (same encryption as its test:
    SSL/TLS, STARTTLS or none)."""

    kind = "mail"
    render_kind = "mail"

    def __init__(self, address: str, account=None, timeout: float = 30.0):
        self.address, self.timeout = address, timeout
        self._account = account

    def account(self):
        return self._account if self._account is not None else smtp_account()

    def message(self, entry: dict, title: str | None, sender: str) -> EmailMessage:
        lines = [entry.get("message") or ""]
        buttons = entry.get("buttons") or []
        if buttons:
            lines += [""] + [f"{b['label']}: {b['url']}" for b in buttons]
        if entry.get("click"):
            lines += ["", entry["click"]]
        msg = EmailMessage()
        msg["Subject"] = title or entry["title"]
        msg["From"] = sender
        msg["To"] = self.address
        msg.set_content("\n".join(lines).strip() + "\n")
        return msg

    def deliver(self, entry: dict, title: str | None = None) -> None:
        import smtplib

        from ..accounts.types import SSL, STARTTLS, _tls_context

        account = self.account()
        if account is None:
            raise notify.Undeliverable("no SMTP account of the application")
        s = account.settings
        sender = s.get("from") or s.get("address") or account.username
        msg = self.message(entry, title, sender)
        if s.get("security", SSL) == SSL:
            conn = smtplib.SMTP_SSL(s["host"], int(s["port"]), timeout=self.timeout, context=_tls_context())
        else:
            conn = smtplib.SMTP(s["host"], int(s["port"]), timeout=self.timeout)
            if s.get("security") == STARTTLS:
                conn.starttls(context=_tls_context())
        try:
            if account.username:
                conn.login(account.username, account.password)
            conn.send_message(msg)
        except smtplib.SMTPRecipientsRefused as exc:
            raise notify.Undeliverable(f"the server refused {self.address}") from exc
        except smtplib.SMTPResponseException as exc:
            if 500 <= exc.smtp_code < 600 and not isinstance(exc, smtplib.SMTPAuthenticationError):
                raise notify.Undeliverable(f"the server refused the mail ({exc.smtp_code})") from exc
            raise
        finally:
            try:
                conn.quit()
            except Exception:  # noqa: BLE001 - closing only
                pass


def _mail_available(cfg) -> bool:
    return smtp_account(cfg) is not None


# --- the registry -----------------------------------------------------------------------------------------------------
_kinds: dict[str, ChannelKind] = {}


def register(kind: ChannelKind) -> ChannelKind:
    """A kind of user channel (the core's own, or a module's in Module.register()); the same key again replaces it."""
    if not isinstance(kind, ChannelKind):
        raise TypeError("a ChannelKind is needed")
    _kinds[kind.key] = kind
    return kind


def unregister(key: str) -> None:
    """Take a kind away again (its stored channels stay, skipped as not available)."""
    _kinds.pop(key, None)


BUILTIN = (
    ChannelKind("ntfy", N_("ntfy"), icon="phone",
                fields=(ChannelField("url", N_("Server"), URL, placeholder="https://ntfy.sh"),
                        ChannelField("topic", N_("Topic"), max_length=100),
                        ChannelField("token", N_("Access token (optional)"), PASSWORD, required=False)),
                secret="token", render_kind="ntfy",
                build=lambda c: notify.NtfyChannel(c.settings["url"], c.settings["topic"], c.secret)),
    ChannelKind("mail", N_("E-mail"), icon="envelope",
                fields=(ChannelField("address", N_("Address"), EMAIL, placeholder="name@example.org", max_length=200),),
                render_kind="mail", available=_mail_available,
                build=lambda c: MailChannel(c.settings["address"])),
    ChannelKind("toast", N_("In the application"), icon="window", render_kind="text", immediate=True,
                build=lambda c: ToastChannel(c.user_id)),
)

for _builtin in BUILTIN:
    register(_builtin)


def _register_webpush() -> None:
    from . import webpush

    register(webpush.KIND)


_register_webpush()


def kinds() -> dict[str, ChannelKind]:
    return dict(_kinds)


def get(key: str) -> ChannelKind | None:
    return _kinds.get(key)


def available(cfg=None) -> dict[str, ChannelKind]:
    """The kinds that may be used now (offered on the page)."""
    if cfg is None:
        from .. import config

        cfg = config.load()
    return {k: kind for k, kind in _kinds.items() if kind.usable(cfg)}
