"""Adapters of the event gateway: the body a webhook source posts -> event messages (flaskspark.core.eventclient).

Each adapter takes the parsed JSON body and the source (the name the token belongs to) and returns a list of
messages (dicts as eventclient.make() takes them; the gateway validates them and sets the source).

- generic: our own event JSON (one object or a list), see flaskspark.core.eventclient.
- alertmanager: Prometheus Alertmanager's webhook (version 4): one event per alert, key = the alert's fingerprint,
  severity from labels.severity, «resolved» alerts resolve it.
- proxmox: the webhook target of Proxmox VE / Proxmox Backup Server notifications with the body template of the README
  ({"title", "message", "severity", "timestamp", "fields"}).
- komodo: a Komodo alert (level OK / WARNING / CRITICAL, resolved), key = target and alert type.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import datetime

from ..eventclient import CRITICAL, INFO, LOG, WARNING, InvalidEvent

Adapter = Callable[[object, str], list[dict]]


def _iso_ts(value) -> float | None:
    """Seconds since the epoch of an ISO 8601 time (Alertmanager: «2026-12-01T10:00:00.123456789Z»), None without."""
    if not value or not isinstance(value, str) or value.startswith("0001-"):
        return None
    text = value.strip().replace("Z", "+00:00")
    text = re.sub(r"\.(\d{6})\d+", r".\1", text)  # nanoseconds: Python takes microseconds
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def content_id(source: str, *parts) -> str:
    """The id of a message from what it says: a source may post the same webhook to several gateways, JetStream keeps
    one message per id (its duplicate window), so the same notification is stored once."""
    raw = json.dumps([source, *parts], sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def generic(body, source: str) -> list[dict]:
    """Our own event JSON: an object or a list of objects."""
    items = body if isinstance(body, list) else [body]
    if not items or not all(isinstance(i, dict) for i in items):
        raise InvalidEvent("an event object or a list of them")
    return [dict(i) for i in items]


# --- Alertmanager --------------------------------------------------------------------------------------------------------
ALERT_SEVERITIES = {"critical": CRITICAL, "page": CRITICAL, "error": CRITICAL, "high": CRITICAL,
                    "warning": WARNING, "warn": WARNING, "medium": WARNING,
                    "info": INFO, "information": INFO, "low": INFO, "notice": INFO, "none": LOG, "debug": LOG}
HIDDEN_LABELS = ("alertname", "severity")


def alert_severity(labels: dict) -> str:
    return ALERT_SEVERITIES.get(str(labels.get("severity") or "").lower(), WARNING)


def alertmanager(body, source: str) -> list[dict]:
    """Alertmanager webhook (version 4): {status, alerts: [{status, labels, annotations, startsAt, endsAt,
    generatorURL, fingerprint}], externalURL, …}."""
    if not isinstance(body, dict) or not isinstance(body.get("alerts"), list):
        raise InvalidEvent("not an Alertmanager webhook (no alerts)")
    out = []
    for alert in body["alerts"]:
        if not isinstance(alert, dict):
            continue
        labels = {str(k): str(v) for k, v in (alert.get("labels") or {}).items()}
        notes = {str(k): str(v) for k, v in (alert.get("annotations") or {}).items()}
        name = labels.get("alertname") or "alert"
        key = alert.get("fingerprint") or hashlib.sha1(
            json.dumps(labels, sort_keys=True).encode()).hexdigest()[:16]
        subject = labels.get("instance") or labels.get("job") or ""
        links = []  # generatorURL / externalURL point to Prometheus and Alertmanager at home: of no use in a message
        named = re.sub(r"^https?://|/$", "", subject)
        # labels that only repeat the subject (instance, target, object of a website check) are left out
        details = [[k, v] for k, v in sorted(labels.items())
                   if k not in HIDDEN_LABELS and re.sub(r"^https?://|/$", "", v) != named]
        data = {"labels": labels, "annotations": notes, "starts_at": alert.get("startsAt"),
                "ends_at": alert.get("endsAt"), "receiver": body.get("receiver")}
        resolved = str(alert.get("status") or body.get("status") or "").lower() == "resolved"
        out.append({"id": content_id(source, key, resolved, alert.get("startsAt"),
                                     alert.get("endsAt") if resolved else None),
                    "type": name, "title": notes.get("summary") or name, "severity": alert_severity(labels),
                    "key": str(key), "subject": subject, "summary": notes.get("description") or "",
                    "details": details, "links": links, "data": data, "resolve": resolved,
                    "ts": (_iso_ts(alert.get("endsAt")) if resolved else _iso_ts(alert.get("startsAt"))) or None})
    return out


# --- Proxmox VE / Backup Server ------------------------------------------------------------------------------------------
PROXMOX_SEVERITIES = {"error": CRITICAL, "warning": WARNING, "notice": INFO, "info": INFO, "unknown": WARNING}


def proxmox(body, source: str) -> list[dict]:
    """Proxmox notification webhook with the body template of the README: {title, message, severity, timestamp,
    fields: {type, hostname, job-id, …}}."""
    if not isinstance(body, dict) or not (body.get("title") or body.get("message")):
        raise InvalidEvent("not a Proxmox notification (title, message)")
    fields = body.get("fields") if isinstance(body.get("fields"), dict) else {}
    kind = str(fields.get("type") or "notification")
    try:
        ts = float(body["timestamp"]) if body.get("timestamp") not in (None, "") else None
    except (TypeError, ValueError):
        ts = None
    details = [[str(k), str(v)] for k, v in sorted(fields.items()) if k not in ("type", "hostname")
               and isinstance(v, (str, int, float))]
    title = str(body.get("title") or "").strip() or kind
    return [{"id": content_id(source, body), "type": kind, "title": title,
             "severity": PROXMOX_SEVERITIES.get(str(body.get("severity")).lower(),
                                                                                WARNING),
             "subject": str(fields.get("hostname") or ""), "summary": str(body.get("message") or ""),
             "details": details, "data": {"fields": fields}, "ts": ts}]


# --- Komodo ---------------------------------------------------------------------------------------------------------------
KOMODO_LEVELS = {"critical": CRITICAL, "warning": WARNING, "ok": INFO}


def words(name: str) -> str:
    """«ServerUnreachable» -> «Server unreachable»."""
    parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", name or "")
    text = " ".join(p if p.isupper() and len(p) > 1 else p.lower() for p in parts)
    return text[:1].upper() + text[1:] if text else name


def komodo(body, source: str) -> list[dict]:
    """A Komodo alert: {ts, resolved, level, target: {type, id}, data: {type, data: {id, name, …}}, resolved_ts}."""
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict) or "level" not in body:
        raise InvalidEvent("not a Komodo alert (level, data)")
    level = str(body.get("level") or "").lower()
    alert = body["data"]
    kind = str(alert.get("type") or "Alert")
    inner = alert.get("data") if isinstance(alert.get("data"), dict) else {}
    target = body.get("target") if isinstance(body.get("target"), dict) else {}
    key = ":".join(str(p) for p in (target.get("type") or "", target.get("id") or inner.get("id") or "", kind))
    details = [[k, v if isinstance(v, (str, int, float)) else json.dumps(v)] for k, v in sorted(inner.items())
               if k not in ("id", "name") and v not in (None, "", [], {})]
    resolved = bool(body.get("resolved")) or level == "ok"
    try:
        ts = float(body.get("resolved_ts") if resolved and body.get("resolved_ts") else body.get("ts")) / 1000
    except (TypeError, ValueError):
        ts = None
    return [{"id": content_id(source, key, resolved, body.get("ts"), body.get("resolved_ts") if resolved else None),
             "type": kind, "title": words(kind), "severity": KOMODO_LEVELS.get(level, WARNING), "key": key,
             "subject": str(inner.get("name") or target.get("id") or ""), "details": details[:50],
             "data": {"target": target, "alert": alert, "level": body.get("level")}, "resolve": resolved,
             "ts": ts}]


ADAPTERS: dict[str, Adapter] = {"generic": generic, "alertmanager": alertmanager, "proxmox": proxmox,
                                "komodo": komodo}


def get(name: str) -> Adapter:
    try:
        return ADAPTERS[name]
    except KeyError:
        raise ValueError(f"unknown adapter {name!r} (one of {', '.join(sorted(ADAPTERS))})") from None
