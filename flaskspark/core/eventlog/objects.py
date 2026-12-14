"""The monitored objects (flaskspark.core.eventlog): one directory of what is watched, a host, a guest, a container, a
website, a job, … Each object has a key (the normalized subject of its events, topology.normalize()), a kind, a name,
the objects it depends on (its parents), its checks with their settings and whether it is active. The topology
(topology.py: incidents, maintenance) and the jobs' schedules (jobs.py) live in it; an event belongs to the object of
its subject (core_events.object_id) and an object shared with a role (flaskspark.core.shares, SHARE_TYPE; only admins
share them) shows its events to that role's users, beyond the areas.

    from flaskspark.core.eventlog import objects

    objects.save({"key": "web1", "kind": "guest", "parents": ["node1"], "checks": {"ping": {"enabled": True}}})
    objects.register_provider("proxmox", lambda: [{"key": "web1", "kind": "guest", "parents": ["node1"]}])
    objects.refresh()                 # ask the providers (the notifications service: every REFRESH_EVERY seconds)
    objects.targets("ping")           # for a check system, e.g. Prometheus http_sd: [{targets, labels}]
    objects.readable(user_id)         # the ids whose events the user sees beyond the areas (None: admin, all)

- Providers (register_provider(name, fn)): fn() -> [{key, kind, name, parents, checks}] (only key is needed). An object
  a provider finds is new with origin = its name; the provider keeps its kind and name current until an admin edits or
  adopts it. Its dependencies are the provider's (replaced on every refresh). An object no provider named for
  FORGET_DAYS goes, unless adopted. A provider that fails keeps what it said.
- Kinds (KINDS, register_kind()) and checks (CHECKS, register_check()): modules add their own. A check's settings are
  a dict with "enabled" and the check's fields; "schedule" belongs to jobs (jobs.set_schedule()).
- An object switched off (active False) is kept with its settings, but it neither takes events nor counts as a
  dependency nor is a target.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from .. import db, shares
from ..module import N_

log = logging.getLogger(__name__)

SHARE_TYPE = "monitor_object"
FORGET_DAYS = 14  # an object of a provider that no longer names it goes after this long (not adopted)
CACHE_SECONDS = 60.0  # a process reads the keys and dependencies again after this long
MAX_KEY = 200

#: kind -> label (English source text)
KINDS: dict[str, str] = {
    "host": N_("Host"),
    "guest": N_("Guest"),
    "container": N_("Container"),
    "website": N_("Website"),
    "ping": N_("Ping"),
    "service": N_("Service"),
    "job": N_("Job"),
}


@dataclass(frozen=True)
class Check:
    """A kind of check: its label and the fields of its settings ((name, label) pairs; text fields)."""

    name: str
    label: str
    fields: tuple[tuple[str, str], ...] = ()


#: check name -> Check
CHECKS: dict[str, Check] = {
    "ping": Check("ping", N_("Ping"), (("target", N_("Address (empty: the key)")),)),
    "http": Check("http", N_("Website"), (("target", N_("URL")),)),
}
SCHEDULE = "schedule"  # the check of a job (jobs.py), not edited as a check here

_providers: dict[str, Callable[[], list]] = {}
_lock = threading.Lock()
_cache: dict = {"at": 0.0}


class ObjectError(ValueError):
    """An object that can't be saved. template and params: the English source text."""

    def __init__(self, template: str, **params):
        self.template, self.params = template, params
        super().__init__(template % params if params else template)


@dataclass
class MonitorObject:
    id: int
    key: str
    kind: str = ""
    name: str = ""
    parents: list[str] = field(default_factory=list)  # every dependency (by hand and the providers')
    own_parents: list[str] = field(default_factory=list)  # those set by hand (save(): "parents")
    checks: dict = field(default_factory=dict)
    origin: str = ""
    adopted: bool = False
    active: bool = True
    seen: float | None = None
    updated: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def found(self) -> bool:
        """Found by a provider and not adopted yet."""
        return bool(self.origin) and not self.adopted


def register_kind(kind: str, label: str) -> None:
    KINDS[kind] = label


def register_check(check: Check) -> None:
    CHECKS[check.name] = check


def register_provider(name: str, provider: Callable[[], list]) -> None:
    _providers[name] = provider


def providers() -> list[str]:
    return sorted(_providers)


def _session(url: str | None = None):
    return db.for_module(db.CORE, url).session()


def _key(text) -> str:
    from .topology import normalize

    return normalize(text)[:MAX_KEY]


def invalidate() -> None:
    with _lock:
        _cache["at"] = 0.0


