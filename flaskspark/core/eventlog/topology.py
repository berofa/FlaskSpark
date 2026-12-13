"""What depends on what (flaskspark.core.eventlog): the subjects of events form a graph, e.g. a container on its server,
a guest on its node. The incidents (incidents.py) and the maintenance (maintenance.py) use it: an event whose subject
depends on the subject of an open incident belongs to it; a maintenance of a node covers its guests too.

    from flaskspark.core.eventlog import topology

    topology.register("proxmox", lambda: {"web1": {"node1"}, "db1": {"node1"}})   # child -> its parents
    topology.register_normalizer(lambda subject: subject.split(":")[0])           # how a source names a subject
    topology.depends_on("web1", "node1")                                           # True

- Providers (register(name, provider)): a function returning {child: {parent, ...}}; the application registers them
  (e.g. in Module.register()). refresh() asks them all and stores the result (table core_event_topology), so the other
  processes read the same graph without asking the providers (the notifications service refreshes every
  REFRESH_EVERY seconds). A provider that fails keeps what it said before.
- Names: normalize(subject) gives the name the graph uses (lower case, trimmed; plus the application's normalizers,
  e.g. without a port or a domain). Every lookup normalizes.
- Reading: ancestors(subject) (transitive), depends_on(child, parent), related(a, b); read from the database at most
  every CACHE_SECONDS per process.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from .. import db

log = logging.getLogger(__name__)

REFRESH_EVERY = 300.0  # seconds between two refreshes in the notifications service
CACHE_SECONDS = 60.0  # a process reads the graph again after this long
MAX_DEPTH = 10  # a cycle in the graph ends here

_providers: dict[str, Callable[[], dict]] = {}
_normalizers: list[Callable[[str], str]] = []
_lock = threading.Lock()
_cache: dict = {"at": 0.0, "parents": {}}


def register(name: str, provider: Callable[[], dict]) -> None:
    """A provider of dependencies: provider() -> {child: iterable of parents} (names as the sources use them)."""
    _providers[name] = provider


def register_normalizer(fn: Callable[[str], str]) -> None:
    """How the application turns a subject into the name the graph uses (applied after lower case and trimming)."""
    if fn not in _normalizers:
        _normalizers.append(fn)


def providers() -> list[str]:
    return sorted(_providers)


def normalize(subject: str | None) -> str:
    name = str(subject or "").strip().lower()
    for fn in _normalizers:
        try:
            name = str(fn(name) or "").strip().lower()
        except Exception as exc:  # noqa: BLE001 - a bad normalizer must not lose the event
            log.warning("topology: normalizer %r failed for %r: %s", fn, name, exc)
    return name


def _session(url: str | None = None):
    return db.for_module(db.CORE, url).session()


def refresh(url: str | None = None, now: float | None = None) -> dict[str, int]:
    """Ask every provider and store what it knows (replacing what it said before): provider -> number of edges, -1 when
    it failed (its old edges stay)."""
    from ..models import EventTopology

    now = now or time.time()
    out = {}
    for name, provider in list(_providers.items()):
        try:
            found = provider() or {}
            edges = {(normalize(child), normalize(parent)) for child, parents in found.items()
                     for parent in (parents or ()) if normalize(child) and normalize(parent)
                     and normalize(child) != normalize(parent)}
        except Exception as exc:  # noqa: BLE001 - keep the old edges
            log.warning("topology: provider %s failed: %s", name, exc)
            out[name] = -1
            continue
        with _session(url) as s:
            s.execute(db.delete(EventTopology).where(EventTopology.origin == name))
            taken = {(r.child, r.parent) for r in s.scalars(db.select(EventTopology))}
            for child, parent in sorted(edges - taken):
                s.add(EventTopology(child=child, parent=parent, origin=name, updated=now))
        out[name] = len(edges)
    invalidate()
    return out


def invalidate() -> None:
    with _lock:
        _cache["at"] = 0.0


def parents_map(url: str | None = None, now: float | None = None) -> dict[str, set[str]]:
    """child -> its direct parents (cached CACHE_SECONDS)."""
    from ..models import EventTopology

    now = now or time.time()
    with _lock:
        if now - _cache["at"] < CACHE_SECONDS and _cache.get("url") == url:
            return _cache["parents"]
    parents: dict[str, set[str]] = {}
    try:
        with _session(url) as s:
            for row in s.scalars(db.select(EventTopology)):
                parents.setdefault(row.child, set()).add(row.parent)
    except Exception as exc:  # noqa: BLE001 - e.g. the table before the migration: no graph
        log.debug("topology not readable: %s", exc)
    with _lock:
        _cache.update(at=now, parents=parents, url=url)
    return parents


def ancestors(subject: str | None, url: str | None = None) -> set[str]:
    """Everything the subject depends on (transitively), normalized names."""
    graph = parents_map(url)
    start = normalize(subject)
    seen: set[str] = set()
    level = {start}
    for _ in range(MAX_DEPTH):
        level = {p for name in level for p in graph.get(name, ())} - seen - {start}
        if not level:
            break
        seen |= level
    return seen


def depends_on(child: str | None, parent: str | None, url: str | None = None) -> bool:
    """The child is the parent or depends on it."""
    c, p = normalize(child), normalize(parent)
    if not c or not p:
        return False
    return c == p or p in ancestors(c, url)


def related(a: str | None, b: str | None, url: str | None = None) -> bool:
    """One of them depends on the other (or they are the same)."""
    return depends_on(a, b, url) or depends_on(b, a, url)


def edges(url: str | None = None) -> list[tuple[str, str, str]]:
    """(child, parent, origin), sorted: what the page shows."""
    from ..models import EventTopology

    with _session(url) as s:
        return [(r.child, r.parent, r.origin) for r in
                s.scalars(db.select(EventTopology).order_by(EventTopology.child, EventTopology.parent))]
