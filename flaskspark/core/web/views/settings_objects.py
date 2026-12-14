"""The settings' tab «Objects» (#11, admins; flaskspark/settings-objects.html): the monitored objects
(flaskspark.core.eventlog.objects) with a filter; an object is edited in a dialog (kind, name, dependencies, checks),
shared with roles (<ui-share-dialog>, read: its events are visible to that role), switched off or on, and one a
provider found is adopted (kept for good) or removed.

POST /settings/objects   JSON (or a form) with an «action»:
    save_object {id (empty: new), key, kind, name, parents (keys, comma separated or a list),
                 check.<name>.enabled, check.<name>.<field>}: the checks of the form; the others (e.g. a job's
                 schedule) stay
    set_active {id, active}      adopt {id}      delete_object {id}
  -> {ok, message}; 400 (a value that does not fit), 404 (no such object)
"""

from __future__ import annotations

from flask import jsonify, request
from flask_babel import gettext
from flaskspark.views.flaskspark_method_view import FlaskSparkMethodView

from flaskspark.core.eventlog import objects
from flaskspark.core.web import ADMIN, get_access, user_id
from flaskspark.core.web.views.settings_events import when

TRUE = {"1", "true", "on", "yes"}


def _ok(message: str):
    return jsonify({"ok": True, "message": message})


def _fail(message: str, status: int = 400):
    return jsonify({"ok": False, "error": message}), status


def _flag(value) -> bool:
    return value is True or str(value or "").strip().lower() in TRUE


def page_context() -> dict:
    """What the tab shows: every object (by key) with its state, the kinds and the checks one can edit."""
    found = objects.all()
    return {
        "objects": [{**o.to_dict(), "found": o.found, "seen_text": when(o.seen),
                     "checks_on": sorted(name for name, c in o.checks.items() if c.get("enabled")),
                     "state": "off" if not o.active else ("found" if o.found else "on")} for o in found],
        "kinds": objects.KINDS,
        "checks": [c for name, c in sorted(objects.CHECKS.items())],
        "keys": [o.key for o in found],
        "share": bool(get_access().signed_in),
        "share_type": objects.SHARE_TYPE,
    }


def _parents(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [p for p in (part.strip() for part in str(value or "").split(",")) if p]


def _checks_from(body, before: dict) -> dict:
    """The checks of the form (check.<name>.<field>) over those it does not edit."""
    out = {name: dict(settings) for name, settings in before.items()}
    for name, check in objects.CHECKS.items():
        prefix = f"check.{name}."
        if not any(str(k).startswith(prefix) for k in body.keys()):
            continue
        settings = dict(out.get(name) or {})
        settings["enabled"] = _flag(body.get(prefix + "enabled"))
        for field, _label in check.fields:
            value = str(body.get(prefix + field) or "").strip()[:300]
            if value:
                settings[field] = value
            else:
                settings.pop(field, None)
        if settings == {"enabled": False}:  # off and nothing set: not kept
            out.pop(name, None)
        else:
            out[name] = settings
    return out


class SettingsObjectsApiView(FlaskSparkMethodView):
    url = "/settings/objects"
    endpoint = "core_settings_objects"
    area = ADMIN

    def post(self):
        body = (request.get_json(silent=True) if request.is_json else request.form) or {}
        handler = getattr(self, f"_do_{body.get('action') or ''}", None)
        if handler is None:
            return _fail(gettext("Unknown action."))
        return handler(body)

    @staticmethod
    def _by() -> str:
        return str(user_id() or "")

    @staticmethod
    def _id(body) -> int | None:
        try:
            return int(body.get("id") or 0) or None
        except (TypeError, ValueError):
            return None

    def _do_save_object(self, body):
        object_id = self._id(body)
        before = objects.get(object_id) if object_id else None
        if object_id and before is None:
            return _fail(gettext("The object is gone."), 404)
        data = {"key": body.get("key"), "kind": body.get("kind"), "name": body.get("name"),
                "parents": _parents(body.get("parents")), "checks": _checks_from(body, before.checks if before else {})}
        try:
            objects.save(data, object_id, by=self._by())
        except objects.ObjectError as exc:
            return _fail(gettext(exc.template, **exc.params))
        return _ok(gettext("Object saved."))

    def _do_set_active(self, body):
        object_id = self._id(body)
        if not object_id or objects.get(object_id) is None:
            return _fail(gettext("The object is gone."), 404)
        active = _flag(body.get("active"))
        objects.set_active(object_id, active, by=self._by())
        return _ok(gettext("Object switched on.") if active else gettext("Object switched off."))

    def _do_adopt(self, body):
        object_id = self._id(body)
        if not object_id or objects.get(object_id) is None:
            return _fail(gettext("The object is gone."), 404)
        objects.adopt(object_id, by=self._by())
        return _ok(gettext("Object adopted."))

    def _do_delete_object(self, body):
        object_id = self._id(body)
        if not object_id or objects.get(object_id) is None:
            return _fail(gettext("The object is gone."), 404)
        objects.delete(object_id)
        return _ok(gettext("Object removed."))
