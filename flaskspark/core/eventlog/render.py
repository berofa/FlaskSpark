"""One look for every channel (flaskspark.core.eventlog): an event becomes the title, text, priority, tags, link and
buttons of a message, the same way everywhere, within the limits of the channel.

    msg = render.render(event, "ntfy", action_url=lambda token: f"https://app.example/api/eventlog/action/{token}")

- Title: "<Source>: <subject>: <title>"; the source and the subject only when the title does not name them already
  ("Homelab-Update failed", not "Homelab: homelab-update: Homelab-Update failed"); URLs without "http(s)://";
  resolved: "Resolved: …".
- Text: the summary, then the details as "label: value" lines, a line for repeats ("3 times since 14:02").
- Severity -> priority (ntfy's 1 ... 5) and a tag (an emoji name).
- Buttons: one per action with a signed link (flaskspark.core.eventlog.actions), when action_url is given and the key
  is there.
- Limits per kind: LIMITS (bytes of the text, number of buttons); a text cut short ends with "…".
- Texts are English source texts translated into `locale` (default: the application's language).

A module adds a kind with register(kind, limits) or a renderer of its own with register(kind, renderer=fn).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from ..module import N_
from .model import CRITICAL, INFO, LOG, RESOLVED, WARNING, Event

log = logging.getLogger(__name__)

PRIORITY = {CRITICAL: 5, WARNING: 4, INFO: 3, LOG: 2}
TAG = {CRITICAL: "rotating_light", WARNING: "warning", INFO: "information_source", LOG: "memo"}
RESOLVED_TAG = "white_check_mark"


@dataclass
class Limits:
    text_bytes: int | None = None  # None: no limit
    buttons: int | None = None


LIMITS: dict[str, Limits] = {
    "ntfy": Limits(text_bytes=4096, buttons=3),
    "text": Limits(text_bytes=2000, buttons=0),  # chat messages (Signal, …): links in the text instead
    "mail": Limits(),
}

_renderers: dict[str, Callable[..., Message]] = {}
_source_labels: dict[str, str] = {}


@dataclass
class Message:
    title: str
    text: str
    priority: int
    tags: list[str] = field(default_factory=list)
    click: str = ""
    buttons: list[dict] = field(default_factory=list)  # {label, url}


def register(kind: str, limits: Limits | None = None, renderer: Callable[..., Message] | None = None) -> None:
    """A kind of channel: its limits (rendered the common way) or a renderer of its own (same arguments as render())."""
    if limits is not None:
        LIMITS[kind] = limits
    if renderer is not None:
        _renderers[kind] = renderer


def source_label(source: str, label: str) -> None:
    """How a source is named in titles (an English source text), e.g. source_label("prometheus", "Monitoring")."""
    _source_labels[source] = label


def _tr(text: str, locale: str | None, params: dict | None = None) -> str:
    from .. import i18n

    try:
        return i18n.gettext(text, locale=locale, **(params or {}))
    except (KeyError, ValueError, TypeError):  # a param missing: the text as it is
        return text


def clock(ts: float, now: float | None = None) -> str:
    dt, today = datetime.fromtimestamp(ts), datetime.fromtimestamp(now) if now else datetime.now()
    return dt.strftime("%H:%M") if dt.date() == today.date() else dt.strftime("%Y-%m-%d %H:%M")


_SCHEME = re.compile(r"\bhttps?://")


def plain(text: str) -> str:
    """A text for reading: URLs without their scheme ("https://n8n.example.org/" -> "n8n.example.org")."""
    return re.sub(r"(?<=[\w.-])/(?=\s|$)", "", _SCHEME.sub("", text))


def _source_name(source: str, locale: str | None) -> str:
    label = _source_labels.get(source)
    return _tr(label, locale) if label else source[:1].upper() + source[1:]


def _names(text: str, name: str, inside: str = ".-") -> bool:
    """Whether `text` names `name` as a word of its own (any case); `inside`: characters that continue a word."""
    chars = re.escape(inside)
    return re.search(rf"(?<![\w{chars}]){re.escape(name)}(?![\w{chars}])", text, re.IGNORECASE) is not None


def title_of(event: Event, locale: str | None = None) -> str:
    source = _source_name(event.source, locale)
    title = plain(_tr(event.title, locale, event.params))
    subject = plain(event.subject or "")
    head = f"{subject}: {title}" if subject and not _names(title, subject) else title
    head = head if _names(title, source, inside="") else f"{source}: {head}"
    return _tr(N_("Resolved: %(title)s"), locale, {"title": head}) if event.status == RESOLVED else head


def lines_of(event: Event, locale: str | None = None, now: float | None = None) -> list[str]:
    lines = []
    if event.summary:
        lines.append(_tr(event.summary, locale, event.params))
    details = [f"{_tr(label, locale)}: {value}" for label, value in event.details]
    if details:
        lines += ([""] if lines else []) + details
    if event.count > 1:
        lines += ["", _tr(N_("%(count)s times since %(time)s"), locale, {"count": event.count,
                                                                         "time": clock(event.ts, now)})]
    return lines


def cut(text: str, limit: int | None) -> str:
    """At most `limit` bytes (UTF-8), cut at a line or character boundary and ending in "…"."""
    if limit is None or len(text.encode()) <= limit:
        return text
    room = limit - len("\n…".encode())
    raw = text.encode()[:max(room, 0)].decode(errors="ignore")
    head = raw.rsplit("\n", 1)[0] if "\n" in raw and len(raw.rsplit("\n", 1)[0]) > len(raw) // 2 else raw
    return head.rstrip() + "\n…"


def render(event: Event, kind: str = "text", locale: str | None = None, click: str = "",
           action_url: Callable[[str], str] | None = None, now: float | None = None) -> Message:
    """The message of an event for a kind of channel. click: where tapping it leads (default: its first link)."""
    if kind in _renderers:
        return _renderers[kind](event, kind=kind, locale=locale, click=click, action_url=action_url, now=now)
    limits = LIMITS.get(kind, Limits())
    resolved = event.status == RESOLVED
    tags = [RESOLVED_TAG if resolved else TAG[event.severity]]
    priority = PRIORITY[INFO] if resolved else PRIORITY[event.severity]
    lines = lines_of(event, locale, now)
    buttons = _buttons(event, limits, action_url, locale) if not resolved else []
    if limits.buttons == 0 and action_url and event.actions and not resolved:
        # no buttons in this kind: the links go into the text
        lines += [""] + [f"{b['label']}: {b['url']}" for b in _buttons(event, Limits(), action_url, locale)]
    if limits.buttons is not None and len(buttons) > limits.buttons:
        rest = [b["label"] for b in buttons[limits.buttons:]]
        buttons = buttons[:limits.buttons]
        lines += ["", _tr(N_("More actions in the application: %(actions)s"), locale, {"actions": ", ".join(rest)})]
    first_link = event.links[0][1] if event.links else ""
    return Message(title=title_of(event, locale), text=cut("\n".join(lines), limits.text_bytes), priority=priority,
                   tags=tags, click=click or first_link, buttons=buttons)


def _buttons(event: Event, limits: Limits, action_url, locale) -> list[dict]:
    if not action_url or not event.actions or limits.buttons == 0:
        return []
    from .. import secrets
    from . import actions

    out = []
    for action in event.actions:
        try:
            token = actions.sign(event.id, action.name)
        except secrets.SecretKeyError as exc:
            log.warning("event log: no buttons, the key is missing: %s", exc)
            return []
        out.append({"label": _tr(action.label, locale), "url": action_url(token)})
    return out
