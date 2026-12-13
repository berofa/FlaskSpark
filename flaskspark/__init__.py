"""
Initialization for the FlaskSpark package.

The key symbols (FlaskSpark, db, migrate, login_manager) are imported on first use, so a process that only needs a
small part of the package (e.g. the event client `flaskspark-event` on a host without the application) does not load
Flask and its extensions.
"""

from __future__ import annotations

__all__ = ["FlaskSpark", "db", "migrate", "login_manager"]


def __getattr__(name: str):
    if name in __all__:
        from . import app

        return getattr(app, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted([*globals(), *__all__])
