"""What depends on what (flaskspark.core.eventlog): the dependencies of the monitored objects (objects.py), e.g. a
container on its server, a guest on its node. The incidents (incidents.py) and the maintenance (maintenance.py) use it:
an event whose subject depends on the subject of an open incident belongs to it; a maintenance of a node covers its
guests too.

    from flaskspark.core.eventlog import topology

    topology.register("proxmox", lambda: {"web1": {"node1"}, "db1": {"node1"}})   # child -> its parents
    topology.register_normalizer(lambda subject: subject.split(":")[0])           # how a source names a subject
    topology.depends_on("web1", "node1")                                           # True

- Providers (register(name, provider)): a function returning {child: {parent, ...}}, a provider of the directory
  (objects.register_provider()) that names objects and their dependencies only; refresh() asks every provider of the
  directory (the notifications service, every REFRESH_EVERY seconds).
- Names: normalize(subject) gives the key the directory uses (lower case, trimmed; plus the application's
  normalizers, e.g. without a port or a domain). Every lookup normalizes.
- Reading: ancestors(subject) (transitive), depends_on(child, parent), related(a, b): the active objects only, read
  from the database at most every objects.CACHE_SECONDS per process.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from .. import db

log = logging.getLogger(__name__)

REFRESH_EVERY = 300.0  # seconds between two refreshes in the notifications service
MAX_DEPTH = 10  # a cycle in the graph ends here

_normalizers: list[Callable[[str], str]] = []


def register(name: str, provider: Callable[[], dict]) -> None:
    """A provider of dependencies: provider() -> {child: iterable of parents} (names as the sources use them)."""
    from . import objects

    def items() -> list[dict]:
        return [{"key": child, "parents": list(parents or ())} for child, parents in (provider() or {}).items()]

    items.edges_only = True
    objects.register_provider(name, items)


def register_normalizer(fn: Callable[[str], str]) -> None:
    """How the application turns a subject into the name the graph uses (applied after lower case and trimming)."""
    if fn not in _normalizers:
        _normalizers.append(fn)


def providers() -> list[str]:
    from . import objects

    return objects.providers()


def normalize(subject: str | None) -> str:
    name = str(subject or "").strip().lower()
    for fn in _normalizers:
        try:
            name = str(fn(name) or "").strip().lower()
        except Exception as exc:  # noqa: BLE001 - a bad normalizer must not lose the event
            log.warning("topology: normalizer %r failed for %r: %s", fn, name, exc)
    return name


def refresh(url: str | None = None, now: float | None = None) -> dict[str, int]:
    """Ask every provider of the directory (objects.refresh()): provider -> what it found (a provider of register():
    the number of dependencies), -1 when it failed."""
    from . import objects

    found = objects.refresh(url, now)
    counts: dict[str, int] = {}
    for origin in _edge_origins(url):
        counts[origin] = counts.get(origin, 0) + 1
    return {name: (counts.get(name, 0) if n >= 0 and getattr(objects._providers.get(name), "edges_only", False) else n)
            for name, n in found.items()}


def _edge_origins(url: str | None = None) -> list[str]:
    from ..models import MonitorLink

    with db.for_module(db.CORE, url).session() as s:
        return list(s.scalars(db.select(MonitorLink.origin)))


def invalidate() -> None:
    from . import objects

    objects.invalidate()


def parents_map(url: str | None = None, now: float | None = None) -> dict[str, set[str]]:
    """child -> its direct parents (the active objects; cached)."""
    from . import objects

    return objects.parents_map(url)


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
    """(child, parent, origin) of every dependency, sorted."""
    from ..models import MonitorLink, MonitorObject

    child, parent = db.aliased(MonitorObject), db.aliased(MonitorObject)
    with db.for_module(db.CORE, url).session() as s:
        q = (db.select(child.key, parent.key, MonitorLink.origin)
             .join(child, child.id == MonitorLink.child_id).join(parent, parent.id == MonitorLink.parent_id)
             .order_by(child.key, parent.key, MonitorLink.origin))
        return [(c, p, o) for c, p, o in s.execute(q)]
