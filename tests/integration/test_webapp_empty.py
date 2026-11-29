"""In Docker the web container starts before the first pipeline run has published anything:
the dashboard must work on an empty warehouse, and say so."""

from __future__ import annotations

import re

from pipeline.migrate import migrate
from tests.integration.test_webapp import FUNNEL_TILES, USER_ENV, call, signed_in
from webapp.app import create_app


def test_dashboard_before_the_first_run(empty_db, settings):
    migrate(empty_db)
    name = re.search(r"dbname=(\S+)", empty_db).group(1)
    config = {"DATABASE_URL": settings.db.url(database=name), "SECRET_KEY": "t", "USER_ENV": USER_ENV}
    app = create_app(config)
    client = signed_in(app, "finance")

    assert client.get("/health").get_json() == {"status": "ok", "last_run_status": None}
    layout = client.get("/dashboard/_dash-layout")
    assert layout.status_code == 200 and "No successful pipeline run yet" in layout.get_data(as_text=True)
    tiles = call(client, FUNNEL_TILES)
    assert tiles.status_code == 200 and "No data for these filters" in tiles.get_data(as_text=True)
    for outputs in (
        [("marketing-trend-chart", "children")],
        [("revenue-tiles", "children"), ("revenue-chart", "children")],
        [("revenue-reconciliation", "children")],
    ):
        assert call(client, outputs).status_code == 200, outputs