def _snapshot(url: str | None = None, now: float | None = None) -> dict:
    """{ids: active key -> id, parents: active child key -> parent keys} (cached CACHE_SECONDS)."""
    from ..models import MonitorLink, MonitorObject as Row

    now = now or time.time()
    with _lock:
        if now - _cache["at"] < CACHE_SECONDS and _cache.get("url") == url:
            return _cache["data"]
    data: dict = {"ids": {}, "parents": {}}
    try:
        with _session(url) as s:
            rows = s.execute(db.select(Row.id, Row.key).where(Row.active.is_(True))).all()
            keys = {r.id: r.key for r in rows}
            data["ids"] = {r.key: r.id for r in rows}
            for link in s.scalars(db.select(MonitorLink)):
                if link.child_id in keys and link.parent_id in keys:
                    data["parents"].setdefault(keys[link.child_id], set()).add(keys[link.parent_id])
    except Exception as exc:  # noqa: BLE001 - e.g. the tables before the migration: an empty directory
        log.debug("monitor objects not readable: %s", exc)
    with _lock:
        _cache.update(at=now, data=data, url=url)
    return data


def id_for(subject: str | None, url: str | None = None) -> int | None:
    """The id of the active object of this subject (normalized), None without one."""
    key = _key(subject)
    return _snapshot(url)["ids"].get(key) if key else None


def parents_map(url: str | None = None) -> dict[str, set[str]]:
    """Active child key -> its active parents' keys (cached)."""
    return _snapshot(url)["parents"]


# --- reading -------------------------------------------------------------------------------------------------------
def _parents_of(s, ids: list[int]) -> dict[int, tuple[list[str], list[str]]]:
    """child id -> (every parent's key, the keys of those set by hand)."""
    from ..models import MonitorLink, MonitorObject as Row

    if not ids:
        return {}
    parent = db.aliased(Row)
    every: dict[int, set[str]] = {}
    own: dict[int, set[str]] = {}
    q = (db.select(MonitorLink.child_id, parent.key, MonitorLink.origin)
         .join(parent, parent.id == MonitorLink.parent_id).where(MonitorLink.child_id.in_(ids)))
    for child_id, key, origin in s.execute(q):
        every.setdefault(child_id, set()).add(key)
        if not origin:
            own.setdefault(child_id, set()).add(key)
    return {k: (sorted(v), sorted(own.get(k, ()))) for k, v in every.items()}


def _to_object(row, parents: tuple[list[str], list[str]] = ([], [])) -> MonitorObject:
    return MonitorObject(id=row.id, key=row.key, kind=row.kind or "", name=row.name or row.key, parents=parents[0],
                         own_parents=parents[1],
                         checks=dict(row.checks or {}), origin=row.origin or "", adopted=bool(row.adopted),
                         active=bool(row.active), seen=row.seen, updated=row.updated)


def all(kind: str | None = None, url: str | None = None) -> list[MonitorObject]:  # noqa: A001 - objects.all()
    """Every object (of this kind), by key."""
    from ..models import MonitorObject as Row

    with _session(url) as s:
        q = db.select(Row).order_by(Row.key)
        if kind is not None:
            q = q.where(Row.kind == kind)
        rows = s.scalars(q).all()
        parents = _parents_of(s, [r.id for r in rows])
        return [_to_object(r, parents.get(r.id, ([], []))) for r in rows]


def get(object_id: int, url: str | None = None) -> MonitorObject | None:
    from ..models import MonitorObject as Row

    with _session(url) as s:
        row = s.get(Row, object_id)
        return _to_object(row, _parents_of(s, [row.id]).get(row.id, ([], []))) if row else None


def by_key(subject: str | None, url: str | None = None) -> MonitorObject | None:
    from ..models import MonitorObject as Row

    key = _key(subject)
    if not key:
        return None
    with _session(url) as s:
        row = s.scalars(db.select(Row).where(Row.key == key)).first()
        return _to_object(row, _parents_of(s, [row.id]).get(row.id, ([], []))) if row else None


# --- changing ------------------------------------------------------------------------------------------------------
def _checks(value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict) or any(not isinstance(v, dict) for v in value.values()):
        raise ObjectError(N_("The checks are not readable."))
    out = {}
    for name, settings in value.items():
        name = str(name).strip()
        if not name:
            continue
        clean = {str(k): v for k, v in settings.items()}
        clean["enabled"] = bool(clean.get("enabled", False))
        out[name] = clean
    return out


def _set_links(s, child_id: int, parent_ids: set[int], origin: str) -> None:
    from ..models import MonitorLink

    s.execute(db.delete(MonitorLink).where(MonitorLink.child_id == child_id, MonitorLink.origin == origin))
    for parent_id in sorted(parent_ids):
        s.add(MonitorLink(child_id=child_id, parent_id=parent_id, origin=origin))


