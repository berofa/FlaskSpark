"""Where the signed action links of events land (flaskspark.core.eventlog.actions): reachable without a sign-in, the
token is the permission (it names the event and the action, expires and works once).

GET  /eventlog/action/<token>    a page naming the event and the action, with a button that runs it (a link opened
                                 by a mail program or a preview must not run anything)
POST /eventlog/action/<token>    run it (also what ntfy's «http» buttons call) -> the handler's text; JSON when
                                 asked for (Accept: application/json): {ok, message}
"""

from __future__ import annotations

from flask import jsonify, render_template_string, request
from flask_babel import gettext
from flaskspark.views.flaskspark_method_view import FlaskSparkMethodView

from flaskspark.core import eventlog
from flaskspark.core.eventlog import actions, render
from flaskspark.core.web import OPEN, user_id

PAGE = """<!doctype html>
<html lang="{{ lang }}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ heading }}</title>
<style>
  body { font-family: system-ui, sans-serif; max-inline-size: 36rem; margin: 3rem auto; padding-inline: 1rem;
         color-scheme: light dark; }
  button { font: inherit; padding: .5rem 1rem; }
</style></head>
<body>
  <h1>{{ heading }}</h1>
  {% if title %}<p><strong>{{ title }}</strong></p>{% endif %}
  <p>{{ message }}</p>
  {% if confirm %}<form method="post"><button type="submit">{{ confirm }}</button></form>{% endif %}
</body></html>"""


def _wants_json() -> bool:
    return request.accept_mimetypes.best == "application/json"


def _answer(ok: bool, heading: str, message: str, title: str = "", confirm: str = "", status: int = 200):
    if _wants_json():
        return jsonify({"ok": ok, "message": message}), status
    return render_template_string(PAGE, lang=request.accept_languages.best or "en", heading=heading, title=title,
                                  message=message, confirm=confirm), status


def _refused(exc: Exception):
    return _answer(False, gettext("Action not possible"), gettext("This link does not work (any more): %(reason)s",
                                                                  reason=str(exc)), status=410)


class EventActionView(FlaskSparkMethodView):
    url = "/eventlog/action/<token>"
    endpoint = "core_eventlog_action"
    area = OPEN

    def get(self, token: str):
        try:
            req = actions.verify(token)
        except actions.ActionError as exc:
            return _refused(exc)
        event = eventlog.get(req.event_id)
        if event is None:
            return _refused(actions.ActionError("the event is gone"))
        label = next((a.label for a in event.actions if a.name == req.action), req.action)
        return _answer(True, gettext(label), gettext("Run this action now?"), title=render.heading_of(event),
                       confirm=gettext(label))

    def post(self, token: str):
        try:
            text = actions.use(token, user_id=user_id() or None)
        except actions.ActionError as exc:
            return _refused(exc)
        return _answer(True, gettext("Done"), text)
