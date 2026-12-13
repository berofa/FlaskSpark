"""«Profile › Notifications»: the signed-in user's own notification channels and rules for the event log
(flaskspark.core.eventlog.subscriptions). Only with sign-in (404 otherwise, like the profile without one).

GET  /profile/notifications     the page (server-rendered; its forms post JSON, <form data-fetch>, flaskspark/forms.js)
POST /profile/notifications     {action, …} -> {message} or {error} (400; 404 for a channel or rule that is not the
                                user's):
    add_channel {kind, name, <the kind's fields>}       update_channel {id, name, enabled, <fields>} (empty secret:
    test_channel {id}                                    kept)
    delete_channel {id}                                  save_base {severity, channels, days, start, end, resolved,
    delete_base {severity}                               throttle_minutes}
    save_rule {id?, kind ("source|type" or "source|"), subject, severity, channels, days, start, end, resolved,
               throttle_minutes, enabled}                delete_rule {id}
"""

from __future__ import annotations

from flask import abort, jsonify, render_template, request
from flask_babel import gettext
from flaskspark.views.flaskspark_method_view import FlaskSparkMethodView

from flaskspark.core import config, eventlog
from flaskspark.core.eventlog import channels as channel_kinds
from flaskspark.core.eventlog import subscriptions
from flaskspark.core.module import N_
from flaskspark.core.secrets import SecretKeyError
from flaskspark.core.web import OPEN, get_access, user_id

SEVERITY_LABELS = {eventlog.CRITICAL: N_("Critical"), eventlog.WARNING: N_("Warning"), eventlog.INFO: N_("Information")}
DAY_LABELS = (N_("Mon"), N_("Tue"), N_("Wed"), N_("Thu"), N_("Fri"), N_("Sat"), N_("Sun"))


def available() -> bool:
    """The page exists for the visitor: a sign-in (RoleAccess) and a signed-in user."""
    return bool(get_access().signed_in and user_id())


def _message(error) -> str:
    params = {k: gettext(v) if k == "label" and isinstance(v, str) else v
              for k, v in (getattr(error, "params", {}) or {}).items()}
    template = getattr(error, "template", None)
    return gettext(template, **params) if template else str(error)


def _fail(text: str, status: int = 400):
    return jsonify({"error": text}), status


def _channel_data(channel, kinds: dict) -> dict:
    kind = channel_kinds.get(channel.kind)
    return {"id": channel.id, "kind": channel.kind, "name": channel.name, "settings": channel.settings,
            "enabled": channel.enabled, "tested": channel.tested, "test_error": channel.test_error,
            "has_secret": bool(channel.secret_enc), "label": gettext(kind.label) if kind else channel.kind,
            "icon": kind.icon if kind else "bell", "fields": kind.fields if kind else (),
            "secret_field": kind.secret if kind else None, "available": channel.kind in kinds}


def _split_kind(value) -> tuple[str | None, str | None]:
    """The select's "source|type" (or "source|": any type of the source) as source and type."""
    text = str(value or "").strip()
    if not text:
        return None, None
    source, _, type_ = text.partition("|")
    return source.strip() or None, type_.strip() or None


