"""«Profile › Notifications»: the signed-in user's own notification channels and rules for the event log
(flaskspark.core.eventlog.subscriptions). Only with sign-in (404 otherwise, like the profile without one).

GET  /profile/notifications     a redirect to the profile's tab «Channels» (#8: channels and rules are tabs of
                                the profile, page_context(); their forms post JSON here, <form data-fetch>)
POST /profile/notifications     {action, …} -> {message} or {error} (400; 404 for a channel or rule that is not the
                                user's):
    add_channel {kind, name, <the kind's fields>}       update_channel {id, name, enabled, <fields>} (empty secret:
    test_channel {id}                                    kept)
    delete_channel {id}                                  save_base {severity, channels, days, start, end, resolved,
    delete_base {severity}                               throttle_minutes}
    save_rule {id?, kind ("source|type" or "source|"), subject, severity, channels, days, start, end, resolved,
               throttle_minutes, enabled}                delete_rule {id}
    set_channels {id | severity | kind, channels}: only the channels of a rule (a cell of the matrix, #9); without
               a rule for that severity or kind a new one with the defaults
    enable_webpush {subscription, name}                  disable_webpush {endpoint (the hash of the device)}
  every rule also takes: outside ("drop" | "collect"), digest_time, conditions (["provider:value", …]) and per action
  `action_mode.<name>` (auto | button | off), `action_days.<name>`, `action_start.<name>`, `action_end.<name>` (or
  actions {name: {mode, days, start, end}}).
GET  /sw.js                     the service worker of browser push (flaskspark/notify-sw.js; Service-Worker-Allowed: /)
"""

from __future__ import annotations

from pathlib import Path

from flask import abort, jsonify, make_response, redirect, render_template, request, send_file, url_for
from flask_babel import gettext
from flaskspark.views.flaskspark_method_view import FlaskSparkMethodView

from flaskspark.core import config, eventlog
from flaskspark.core.eventlog import actions as event_actions
from flaskspark.core.eventlog import channels as channel_kinds
from flaskspark.core.eventlog import conditions as condition_providers
from flaskspark.core.eventlog import subscriptions, webpush
from flaskspark.core.module import N_
from flaskspark.core.secrets import SecretKeyError
from flaskspark.core.web import OPEN, get_access, user_id

SEVERITY_LABELS = {eventlog.CRITICAL: N_("Critical"), eventlog.WARNING: N_("Warning"), eventlog.INFO: N_("Information")}
DAY_LABELS = (N_("Mon"), N_("Tue"), N_("Wed"), N_("Thu"), N_("Fri"), N_("Sat"), N_("Sun"))
MODE_LABELS = {event_actions.BUTTON: N_("As a button"), event_actions.AUTO: N_("Run automatically"),
               event_actions.OFF: N_("Off")}
SERVICE_WORKER_FILE = Path(__file__).resolve().parent.parent / "static" / "flaskspark" / "js" / "notify-sw.js"
ACTION_FIELDS = ("action_mode.", "action_days.", "action_start.", "action_end.")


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
            "icon": kind.icon if kind else "bell", "fields": kind.form_fields() if kind else (),
            "secret_field": kind.secret if kind else None, "available": channel.kind in kinds,
            "endpoint": channel.settings.get("endpoint", "") if channel.kind == webpush.KIND.key else ""}


def _webpush_key(kinds: dict) -> str:
    """The public VAPID key for the page ("" without browser push, or when it can't be made: logged)."""
    if webpush.KIND.key not in kinds:
        return ""
    try:
        return webpush.public_key()
    except Exception as exc:  # noqa: BLE001 - e.g. no APP_SECRET_KEY: the page says browser push is not possible
        import logging

        logging.getLogger(__name__).warning("web push: no key (%s)", exc)
        return ""


def _actions_of(body: dict) -> dict | None:
    """The modes of actions of a form (fields action_mode.<name>, …) or of body["actions"]; None: none given."""
    if isinstance(body.get("actions"), dict):
        return body["actions"]
    names = {key.split(".", 1)[1] for key in body if key.startswith("action_mode.")}
    if not names:
        return None
    out = {}
    for name in names:
        setting = {"mode": body.get(f"action_mode.{name}"), "start": body.get(f"action_start.{name}"),
                   "end": body.get(f"action_end.{name}")}
        if f"action_days.{name}" in body:
            setting["days"] = body[f"action_days.{name}"]
        out[name] = setting
    return out


def _split_kind(value) -> tuple[str | None, str | None]:
    """The select's "source|type" (or "source|": any type of the source) as source and type."""
    text = str(value or "").strip()
    if not text:
        return None, None
    source, _, type_ = text.partition("|")
    return source.strip() or None, type_.strip() or None