def save(data: dict, object_id: int | None = None, by: str = "", url: str | None = None) -> MonitorObject:
    """Create (object_id None) or change an object: key (needed), kind, name, parents (keys of existing objects: the
    dependencies set by hand), checks ({name: {enabled, …}}). Left out: kept (new: none). An object of a provider
    saved here is adopted (kept for good). Raises ObjectError."""
    from ..models import MonitorObject as Row

    key = _key(data.get("key"))
    if not key:
        raise ObjectError(N_("An object needs a key."))
    kind = str(data.get("kind") or "").strip()
    if kind and kind not in KINDS:
        raise ObjectError(N_("Unknown kind of object."))
    now = time.time()
    with _session(url) as s:
        same = s.scalars(db.select(Row).where(Row.key == key)).first()
        if same is not None and same.id != object_id:
            raise ObjectError(N_("An object with this key exists already."))
        if object_id is None:
            row = Row(key=key, origin="", adopted=False, active=True, checks={}, created=now)
            s.add(row)
        else:
            row = s.get(Row, object_id)
            if row is None:
                raise ObjectError(N_("The object is gone."))
            if row.origin:
                row.adopted = True
        parent_ids = None
        if "parents" in data:
            wanted = {_key(p) for p in (data.get("parents") or ()) if _key(p)}
            if key in wanted:
                raise ObjectError(N_("An object can't depend on itself."))
            found = dict(s.execute(db.select(Row.key, Row.id).where(Row.key.in_(wanted))).all()) if wanted else {}
            if set(found) != wanted:
                raise ObjectError(N_("Unknown object it depends on: %(keys)s"),
                                  keys=", ".join(sorted(wanted - set(found))))
            parent_ids = set(found.values())
        row.key, row.kind = key, kind
        row.name = str(data.get("name") or "").strip()[:200] or key
        if "checks" in data:
            row.checks = _checks(data.get("checks"))
        row.updated, row.updated_by = now, str(by or "")[:64]
        s.flush()
        if parent_ids is not None:
            _set_links(s, row.id, parent_ids, "")
        new_id = row.id
    invalidate()
    return get(new_id, url)


def set_checks(object_id: int, checks: dict, by: str = "", url: str | None = None) -> None:
    """Replace the checks of an object (e.g. jobs.set_schedule())."""
    from ..models import MonitorObject as Row

    with _session(url) as s:
        row = s.get(Row, object_id)
        if row is None:
            raise ObjectError(N_("The object is gone."))
        row.checks = _checks(checks)
        row.updated, row.updated_by = time.time(), str(by or "")[:64]
    invalidate()


def set_active(object_id: int, active: bool, by: str = "", url: str | None = None) -> None:
    from ..models import MonitorObject as Row

    with _session(url) as s:
        row = s.get(Row, object_id)
        if row is None:
            raise ObjectError(N_("The object is gone."))
        row.active = bool(active)
        if row.origin:
            row.adopted = True  # switched off by hand: the decision stays
        row.updated, row.updated_by = time.time(), str(by or "")[:64]
    invalidate()


def adopt(object_id: int, by: str = "", url: str | None = None) -> None:
    """Keep an object a provider found for good (its kind and name are no longer the provider's)."""
    from ..models import MonitorObject as Row

    with _session(url) as s:
        row = s.get(Row, object_id)
        if row is None:
            raise ObjectError(N_("The object is gone."))
        row.adopted = True
        row.updated, row.updated_by = time.time(), str(by or "")[:64]
    invalidate()


def _delete_rows(s, ids: list[int]) -> None:
    from ..models import EventRow, MonitorLink, MonitorObject as Row

    if not ids:
        return
    s.execute(db.delete(MonitorLink).where(db.or_(MonitorLink.child_id.in_(ids), MonitorLink.parent_id.in_(ids))))
    s.execute(db.update(EventRow).where(EventRow.object_id.in_(ids)).values(object_id=None))
    s.execute(db.delete(Row).where(Row.id.in_(ids)))
    for object_id in ids:
        shares.forget(SHARE_TYPE, object_id, session=s)


def delete(object_id: int, url: str | None = None) -> None:
    """Remove an object: its dependencies and shares go, its events stay (without an object)."""
    with _session(url) as s:
        _delete_rows(s, [object_id])
    invalidate()


# --- providers -----------------------------------------------------------------------------------------------------
def _found(items) -> dict[str, dict]:
    """A provider's answer: key -> {kind, name, parents}."""
    out: dict[str, dict] = {}
    for item in items or ():
        if not isinstance(item, dict):
            continue
        key = _key(item.get("key"))
        if not key:
            continue
        entry = out.setdefault(key, {"kind": "", "name": "", "parents": set()})
        kind = str(item.get("kind") or "").strip()
        entry["kind"] = kind if kind in KINDS else entry["kind"]
        entry["name"] = str(item.get("name") or "").strip()[:200] or entry["name"]
        entry["parents"] |= {_key(p) for p in (item.get("parents") or ()) if _key(p) and _key(p) != key}
    for entry in list(out.values()):
        for parent in entry["parents"]:
            out.setdefault(parent, {"kind": "", "name": "", "parents": set()})
    return out


