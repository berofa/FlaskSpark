"""The users' rules for the actions of events, for the sources that must act without the application
(flaskspark.core.eventlog): a source that runs an action itself (e.g. shuts a host down at night when it finds an
attack) reads the rules from the NATS key-value bucket BUCKET and keeps a copy, so it acts even when the application is
down, and reports what it did.

- Key per source (the rules naming it), plus ALL_SOURCES for the rules that name no source (base rules). Value: JSON
  {"ts", "rules": [{"rule_id", "user_id", "severity", "source", "type", "subject", "actions": {name: {mode, days,
  start, end}}}]}: every enabled rule (also those without an action setting: the most specific rule decides, and
  without a setting it means a button). The source decides as Rule.action_mode does: per user the most specific
  matching rule (subscriptions.match), mode "auto" within the action's window (days 0 = Monday ... 6, start and end
  "HH:MM" local time, over midnight possible; none: always).
- The notifications service writes them every PUBLISH_EVERY seconds when they changed (publish()); the bucket is
  created when missing. Its NATS user needs `$KV.event_actions.>` and the JetStream API for the bucket.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time

log = logging.getLogger(__name__)

BUCKET = "event_actions"
ALL_SOURCES = "_all"
PUBLISH_EVERY = 60.0

_published: dict[str, str] = {}


def snapshot(url: str | None = None) -> dict[str, list[dict]]:
    """key -> rules (see the module's docstring), every enabled rule."""
    from .. import db
    from ..models import NotifyRule

    out: dict[str, list[dict]] = {}
    with db.for_module(db.CORE, url).session() as s:
        for row in s.scalars(db.select(NotifyRule).order_by(NotifyRule.id)):
            actions = {str(k): dict(v) for k, v in (row.actions or {}).items() if isinstance(v, dict)}
            if not row.enabled:
                continue
            out.setdefault(row.source or ALL_SOURCES, []).append({
                "rule_id": row.id, "user_id": row.user_id, "severity": row.severity or "", "source": row.source or "",
                "type": row.type or "", "subject": row.subject or "", "actions": actions})
    return out


async def publish(nc, url: str | None = None, now: float | None = None) -> int:
    """Write the changed keys into the bucket (and empty the keys of sources that no longer have rules). Returns the
    number of keys written."""
    import asyncio

    from nats.js.errors import BucketNotFoundError

    js = nc.jetstream()
    try:
        kv = await js.key_value(BUCKET)
    except BucketNotFoundError:
        kv = await js.create_key_value(bucket=BUCKET, history=1)
    found = await asyncio.to_thread(snapshot, url)
    keys = set(found) | set(_published)
    written = 0
    for key in sorted(keys):
        rules = found.get(key, [])
        body = json.dumps(rules, sort_keys=True)
        digest = hashlib.sha256(body.encode()).hexdigest()
        if _published.get(key) == digest:
            continue
        await kv.put(key, json.dumps({"ts": now or time.time(), "rules": rules}).encode())
        _published[key] = digest
        written += 1
    return written
