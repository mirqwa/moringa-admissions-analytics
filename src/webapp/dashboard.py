"""The Dash app: header, shared filters and the three views, mounted on Flask at /dashboard/.

The layout is a function, built per page load for the signed-in user: the
Revenue tab exists only for finance and admin users. The shared filters are
written to one dcc.Store ("filters"); every chart callback reads that store, so
all views always show the same slice.
"""

from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

from dash import Dash, Input, Output, dcc, html
from flask import Flask
from flask_login import current_user

from webapp import data_access as da
from webapp.views import funnel, marketing, revenue

NAIROBI = ZoneInfo("Africa/Nairobi")


def _when(ts) -> str:
    if ts is None:
        return "never"
    ts = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    return ts.astimezone(NAIROBI).strftime("%a %d %b %Y, %H:%M EAT")


def header_status() -> list:
    """'Data last refreshed' and the latest run's status, with a red banner if it failed."""
    status = da.get_run_status()
    latest, success = status["latest"], status["last_success"]
    refreshed = (
        f"Data last refreshed {_when(success['finished_at'])} · data as of {success['as_of_date']:%d %b %Y}"
        if success
        else "No successful pipeline run yet"
    )
    badge_state = latest["status"] if latest else "none"
    parts = [
        html.Span(refreshed, className="refreshed"),
        html.Span(
            [html.Span("●", className="dot", **{"aria-hidden": "true"}), f" Last run: {badge_state}"],
            className=f"badge badge-{badge_state}",
        ),
    ]
    if latest and latest["status"] == "failed":
        shown = _when(success["finished_at"]) if success else "no earlier run"
        parts.append(
            html.Div(
                f"⚠ Last refresh failed at {_when(latest['started_at'])}: showing data from {shown}. "
                "The data team has been alerted.",
                className="banner banner-failed",
                role="alert",
            )
        )
    elif latest and latest["status"] == "running":
        parts.append(html.Div("A refresh is running; figures update when it finishes.", className="banner"))
    return parts


def filter_row() -> html.Div:
    options = da.get_filter_options()
    return html.Div(
        className="filters",
        children=[
            html.Div(
                [
                    html.Label("Intake", htmlFor="filter-intakes"),
                    dcc.Dropdown(
                        id="filter-intakes",
                        options=[
                            {"label": f"{c} (starts {d:%d %b})", "value": c} for c, d in options.intakes
                        ],
                        multi=True,
                        placeholder="All intakes",
                    ),
                ]
            ),
            html.Div(
                [
                    html.Label("Program", htmlFor="filter-programs"),
                    dcc.Dropdown(
                        id="filter-programs",
                        options=[{"label": name, "value": code} for code, name in options.programs],
                        multi=True,
                        placeholder="All programs",
                    ),
                ]
            ),
            html.Div(
                [
                    html.Label("Channel", htmlFor="filter-channels"),
                    dcc.Dropdown(
                        id="filter-channels",
                        options=[
                            {
                                "label": "Unknown (no lead record)"
                                if channel == "Unknown"
                                else f"{channel} ({kind})",
                                "value": channel,
                            }
                            for channel, kind in options.channels
                        ],
                        multi=True,
                        placeholder="All channels",
                    ),
                    html.Div("Of first contact; not used for fees", className="hint"),
                ]
            ),
            html.Div(
                [
                    html.Label("Date range", htmlFor="filter-dates"),
                    dcc.DatePickerRange(
                        id="filter-dates",
                        min_date_allowed=options.first_month,
                        max_date_allowed=max(d for _, d in options.intakes) if options.intakes else None,
                        display_format="D MMM YYYY",
                        start_date_placeholder_text="From",
                        end_date_placeholder_text="To",
                        clearable=True,
                    ),
                    html.Div("Intake start dates; months on Marketing", className="hint"),
                ]
            ),
            html.Button("Clear filters", id="filter-reset", className="secondary"),
        ],
    )


def serve_layout():
    if not current_user.is_authenticated:  # the Flask guard normally stops this earlier
        return html.Div("Please sign in.", className="empty")
    tabs = [
        dcc.Tab(label="Admissions funnel", value="funnel", children=funnel.layout()),
        dcc.Tab(label="Marketing efficiency", value="marketing", children=marketing.layout()),
    ]
    if current_user.can_see_finance:
        tabs.append(dcc.Tab(label="Revenue", value="revenue", children=revenue.layout()))
    return html.Div(
        className="page",
        children=[
            html.Header(
                className="top",
                children=[
                    html.H1("Moringa admissions & revenue"),
                    html.Div(id="header-status", className="status", children=header_status()),
                    html.Div(
                        [
                            html.Span(f"Signed in as {current_user.id} ({current_user.role})"),
                            html.A("Sign out", href="/logout"),
                        ],
                        className="user",
                    ),
                ],
            ),
            filter_row(),
            dcc.Store(id="filters", data={}),
            dcc.Interval(id="status-poll", interval=60_000),  # header refresh, every minute
            dcc.Tabs(id="tabs", value="funnel", children=tabs, className="tabs"),
            html.Footer(
                [
                    "Definitions: see the user guide. Numbers look wrong? Check the banner above, then ",
                    "the reconciliation table (finance), then contact the data team with the run time.",
                ],
                className="footer",
            ),
        ],
    )


def init_dashboard(server: Flask) -> Dash:
    app = Dash(
        __name__,
        server=server,
        url_base_pathname="/dashboard/",
        assets_folder=str(Path(__file__).parent / "assets"),
        title="Moringa admissions & revenue",
        suppress_callback_exceptions=True,  # the Revenue tab's components exist only for finance users
        compress=False,
    )
    app.layout = serve_layout

    @app.callback(
        Output("filters", "data"),
        Input("filter-intakes", "value"),
        Input("filter-programs", "value"),
        Input("filter-dates", "start_date"),
        Input("filter-dates", "end_date"),
        Input("filter-channels", "value"),
    )
    def _store_filters(intakes, programs, start, end, channels):
        return {
            "intakes": intakes or [],
            "programs": programs or [],
            "start": start,
            "end": end,
            "channels": channels or [],
        }

    @app.callback(
        Output("filter-intakes", "value"),
        Output("filter-programs", "value"),
        Output("filter-dates", "start_date"),
        Output("filter-dates", "end_date"),
        Output("filter-channels", "value"),
        Input("filter-reset", "n_clicks"),
        prevent_initial_call=True,
    )
    def _reset(_n):
        return None, None, None, None, None

    @app.callback(
        Output("header-status", "children"), Input("status-poll", "n_intervals"), prevent_initial_call=True
    )
    def _status(_n):
        return header_status()

    funnel.register(app)
    marketing.register(app)
    revenue.register(app)
    return app
