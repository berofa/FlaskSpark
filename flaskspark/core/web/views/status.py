"""Status of the application's services for the status tiles (flaskspark.core.status: the tiles of the core and the
modules). The tiles of the status column (StatusTile.PLACE = PANEL): admins only, or everyone who may use the app with
config.yaml `status.everyone: true` (everybody sees when something does not run). The tiles a module puts into the
navigation (PLACE = NAV): everyone who may use the app.

GET /api/status/services[?place=panel|nav] -> {services: [{key, name, service, group, group_key, place, level, summary,
                                                details, instances, href}], ts}
    without place: every tile (as for the status column)
"""

from __future__ import annotations

import time

from flask import abort, jsonify, request
from flaskspark.views.flaskspark_method_view import FlaskSparkMethodView

from flaskspark.core import config, status
from flaskspark.core.web import ADMIN, OPEN, can


def everyone() -> bool:
    """config.yaml `status.everyone`: the services' status for everyone, not only the admins."""
    return bool(config.load().section("status").get("everyone", False))


class ServicesStatusView(FlaskSparkMethodView):
    url = "/api/status/services"
    endpoint = "api_status_services"
    area = OPEN  # the navigation's tiles for everyone; the rest admins, or everyone with status.everyone (below)

    def get(self):
        place = request.args.get("place") or None
        if place is not None and place not in status.PLACES:
            abort(400)
        if place != status.NAV and not can(ADMIN) and not everyone():
            abort(403)
        return jsonify({"services": status.collect(config.load(), place=place), "ts": time.time()})