class NotificationsPageView(FlaskSparkMethodView):
    url = "/profile/notifications"
    endpoint = "core_profile_notifications"
    area = OPEN

    def get(self):
        if not available():
            abort(404)
        cfg = config.load()
        uid = user_id()
        kinds = channel_kinds.available(cfg)
        mine = [_channel_data(c, kinds) for c in subscriptions.channels_of(uid)]
        rules = subscriptions.rules_of(uid)
        base = {severity: next((r for r in rules if r.is_base and r.severity == severity), None)
                for severity in subscriptions.BASE_SEVERITIES}
        exceptions = [r for r in rules if not r.is_base]
        areas = subscriptions.user_areas(uid, cfg)
        found = eventlog.kinds(None if areas is None else list(areas))
        options = []
        for source in sorted({source for source, _type in found}):
            options.append((f"{source}|", gettext("%(source)s (every type)", source=source)))
            options += [(f"{s}|{t}", f"{s} · {t}") for s, t in found if s == source]
        names = {c["id"]: c["name"] for c in mine}
        return render_template("flaskspark/notifications.html", channels=mine, kinds=kinds, base=base,
                               exceptions=exceptions, kind_options=options, severity_labels=SEVERITY_LABELS,
                               day_labels=DAY_LABELS,
                               channel_names=lambda rule: [names[c] for c in rule.channels if c in names])

    def post(self):
        if not available():
            abort(404)
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "")
        handler = getattr(self, f"_do_{action}", None)
        if handler is None:
            return _fail(gettext("Unknown action."))
        try:
            return handler(user_id(), body, config.load())
        except subscriptions.NotFound as error:
            return _fail(_message(error), 404)
        except (eventlog.EventError, SecretKeyError) as error:
            return _fail(_message(error))

    # --- channels ----------------------------------------------------------------------------------------------------
    def _do_add_channel(self, uid, body, cfg):
        subscriptions.add_channel(uid, str(body.get("kind") or ""), str(body.get("name") or ""), body, cfg)
        return jsonify({"message": gettext("Channel added.")})

    def _do_update_channel(self, uid, body, cfg):
        enabled = body.get("enabled")
        subscriptions.update_channel(uid, body.get("id"), name=body.get("name"), settings=body,
                                     enabled=None if enabled is None else bool(enabled))
        return jsonify({"message": gettext("Channel saved.")})

    def _do_test_channel(self, uid, body, cfg):
        error = subscriptions.send_test(uid, body.get("id"), cfg)
        if error:
            return _fail(gettext("The test message did not go out: %(error)s", error=error))
        return jsonify({"message": gettext("Test message sent.")})

    def _do_delete_channel(self, uid, body, cfg):
        subscriptions.delete_channel(uid, body.get("id"))
        return jsonify({"message": gettext("Channel removed.")})

    # --- rules -------------------------------------------------------------------------------------------------------
    @staticmethod
    def _rule_data(body: dict) -> dict:
        data = {k: body.get(k) for k in ("channels", "start", "end", "resolved", "throttle_minutes")}
        if "days" in body:
            data["days"] = body["days"]
        return data

    def _do_save_base(self, uid, body, cfg):
        severity = str(body.get("severity") or "")
        if severity not in subscriptions.BASE_SEVERITIES:
            return _fail(gettext("Unknown severity."))
        current = next((r for r in subscriptions.rules_of(uid) if r.is_base and r.severity == severity), None)
        subscriptions.save_rule(uid, {**self._rule_data(body), "severity": severity},
                                rule_id=current.id if current else None)
        return jsonify({"message": gettext("Rule saved.")})

    def _do_delete_base(self, uid, body, cfg):
        severity = str(body.get("severity") or "")
        for rule in subscriptions.rules_of(uid):
            if rule.is_base and rule.severity == severity:
                subscriptions.delete_rule(uid, rule.id)
        return jsonify({"message": gettext("Rule removed.")})

    def _do_save_rule(self, uid, body, cfg):
        source, type_ = _split_kind(body.get("kind"))
        data = {**self._rule_data(body), "source": source, "type": type_, "subject": body.get("subject"),
                "severity": body.get("severity") or None, "enabled": body.get("enabled", True)}
        if not (source or type_ or str(body.get("subject") or "").strip()):
            return _fail(gettext("An exception needs a type, a source or a subject."))
        subscriptions.save_rule(uid, data, rule_id=body.get("id") or None)
        return jsonify({"message": gettext("Rule saved.")})

    def _do_delete_rule(self, uid, body, cfg):
        subscriptions.delete_rule(uid, body.get("id"))
        return jsonify({"message": gettext("Rule removed.")})
