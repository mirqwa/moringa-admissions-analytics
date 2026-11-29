"""Stage 9 gate: the dashboard's data layer, login and roles, golden figures on screen, speed."""

from __future__ import annotations

import re
import time
import uuid
from datetime import date
from decimal import Decimal

import pandas.errors
import pytest
import sqlalchemy.exc

from pipeline.publish import refresh_marts
from tests.conftest import AS_OF, pipeline_database
from webapp import data_access as da
from webapp.app import create_app
from webapp.dashboard import header_status

PASSWORDS = {"viewer": "viewer-pw", "finance": "finance-pw", "admin": "admin-pw"}
USER_ENV = {f"DASHBOARD_{role.upper()}_PASSWORD": pw for role, pw in PASSWORDS.items()}


@pytest.fixture(scope="module")
def app(settings, admin_conninfo):
    """The app on a private, fully loaded and published warehouse."""
    with pipeline_database(settings, admin_conninfo, load=True) as (conn, run_id, _, _):
        refresh_marts(conn, run_id)
        finish = "UPDATE ops.pipeline_run SET status = 'succeeded', finished_at = now() WHERE run_id = %s"
        conn.execute(finish, (run_id,))
        name = re.search(r"dbname=(\S+)", conn.info.dsn).group(1)
        app = create_app(
            {
                "DATABASE_URL": settings.db.url(database=name),
                "SECRET_KEY": "test-secret",
                "USER_ENV": USER_ENV,
                "TESTING": True,
            }
        )
        app.extra_conn = conn  # for tests that set up run states
        yield app
        da._engine.dispose()


@pytest.fixture
def ctx(app):
    with app.app_context():
        yield


def form_token(client) -> str:
    page = client.get("/login").get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)


def signed_in(app, user: str):
    client = app.test_client()
    token = form_token(client)
    form = {"username": user, "password": PASSWORDS[user], "csrf_token": token}
    response = client.post("/login", data=form)
    assert response.status_code == 302
    return client


def call(client, outputs: list[tuple[str, str]], filters: dict | None = None):
    """POST a Dash callback request exactly as the browser does."""
    outs = [{"id": i, "property": p} for i, p in outputs]
    output = (
        f"{outputs[0][0]}.{outputs[0][1]}"
        if len(outputs) == 1
        else ".." + "...".join(f"{i}.{p}" for i, p in outputs) + ".."
    )
    return client.post(
        "/dashboard/_dash-update-component",
        json={
            "output": output,
            "outputs": outs[0] if len(outs) == 1 else outs,
            "inputs": [{"id": "filters", "property": "data", "value": filters or {}}],
            "changedPropIds": ["filters.data"],
            "state": [],
        },
    )


FUNNEL_TILES = [("funnel-tiles", "children")]
REVENUE = [("revenue-tiles", "children"), ("revenue-chart", "children")]
ALL_CALLBACKS = [
    FUNNEL_TILES,
    [("funnel-chart", "children")],
    [("funnel-channel-chart", "children")],
    [("funnel-time-chart", "children")],
    [("funnel-table", "children")],
    [
        ("marketing-cpl-chart", "children"),
        ("marketing-cpe-chart", "children"),
        ("marketing-unpaid", "children"),
    ],
    [("marketing-trend-chart", "children")],
    REVENUE,
    [("revenue-reconciliation", "children")],
]


# =============================================================================
# Data access: shape and golden numbers
# =============================================================================


@pytest.mark.parametrize(
    ("function", "columns"),
    [
        (da.get_funnel_by_channel, {"channel", "leads", "applications", "paid", "lead_to_paid_pct"}),
        (da.get_funnel_table, {"intake_code", "program_name", "leads", "paid", "admitted_to_paid_pct"}),
        (da.get_time_to_convert, {"program_name", "apply_median", "apply_p90", "pay_median", "pay_p90"}),
        (da.get_marketing_by_channel, {"channel", "spend_kes", "cost_per_lead_kes", "cost_per_enrolled_kes"}),
        (da.get_marketing_monthly, {"channel", "month", "cost_per_lead_kes", "cost_per_lead_3m_avg_kes"}),
        (da.get_revenue_by_intake, {"intake_code", "collected_kes", "expected_kes", "outstanding_kes"}),
    ],
)
def test_each_data_access_function_returns_its_columns(ctx, function, columns):
    sample = da.Filters(intakes=("2026-05",), programs=("DS", "SE"))
    df = function(sample, "finance")
    assert columns <= set(df.columns) and len(df) > 0


def test_golden_numbers_through_the_data_layer(ctx):
    assert da.get_funnel_totals(da.Filters(), "viewer") == {
        "leads": 18400,
        "applications": 6000,
        "admitted": 4175,
        "paid": 3063,
    }
    revenue = da.get_revenue_by_intake(da.Filters(), "finance").set_index("intake_code")
    assert revenue.loc["2026-05", "collected_kes"] == Decimal("107154654.87")
    assert revenue["collected_kes"].sum() == Decimal("503103698.44")
    marketing = da.get_marketing_by_channel(da.Filters(), "viewer")
    assert marketing["spend_kes"].dropna().sum() == Decimal("8890330.00")
    assert marketing.loc[marketing["channel_type"] != "paid", "cost_per_lead_kes"].isna().all()


