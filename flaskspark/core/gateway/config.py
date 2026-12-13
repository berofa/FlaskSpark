"""The event gateway's configuration: environment variables only (a systemd EnvironmentFile, a container's
environment), no config.yaml, no database.

    EVENT_GATEWAY_HOST                 address to listen on (default 0.0.0.0)
    EVENT_GATEWAY_PORT                 port (default 8190)
    EVENT_GATEWAY_TOKEN_<SOURCE>       the token of a source (e.g. EVENT_GATEWAY_TOKEN_ALERTMANAGER); the source is
                                       the rest of the name in lower case
    EVENT_GATEWAY_ADAPTER_<SOURCE>     its adapter: generic, alertmanager, proxmox, komodo (default: the source's
                                       name when it is one of them, else generic)
    EVENT_GATEWAY_TOKENS_FILE          more sources, one per line: "<source> <token> [<adapter>]" (# comments)
    EVENT_GATEWAY_MAX_BYTES            largest body accepted (default 262144)
    EVENT_GATEWAY_STREAM               the stream (default EVENTS), created when missing with
    EVENT_GATEWAY_STREAM_MAX_AGE_DAYS  (default 7) and
    EVENT_GATEWAY_STREAM_MAX_BYTES     (default 1073741824)
    EVENT_GATEWAY_CONSUMER             the application's durable consumer the emergency path watches (notifications)
    EVENT_GATEWAY_SPOOL_DIR            events kept while NATS is away (default $STATE_DIRECTORY/spool, else
                                       ~/.local/state/flaskspark-event-gateway/spool)
    EVENT_GATEWAY_FALLBACK_AFTER       seconds a critical event may wait for the application (default 300)
    EVENT_GATEWAY_FALLBACK_CHECK       seconds between two looks (default 30)
    EVENT_GATEWAY_FALLBACK_MAX_AGE     older events are not sent by the emergency path (default 86400)
    EVENT_GATEWAY_LANGUAGE             language of the emergency messages (default en)
    EVENT_GATEWAY_NTFY_URL             emergency ntfy server, topic and access token (optional)
    EVENT_GATEWAY_NTFY_TOPIC
    EVENT_GATEWAY_NTFY_TOKEN
    EVENT_GATEWAY_SMTP_HOST            emergency mail: SMTP server, port (default 465), security (ssl, starttls, none;
    EVENT_GATEWAY_SMTP_PORT            default ssl), sign-in (optional), sender (default the user) and recipient
    EVENT_GATEWAY_SMTP_SECURITY
    EVENT_GATEWAY_SMTP_USER
    EVENT_GATEWAY_SMTP_PASSWORD
    EVENT_GATEWAY_SMTP_FROM
    EVENT_GATEWAY_MAIL_TO
    NATS_URL, NATS_GATEWAY_USER, NATS_GATEWAY_PASSWORD, NATS_REPLICAS, NATS_ENV_FILE   (flaskspark.core.bus)
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .. import eventclient
from . import adapters

PREFIX = "EVENT_GATEWAY_"
DEFAULT_PORT = 8190
MAX_BODY = 256 * 1024


class ConfigError(ValueError):
    """A setting of the gateway that does not fit."""


@dataclass
class Source:
    name: str
    token: str
    adapter: str = "generic"


@dataclass
class SmtpAccount:
    """The emergency SMTP account, shaped like an account of flaskspark.core.accounts (settings, username, password),
    so flaskspark.core.eventlog.channels.MailChannel sends with it."""

    host: str
    port: int = 465
    security: str = "ssl"
    username: str = ""
    password: str = ""
    sender: str = ""

    @property
    def settings(self) -> dict:
        return {"host": self.host, "port": self.port, "security": self.security,
                "from": self.sender or self.username}


@dataclass
class GatewayConfig:
    sources: dict[str, Source] = field(default_factory=dict)
    host: str = "0.0.0.0"
    port: int = DEFAULT_PORT
    max_body: int = MAX_BODY
    stream: str = eventclient.STREAM
    stream_max_age: float = eventclient.MAX_AGE
    stream_max_bytes: int = eventclient.MAX_BYTES
    consumer: str = eventclient.CONSUMER
    spool_dir: Path | None = None
    fallback_after: float = 300.0
    fallback_check: float = 30.0
    fallback_max_age: float = 86400.0
    language: str = "en"
    ntfy_url: str = ""
    ntfy_topic: str = ""
    ntfy_token: str = ""
    smtp: SmtpAccount | None = None
    mail_to: str = ""

    @property
    def ntfy(self) -> bool:
        return bool(self.ntfy_url and self.ntfy_topic)

    @property
    def mail(self) -> bool:
        return self.smtp is not None and bool(self.mail_to)

    @property
    def fallback(self) -> bool:
        """The emergency path is configured (ntfy or mail)."""
        return self.ntfy or self.mail

    @classmethod
    def from_env(cls, environ=None) -> GatewayConfig:
        env = os.environ if environ is None else environ

        def get(name: str, default: str = "") -> str:
            return (env.get(PREFIX + name) or default).strip()

        def number(name: str, default, kind=float):
            raw = get(name)
            if not raw:
                return default
            try:
                return kind(raw)
            except ValueError:
                raise ConfigError(f"{PREFIX}{name}: not a number ({raw!r})") from None

        sources: dict[str, Source] = {}
        for name, value in env.items():
            if name.startswith(PREFIX + "TOKEN_") and value.strip():
                source = name[len(PREFIX + "TOKEN_"):].lower()
                adapter = get("ADAPTER_" + source.upper()) or (source if source in adapters.ADAPTERS else "generic")
                sources[source] = Source(source, value.strip(), adapter)
        if get("TOKENS_FILE"):
            sources.update(read_tokens(Path(get("TOKENS_FILE")).expanduser()))
        for source in sources.values():
            eventclient.subject(source.name)  # a valid source name
            adapters.get(source.adapter)
        smtp = None
        if get("SMTP_HOST"):
            security = get("SMTP_SECURITY", "ssl").lower()
            if security not in ("ssl", "starttls", "none"):
                raise ConfigError(f"{PREFIX}SMTP_SECURITY: ssl, starttls or none ({security!r})")
            smtp = SmtpAccount(get("SMTP_HOST"), number("SMTP_PORT", 465 if security == "ssl" else 587, int),
                               security, get("SMTP_USER"), env.get(PREFIX + "SMTP_PASSWORD") or "",
                               get("SMTP_FROM"))
        state = env.get("STATE_DIRECTORY")
        spool = (Path(get("SPOOL_DIR")).expanduser() if get("SPOOL_DIR")
                 else Path(state.split(":")[0]) / "spool" if state
                 else Path("~/.local/state/flaskspark-event-gateway/spool").expanduser())
        return cls(sources=sources, host=get("HOST", "0.0.0.0"), port=number("PORT", DEFAULT_PORT, int),
                   max_body=number("MAX_BYTES", MAX_BODY, int), stream=get("STREAM", eventclient.STREAM),
                   stream_max_age=number("STREAM_MAX_AGE_DAYS", eventclient.MAX_AGE / 86400) * 86400,
                   stream_max_bytes=number("STREAM_MAX_BYTES", eventclient.MAX_BYTES, int),
                   consumer=get("CONSUMER", eventclient.CONSUMER), spool_dir=spool,
                   fallback_after=number("FALLBACK_AFTER", 300.0), fallback_check=number("FALLBACK_CHECK", 30.0),
                   fallback_max_age=number("FALLBACK_MAX_AGE", 86400.0), language=get("LANGUAGE", "en"),
                   ntfy_url=get("NTFY_URL"), ntfy_topic=get("NTFY_TOPIC"), ntfy_token=get("NTFY_TOKEN"),
                   smtp=smtp, mail_to=get("MAIL_TO"))


def read_tokens(path: Path) -> dict[str, Source]:
    """The sources of a tokens file: "<source> <token> [<adapter>]" per line."""
    out = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) not in (2, 3):
            raise ConfigError(f"{path}:{number}: <source> <token> [<adapter>]")
        name = parts[0]
        adapter = parts[2] if len(parts) == 3 else (name if name in adapters.ADAPTERS else "generic")
        out[name] = Source(name, parts[1], adapter)
    return out