def _simple(rule) -> bool:
    """A rule that is just «this type, these channels»: no subject, no severity, no condition (one row of the
    matrix); its window, summary and actions may be anything (the dialog)."""
    return not (rule.subject or rule.severity or rule.conditions)


def matrix(rules, found) -> dict:
    """The tab «Rules» as a matrix (#9): base rules per severity, then per source a row for «every type» and one per
    type (the types of the log the user may see, `found` [(source, type)], and those the rules name). A row holds the
    simple rule of its (source, type) (_simple, the first by id) or None, and the other rules of it (a subject, a
    severity or conditions: rows of their own below). Rules without a source (a subject or type only) come last.

    {"base": [(severity, rule | None)], "sources": [{"source", "rows": [{"key", "source", "type", "rule", "more"}]}],
     "other": [rule]}"""
    base = {severity: next((r for r in rules if r.is_base and r.severity == severity), None)
            for severity in subscriptions.BASE_SEVERITIES}
    exceptions = sorted((r for r in rules if not r.is_base), key=lambda r: r.id)
    pairs = {(source, type_) for source, type_ in found}
    pairs |= {(r.source, r.type) for r in exceptions if r.source and r.type}
    sources = sorted({source for source, _type in pairs} | {r.source for r in exceptions if r.source})
    groups = []
    for source in sources:
        rows = []
        for type_ in [None] + sorted(t for s_, t in pairs if s_ == source):
            mine = [r for r in exceptions if r.source == source and r.type == type_]
            simple = next((r for r in mine if _simple(r)), None)
            rows.append({"key": f"{source}|{type_ or ''}", "source": source, "type": type_, "rule": simple,
                         "more": [r for r in mine if r is not simple]})
        groups.append({"source": source, "rows": rows, "rules": sum(bool(r["rule"]) + len(r["more"]) for r in rows)})
    return {"base": list(base.items()), "sources": groups, "other": [r for r in exceptions if not r.source]}


def page_context(cfg=None) -> dict:
    """What the tabs «Channels» and «Rules» of the profile show (flaskspark/profile.html): the signed-in user's
    channels, the kinds to add, the base rules, the exceptions and what their forms offer."""
    cfg = cfg or config.load()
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
    table = matrix(rules, found)
    providers = [(p.key, p.label, p.choices(cfg)) for p in condition_providers.providers().values()]
    return {"channels": mine, "kinds": kinds, "base": base, "exceptions": exceptions, "kind_options": options,
            "matrix": table,
            "severity_labels": SEVERITY_LABELS, "day_labels": DAY_LABELS, "cfg": cfg, "providers": providers,
            "known_actions": event_actions.registered(), "mode_labels": MODE_LABELS,
            "webpush_key": _webpush_key(kinds),
            "service_worker": (cfg.section("notifications") or {}).get("service_worker") or webpush.SERVICE_WORKER,
            "condition_label": condition_providers.label_of,
            "channel_names": lambda rule: [names[c] for c in rule.channels if c in names]}


