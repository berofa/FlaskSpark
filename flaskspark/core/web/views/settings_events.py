"""The settings' tab «Events» (#10, admins; flaskspark/settings-events.html): maintenances, the severity per type of
event and the jobs with their schedules (flaskspark.core.eventlog: maintenance, store.set_severity, jobs). The pages
for everyone (event log, jobs of an application) only show them.

POST /settings/events   JSON (or a form) with an «action»:
    maintenance_start {subject, minutes, reason}      maintenance_end {id}
    severity {kind ("source|type"), severity (empty: the source's)}
    save_job {source, subject, schedule, grace (minutes, empty: the schedule's default), label}: also a job without a
             run yet (it counts as missing once it is due)
    delete_job {source, subject}: its schedule and label (its runs stay in the event log)
  -> {ok, message}; 400 (a value that does not fit), 404 (no such maintenance)
"""

from __future__ import annotations

from datetime import datetime

from flask import jsonify, request
from flask_babel import format_datetime, gettext
from flaskspark.views.flaskspark_method_view import FlaskSparkMethodView

from flaskspark.core import eventlog
from flaskspark.core.eventlog import jobs, maintenance
from flaskspark.core.module import N_
from flaskspark.core.web import ADMIN, user_id

SEVERITY_LABELS = {eventlog.CRITICAL: N_("Critical"), eventlog.WARNING: N_("Warning"), eventlog.INFO: N_("Information"),
                   eventlog.LOG: N_("Log only")}


def _ok(message: str):
    return jsonify({"ok": True, "message": message})


def _fail(message: str, status: int = 400):
    return jsonify({"ok": False, "error": message}), status


def when(ts: float | None) -> str:
    """A time short, in the visitor's language and time zone ("" for none)."""
    return format_datetime(datetime.fromtimestamp(ts), "short") if ts else ""


def page_context() -> dict:
    """What the tab shows: running maintenances, the types of the log with the severity an admin set, the jobs."""
    overrides = eventlog.severities()
    kinds = sorted(set(eventlog.kinds()) | set(overrides))
    return {
        "maintenances": [{**m.to_dict(), "until": when(m.ends)} for m in maintenance.active()],
        "maintenance_max": maintenance.MAX_MINUTES,
        "severity_kinds": [{"source": s, "type": t, "key": f"{s}|{t}", "severity": overrides.get((s, t), "")}
                           for s, t in kinds],
        "severity_labels": SEVERITY_LABELS,
        "jobs": [{"source": j.source, "subject": j.subject, "key": f"{j.source}|{j.subject}", "label": j.label,
                  "schedule": j.schedule, "grace_minutes": j.grace_minutes, "missing": j.missing,
                  "last": when(j.last.started) if j.last else "", "last_ok": j.last.ok if j.last else None}
                 for j in jobs.overview()],
    }


class SettingsEventsApiView(FlaskSparkMethodView):
    url = "/settings/events"
    endpoint = "core_settings_events"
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

    def _do_maintenance_start(self, body):
        try:
            maintenance.start(str(body.get("subject") or ""), body.get("minutes"), str(body.get("reason") or ""),
                              by=self._by())
        except maintenance.MaintenanceError:
            return _fail(gettext("A maintenance needs a subject and 1 to %(max)s minutes.",
                                 max=maintenance.MAX_MINUTES))
        return _ok(gettext("Maintenance started."))

    def _do_maintenance_end(self, body):
        try:
            ended = maintenance.end(int(body.get("id") or 0), by=self._by())
        except (TypeError, ValueError):
            ended = None
        if ended is None:
            return _fail(gettext("No such maintenance (any more)."), 404)
        return _ok(gettext("Maintenance ended."))

    def _do_severity(self, body):
        source, _sep, type_ = str(body.get("kind") or "").partition("|")
        severity = str(body.get("severity") or "") or None
        if not source or not type_ or (severity is not None and severity not in eventlog.SEVERITIES):
            return _fail(gettext("Unknown type or severity."))
        eventlog.set_severity(source, type_, severity, user_id())
        return _ok(gettext("Severity saved."))

    def _do_save_job(self, body):
        source, subject = str(body.get("source") or "").strip(), str(body.get("subject") or "").strip()
        if not source or not subject:
            return _fail(gettext("A job needs a source and a name."))
        grace = str(body.get("grace") or "").strip()
        try:
            jobs.set_schedule(source[:64], subject[:200], str(body.get("schedule") or ""),
                              int(grace) if grace else None, str(body.get("label") or ""), by=self._by())
        except (jobs.ScheduleError, ValueError) as exc:
            return _fail(gettext("Schedule not possible: %(reason)s", reason=str(exc)))
        return _ok(gettext("Job saved."))

    def _do_delete_job(self, body):
        jobs.set_schedule(str(body.get("source") or ""), str(body.get("subject") or ""), by=self._by())
        return _ok(gettext("Job removed."))
