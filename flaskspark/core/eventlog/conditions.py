"""Conditions of notification rules (flaskspark.core.eventlog.subscriptions): states of the world an application knows
(«holiday mode on», «night mode», «nobody home»), offered by providers the modules register. A rule may name
conditions in addition to its time window; at delivery time all of them must hold, else the event counts as outside
the window (dropped, or collected for the summary, as the rule says).

    conditions.register(conditions.ConditionProvider(
        "home", N_("Home"),
        options=((("holiday", N_("Holiday mode on")), ("away", N_("Nobody home")))),   # or a function cfg -> pairs
        evaluate=lambda value, ctx: home_state(value)))                              # True, False or None (unknown)

- options: (value, label) pairs (labels English source texts), or a function cfg -> pairs, computed when the page is
  rendered.
- evaluate(value, context) -> True, False or None (not known now, e.g. the source is down). context: Context(user_id,
  event, now). An exception counts as None.
- Not known (None, an exception, a provider that is not registered (any more)): the condition does not hold, and a
  line is logged.
- A rule stores its conditions as [{"provider": key, "value": value}].

FlaskSpark registers no provider of its own; fixed(key, label, states) makes a provider with fixed answers (tests).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .model import Event

log = logging.getLogger(__name__)

MAX_CONDITIONS = 10


@dataclass(frozen=True)
class Context:
    """What a provider may look at: the user whose rule it is, the event, the time (seconds since the epoch)."""

    user_id: int
    event: Event | None
    now: float


@dataclass(frozen=True)
class ConditionProvider:
    """A source of conditions: key, label (an English source text), options ((value, label) pairs or a function
    cfg -> pairs) and evaluate(value, context) -> True, False or None (unknown)."""

    key: str
    label: str
    evaluate: Callable[[str, Context], bool | None]
    options: tuple[tuple[str, str], ...] | Callable[[object], Iterable[tuple[str, str]]] = ()

    def choices(self, cfg=None) -> list[tuple[str, str]]:
        """The options now ([] when they can't be computed: logged)."""
        found = self.options
        if callable(found):
            if cfg is None:
                from .. import config

                cfg = config.load()
            try:
                found = found(cfg)
            except Exception as exc:  # noqa: BLE001 - e.g. the source is down: no options now
                log.warning("condition provider %s: no options (%s)", self.key, exc)
                return []
        return [(str(value), str(label)) for value, label in (found or ())]

    def check(self, value: str, context: Context) -> bool | None:
        """The answer for one value (None: unknown; an exception is logged and unknown)."""
        try:
            answer = self.evaluate(value, context)
        except Exception as exc:  # noqa: BLE001 - a broken source must not stop the notifications
            log.warning("condition %s=%s: not evaluated (%s)", self.key, value, exc)
            return None
        return None if answer is None else bool(answer)


_providers: dict[str, ConditionProvider] = {}


def register(provider: ConditionProvider) -> ConditionProvider:
    """A provider of conditions (a module, in Module.register()); the same key again replaces it."""
    if not isinstance(provider, ConditionProvider):
        raise TypeError("a ConditionProvider is needed")
    if not provider.key or len(provider.key) > 64 or ":" in provider.key:
        raise ValueError(f"a condition provider's key is 1 to 64 characters without ':' (not {provider.key!r})")
    _providers[provider.key] = provider
    return provider


def unregister(key: str) -> None:
    _providers.pop(key, None)


def providers() -> dict[str, ConditionProvider]:
    return dict(_providers)


def get(key: str) -> ConditionProvider | None:
    return _providers.get(key)


def holds(conditions: Iterable[dict], context: Context) -> bool:
    """Do all conditions hold? An unknown answer (None, an unknown provider) does not hold, and is logged."""
    for condition in conditions or ():
        key, value = str(condition.get("provider") or ""), str(condition.get("value") or "")
        provider = _providers.get(key)
        answer = provider.check(value, context) if provider is not None else None
        if answer is None:
            log.info("condition %s=%s of user %s: not known now, counts as not met", key, value, context.user_id)
            return False
        if not answer:
            return False
    return True


def label_of(condition: dict) -> tuple[str, str]:
    """(provider label, option label) of a stored condition, both English source texts (or the raw keys)."""
    key, value = str(condition.get("provider") or ""), str(condition.get("value") or "")
    provider = _providers.get(key)
    if provider is None:
        return key, value
    return provider.label, dict(provider.choices()).get(value, value)


@dataclass
class Fixed:
    """Answers of a provider made by fixed(): value -> True, False or None; change them in a test."""

    states: dict = field(default_factory=dict)

    def __call__(self, value: str, context: Context) -> bool | None:
        return self.states.get(value)


def fixed(key: str, label: str, states: dict[str, bool | None], labels: dict[str, str] | None = None
          ) -> ConditionProvider:
    """A provider with fixed answers (not registered): for tests and examples. provider.evaluate.states changes them."""
    return ConditionProvider(key, label, evaluate=Fixed(dict(states)),
                             options=tuple((v, (labels or {}).get(v, v)) for v in states))