class NotificationsPageView(FlaskSparkMethodView):
    url = "/profile/notifications"
    endpoint = "core_profile_notifications"
    area = OPEN

    def get(self):
        """?form=<rule id>|base-<severity>: that rule's form as a fragment (a dialog of the tab «Rules» loads it when
        it opens, #19). Otherwise the old address: the channels and rules are tabs of the profile now (#8)."""
        if not available():
            abort(404)
        key = request.args.get("form")
        if key is None:
            return redirect(url_for("core_profile") + "#channels")
        return self._form(user_id(), key)

    @staticmethod
    def _form(uid, key: str):
        rules = subscriptions.rules_of(uid)
        severity = None
        if key.startswith("base-"):
            severity = key.removeprefix("base-")
            if severity not in subscriptions.BASE_SEVERITIES:
                abort(404)
            rule = next((r for r in rules if r.is_base and r.severity == severity), None)
            form_id = f"rule-dialog-base-{severity}-form"
        else:
            rule = next((r for r in rules if not r.is_base and str(r.id) == key), None)
            if rule is None:
                abort(404)
            form_id = f"rule-dialog-{rule.id}-form"
        html = render_template("flaskspark/profile-rule-fragment.html", form_id=form_id, rule=rule, severity=severity,
                               notify_url=url_for("core_profile_notifications"), **page_context())
        response = make_response(html)
        response.mimetype = "text/html"
        response.headers["Cache-Control"] = "no-store"
        return response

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

    def _do_enable_webpush(self, uid, body, cfg):
        if webpush.KIND.key not in channel_kinds.available(cfg):
            return _fail(gettext("This kind of channel is not available."))
        try:
            _channel, created = webpush.enable(uid, body.get("subscription"), str(body.get("name") or "")[:100], cfg)
        except channel_kinds.ChannelError as error:
            return _fail(_message(error))
        return jsonify({"message": gettext("Notifications are on for this device.") if created
                        else gettext("This device was enabled already: switched on again.")})

    def _do_disable_webpush(self, uid, body, cfg):
        webpush.disable(uid, str(body.get("endpoint") or ""))
        return jsonify({"message": gettext("Notifications are off for this device.")})

    # --- rules -------------------------------------------------------------------------------------------------------
    @staticmethod
    def _rule_data(body: dict, current=None) -> dict:
        """The rule's data of a form; the modes of actions the form does not show stay as they are."""
        data = {k: body.get(k) for k in ("channels", "start", "end", "resolved", "throttle_minutes", "outside",
                                         "digest_time", "conditions")}
        if "days" in body:
            data["days"] = body["days"]
        given = _actions_of(body)
        kept = dict(current.actions) if current is not None else {}
        data["actions"] = kept if given is None else {**kept, **given}
        return data

    def _do_save_base(self, uid, body, cfg):
        severity = str(body.get("severity") or "")
        if severity not in subscriptions.BASE_SEVERITIES:
            return _fail(gettext("Unknown severity."))
        current = next((r for r in subscriptions.rules_of(uid) if r.is_base and r.severity == severity), None)
        subscriptions.save_rule(uid, {**self._rule_data(body, current), "severity": severity},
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
        current = None
        if body.get("id"):
            current = next((r for r in subscriptions.rules_of(uid) if str(r.id) == str(body.get("id"))), None)
        data = {**self._rule_data(body, current), "source": source, "type": type_, "subject": body.get("subject"),
                "severity": body.get("severity") or None, "enabled": body.get("enabled", True)}
        if not (source or type_ or str(body.get("subject") or "").strip()):
            return _fail(gettext("An exception needs a type, a source or a subject."))
        subscriptions.save_rule(uid, data, rule_id=body.get("id") or None)
        return jsonify({"message": gettext("Rule saved.")})

    def _do_set_channels(self, uid, body, cfg):
        """A cell of the matrix: only the channels of the rule change (its window, summary, conditions and actions
        stay); a severity or a kind without a rule gets a new one with the defaults."""
        channels = body.get("channels") or []
        rules = subscriptions.rules_of(uid)
        if body.get("id"):
            current = next((r for r in rules if str(r.id) == str(body.get("id"))), None)
            if current is None:
                raise subscriptions.NotFound(N_("Unknown rule."))
        elif body.get("severity"):
            severity = str(body.get("severity"))
            if severity not in subscriptions.BASE_SEVERITIES:
                return _fail(gettext("Unknown severity."))
            current = next((r for r in rules if r.is_base and r.severity == severity), None)
            if current is None:
                subscriptions.save_rule(uid, {"severity": severity, "channels": channels})
                return jsonify({"message": gettext("Rule saved.")})
        else:
            source, type_ = _split_kind(body.get("kind"))
            if not (source or type_):
                return _fail(gettext("An exception needs a type, a source or a subject."))
            current = next((r for r in rules if r.source == source and r.type == type_ and _simple(r)), None)
            if current is None:
                subscriptions.save_rule(uid, {"source": source, "type": type_, "channels": channels})
                return jsonify({"message": gettext("Rule saved.")})
        data = {key: getattr(current, key) for key in ("severity", "source", "type", "subject", "days", "start", "end",
                                                       "resolved", "throttle_minutes", "enabled", "outside",
                                                       "digest_time", "actions")}
        data["conditions"] = [f"{c['provider']}:{c['value']}" for c in current.conditions]
        subscriptions.save_rule(uid, {**data, "channels": channels}, rule_id=current.id)
        return jsonify({"message": gettext("Rule saved.")})

    def _do_delete_rule(self, uid, body, cfg):
        subscriptions.delete_rule(uid, body.get("id"))
        return jsonify({"message": gettext("Rule removed.")})


class ServiceWorkerView(FlaskSparkMethodView):
    """The service worker of browser push at the root (so it may control the whole application; flaskspark.core
    .eventlog.webpush): shows the messages, also without an open page."""

    url = "/sw.js"
    endpoint = "core_service_worker"
    area = OPEN

    def get(self):
        response = send_file(SERVICE_WORKER_FILE, mimetype="text/javascript", max_age=0)
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache"
        return response