def test_filters_narrow_the_data(ctx):
    may_ds = da.get_funnel_totals(da.Filters(intakes=("2026-05",), programs=("DS",)), "viewer")
    assert may_ds["leads"] == 1030 and may_ds["applications"] == 328  # = the Q1 row
    # A date range keeps the intakes that START inside it (2026-03-09 and 2026-05-11 here).
    spring = da.Filters(start=date(2026, 3, 1), end=date(2026, 5, 31))
    assert set(da.get_funnel_table(spring, "viewer")["intake_code"]) == {"2026-03", "2026-05"}


def test_the_database_refuses_revenue_to_a_viewer_role(ctx):
    """Defence in depth: even if the app's checks were bypassed, bi_viewer cannot read the money marts."""
    # pandas 2 lets SQLAlchemy's error through; pandas 3 wraps it in its own DatabaseError.
    # Either way the refusal comes from PostgreSQL: "permission denied".
    refused = (sqlalchemy.exc.ProgrammingError, pandas.errors.DatabaseError)
    with pytest.raises(refused, match="permission denied"):
        da.get_revenue_by_intake(da.Filters(intakes=("2026-01",)), "viewer")


# =============================================================================
# Login and roles
# =============================================================================


def test_signed_out_users_are_sent_to_login(app):
    client = app.test_client()
    response = client.get("/dashboard/")
    assert response.status_code == 302 and response.headers["Location"].startswith("/login?next=/dashboard/")
    assert call(client, FUNNEL_TILES).status_code == 401  # Dash's background requests: 401, not HTML
    assert client.get("/health").status_code == 200  # the only open page besides login


def test_wrong_password_and_missing_form_token_are_refused(app):
    client = app.test_client()
    token = form_token(client)
    wrong = client.post("/login", data={"username": "finance", "password": "nope", "csrf_token": token})
    assert wrong.status_code == 401 and "Wrong user name or password" in wrong.get_data(as_text=True)
    no_token = client.post("/login", data={"username": "finance", "password": PASSWORDS["finance"]})
    assert no_token.status_code == 400


def test_login_never_redirects_to_another_site(app):
    client = app.test_client()
    token = form_token(client)
    response = client.post(
        "/login?next=//evil.example/steal",
        data={"username": "viewer", "password": PASSWORDS["viewer"], "csrf_token": token},
    )
    assert response.headers["Location"] == "/dashboard/"


def test_viewer_gets_403_on_revenue_callbacks_and_no_revenue_tab(app):
    viewer = signed_in(app, "viewer")
    assert call(viewer, REVENUE).status_code == 403
    assert call(viewer, [("revenue-reconciliation", "children")]).status_code == 403
    assert call(viewer, FUNNEL_TILES).status_code == 200
    layout = viewer.get("/dashboard/_dash-layout").get_data(as_text=True)
    assert "revenue-chart" not in layout and "Revenue" not in layout


@pytest.mark.parametrize("user", ["finance", "admin"])
def test_finance_and_admin_get_revenue(app, user):
    client = signed_in(app, user)
    assert "revenue-chart" in client.get("/dashboard/_dash-layout").get_data(as_text=True)
    response = call(client, REVENUE, {"intakes": ["2026-05"]})
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "KES 107.2M" in body  # the Collected tile for the May 2026 intake
    assert "107154654.87" in body  # and the exact figure in the table view


def test_funnel_totals_on_screen(app):
    body = call(signed_in(app, "viewer"), FUNNEL_TILES).get_data(as_text=True)
    for shown in ("18,400", "6,000", "4,175", "3,063", "32.6% of leads", "73.4% of admitted"):
        assert shown in body


# =============================================================================
# Empty states, banner, speed, and where SQL may live
# =============================================================================


def test_a_filter_with_no_data_shows_the_empty_message(app):
    client = signed_in(app, "finance")
    nothing = {"start": "2027-03-01", "end": "2027-04-30"}  # no intake starts and no month of data
    for outputs in ALL_CALLBACKS[:-1]:  # all but reconciliation, which is not filtered
        body = call(client, outputs, nothing).get_data(as_text=True)
        assert "No data for these filters" in body, outputs


def test_header_shows_a_red_banner_when_the_last_run_failed(app, ctx):
    assert "Last refresh failed" not in str(header_status())
    conn = app.extra_conn
    failed = uuid.uuid4()
    conn.execute(
        "INSERT INTO ops.pipeline_run (run_id, as_of_date, status, finished_at, error, started_at)"
        " VALUES (%s, %s, 'failed', now(), 'test', now() + interval '1 minute')",
        (failed, AS_OF),
    )
    try:
        status = str(header_status())
        assert "Last refresh failed" in status and "showing data from" in status
        assert "Last run: failed" in status
    finally:
        conn.execute("DELETE FROM ops.pipeline_run WHERE run_id = %s", (failed,))


def test_every_view_responds_in_under_2_seconds_uncached(app, ctx):
    da.cache.clear()
    client = signed_in(app, "finance")
    for outputs in ALL_CALLBACKS:
        started = time.perf_counter()
        assert call(client, outputs).status_code == 200
        assert time.perf_counter() - started < 2, outputs


def test_no_sql_outside_the_data_access_layer():
    from pipeline.config import PROJECT_ROOT

    sql = re.compile(r"\b(SELECT|INSERT INTO|UPDATE \w+ SET|DELETE FROM)\b")
    offenders = [
        str(p.relative_to(PROJECT_ROOT))
        for p in (PROJECT_ROOT / "src" / "webapp").rglob("*.py")
        if p.name != "data_access.py" and sql.search(p.read_text())
    ]
    assert offenders == []
