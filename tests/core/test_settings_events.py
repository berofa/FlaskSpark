"""#10: the settings' tab «Events» (admins): maintenances, the severity per type and the jobs (also set up before their
first run, edited in a dialog, removed)."""

from __future__ import annotations

import re

import pytest

from flaskspark.core import db, eventlog
from flaskspark.core.eventlog import jobs, maintenance
from tests.core.sso import client_for, sso_app


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "a key for the tests")


@pytest.fixture(scope="module")
def sso(app):
    with sso_app() as found:
        yield found


@pytest.fixture()
def tables(app):
    from flaskspark.core.eventlog import objects
    from flaskspark.core.models import EventMaintenance, EventRow, EventSeverity, MonitorLink, MonitorObject

    def clear():
        with db.for_module(db.CORE).session() as s:
            for model in (MonitorLink, MonitorObject, EventMaintenance, EventSeverity, EventRow):
                s.execute(db.delete(model))
        objects.invalidate()

    clear()
    yield
    clear()


def post(client, **body):
    return client.post("/settings/events", json=body)


def test_the_tab_events_of_the_settings(sso, tables):
    admin = client_for(sso, "admin")
    eventlog.report(eventlog.Event(source="monitor", type="host.down", subject="web", title="Down"))
    jobs.set_schedule("backup", "nightly", "02:00", 30, "Nightly backup")
    maintenance.start("web", 30, "update")

    html = admin.get("/settings").get_data(as_text=True)
    panel = re.search(r'<ui-tab-panel[^>]*name="events".*?</ui-tab-panel>', html, re.S).group(0)
    assert "data-settings-maintenance" in panel and "data-settings-severities" in panel and "data-settings-jobs" in panel
    assert 'data-severity-row="monitor|host.down"' in panel
    assert 'data-job-row="backup|nightly"' in panel and "Nightly backup" in panel and "02:00" in panel
    assert 'id="job-dialog-new"' in panel and "data-maintenance-row" in panel
    assert all(f'action="/settings/events"' in form for form in re.findall(r"<form[^>]*data-fetch[^>]*>", panel))
    assert "<details" not in panel


def test_maintenance_start_and_end(sso, tables):
    admin = client_for(sso, "admin")
    assert post(admin, action="maintenance_start", subject="web", minutes="45", reason="update").status_code == 200
    (m,) = maintenance.active()
    assert (m.subject, m.reason) == ("web", "update")
    assert post(admin, action="maintenance_start", subject="", minutes="45").status_code == 400
    assert post(admin, action="maintenance_start", subject="web", minutes="0").status_code == 400
    assert post(admin, action="maintenance_end", id=m.id).status_code == 200
    assert maintenance.active() == []
    assert post(admin, action="maintenance_end", id=m.id).status_code == 404


def test_the_severity_per_type(sso, tables):
    admin = client_for(sso, "admin")
    assert post(admin, action="severity", kind="monitor|host.down", severity="critical").status_code == 200
    assert eventlog.severities() == {("monitor", "host.down"): "critical"}
    assert post(admin, action="severity", kind="monitor|host.down", severity="").status_code == 200
    assert eventlog.severities() == {}
    assert post(admin, action="severity", kind="monitor|host.down", severity="nope").status_code == 400
    assert post(admin, action="severity", kind="", severity="critical").status_code == 400


def test_jobs_set_up_before_their_first_run_edited_and_removed(sso, tables):
    admin = client_for(sso, "admin")
    assert post(admin, action="save_job", source="backup", subject="nightly", schedule="02:00", grace="30",
                label="Nightly backup").status_code == 200
    (job,) = jobs.overview()
    assert (job.source, job.subject, job.schedule, job.grace_minutes, job.label, job.last) == (
        "backup", "nightly", "02:00", 30, "Nightly backup", None)
    # edited: an empty grace is the schedule's default
    assert post(admin, action="save_job", source="backup", subject="nightly", schedule="every 6h", grace="",
                label="Backup").status_code == 200
    (job,) = jobs.overview()
    assert (job.schedule, job.grace_minutes, job.label) == ("every 6h", None, "Backup")
    assert post(admin, action="save_job", source="backup", subject="nightly", schedule="whenever").status_code == 400
    assert post(admin, action="save_job", source="", subject="nightly", schedule="every 6h").status_code == 400
    assert post(admin, action="delete_job", source="backup", subject="nightly").status_code == 200
    assert jobs.overview() == []


def test_only_admins(sso, tables):
    user = client_for(sso, "user")
    assert post(user, action="severity", kind="monitor|host.down", severity="critical").status_code in (302, 403)
    assert eventlog.severities() == {}
    assert user.get("/settings").status_code in (302, 403)