def refresh(url: str | None = None, now: float | None = None) -> dict[str, int]:
    """Ask every provider: new objects, kinds and names (of those not adopted), its dependencies; objects no provider
    named for FORGET_DAYS go. provider -> number of objects it named, -1 when it failed."""
    from ..models import MonitorObject as Row

    now = now or time.time()
    out = {}
    for name, provider in list(_providers.items()):
        try:
            found = _found(provider())
        except Exception as exc:  # noqa: BLE001 - keep what it said
            log.warning("monitor objects: provider %s failed: %s", name, exc)
            out[name] = -1
            continue
        with _session(url) as s:
            rows = {r.key: r for r in s.scalars(db.select(Row).where(Row.key.in_(list(found))))} if found else {}
            for key, entry in found.items():
                row = rows.get(key)
                if row is None:
                    row = Row(key=key, kind=entry["kind"], name=entry["name"] or key, checks={}, origin=name,
                              adopted=False, active=True, seen=now, created=now, updated=now, updated_by="")
                    s.add(row)
                    rows[key] = row
                elif row.origin == name:
                    row.seen = now
                    if not row.adopted:
                        row.kind = entry["kind"] or row.kind
                        row.name = entry["name"] or row.name
            s.flush()
            from ..models import MonitorLink

            s.execute(db.delete(MonitorLink).where(MonitorLink.origin == name))
            for key, entry in found.items():
                for parent in sorted(entry["parents"]):
                    s.add(MonitorLink(child_id=rows[key].id, parent_id=rows[parent].id, origin=name))
        out[name] = len(found)
    _forget(now, url)
    invalidate()
    return out


def _forget(now: float, url: str | None = None) -> None:
    from ..models import MonitorObject as Row

    limit = now - FORGET_DAYS * 86400
    with _session(url) as s:
        gone = s.scalars(db.select(Row.id).where(Row.origin != "", Row.adopted.is_(False),
                                                 db.or_(Row.seen.is_(None), Row.seen < limit))).all()
        _delete_rows(s, list(gone))


# --- check systems -------------------------------------------------------------------------------------------------
def targets(check: str, url: str | None = None) -> list[dict]:
    """The active objects with this check on, as Prometheus http_sd wants them: [{targets: [address], labels: {object,
    kind, name, parent}}] (address: the check's "target", else the key; parent: the first one), by key."""
    out = []
    for obj in all(url=url):
        settings = obj.checks.get(check) or {}
        if not obj.active or not settings.get("enabled"):
            continue
        address = str(settings.get("target") or "").strip() or obj.key
        out.append({"targets": [address], "labels": {"object": obj.key, "kind": obj.kind, "name": obj.name,
                                                    "parent": obj.parents[0] if obj.parents else ""}})
    return out


# --- who sees what -------------------------------------------------------------------------------------------------
class MonitorObjectShareable(shares.Shareable):
    """The objects are the application's (no user owns one): admins share them with roles, read is enough."""

    TYPE = SHARE_TYPE
    LABEL = N_("Monitored object")

    def owner_of(self, s, object_id: int) -> int | None:
        from ..accounts import APP
        from ..models import MonitorObject as Row

        with db.as_core(s):
            return APP if s.get(Row, object_id) is not None else None

    def name_of(self, s, object_id: int) -> str:
        from ..models import MonitorObject as Row

        with db.as_core(s):
            row = s.get(Row, object_id)
            return (row.name or row.key) if row else "?"

    def may_share(self, s, object_id: int, user_id: int) -> bool:
        return self.owner_of(s, object_id) is not None and shares.is_admin(s, user_id)


def readable(user_id: int | None, cfg=None, url: str | None = None) -> set[int] | None:
    """The objects whose events the user sees beyond the areas: None for an admin (everything), else the ids shared
    with their role (empty without sign-in or user)."""
    from .subscriptions import user_areas

    if user_id is None:
        return set()
    if user_areas(user_id, cfg, url) is None:
        return None
    try:
        return set(shares.shared_with(user_id, SHARE_TYPE))
    except Exception as exc:  # noqa: BLE001 - no sharing (no sign-in): nothing beyond the areas
        log.debug("monitor objects: shares not readable: %s", exc)
        return set()


__all__ = ["CHECKS", "Check", "FORGET_DAYS", "KINDS", "MonitorObject", "ObjectError", "SHARE_TYPE", "adopt", "all",
           "by_key", "delete", "get", "id_for", "invalidate", "parents_map", "providers", "readable", "refresh",
           "register_check", "register_kind", "register_provider", "save", "set_active", "set_checks", "targets"]
