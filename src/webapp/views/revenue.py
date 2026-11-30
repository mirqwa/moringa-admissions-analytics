"""Revenue view (Q3), finance only: collected versus outstanding fees per intake, in KES.

Every component ID here starts with "revenue-": that prefix is what the
callback guard in webapp/auth.py refuses to non-finance users.
"""

from __future__ import annotations

import plotly.graph_objects as go
from dash import Dash, Input, Output, html
from dash.exceptions import PreventUpdate
from flask_login import current_user

from webapp import data_access as da
from webapp.auth import user_role
from webapp.views.components import (
    INK_SECONDARY,
    PRIMARY,
    SECONDARY,
    SURFACE,
    base_layout,
    chart_card,
    empty_state,
    fmt_kes,
    graph,
    table_view,
    tile,
    to_float,
)


def layout() -> html.Div:
    return html.Div(
        [
            html.Div(id="revenue-tiles", className="tiles"),
            chart_card(
                "How much of each intake's fees has been collected?",
                "Collected (payments minus refunds) and still outstanding, per intake, KES",
                "revenue-chart",
                note="Outstanding counts enrolled students only, at the fee in effect when their intake"
                " started. "
                "Withdrawn students owe nothing more.",
            ),
            chart_card(
                "How much cash came in each month?",
                "Payments (above the line) and refunds (below it) by the month they were made, KES",
                "revenue-cash-chart",
                note="For the selected intakes and programs. Payments minus refunds over all months is"
                " the collected total above.",
            ),
            chart_card(
                "Where did every source row and every shilling go?",
                "Last published run, all intakes (not affected by the filters)",
                "revenue-reconciliation",
            ),
        ]
    )


def _require_finance() -> None:
    # Defence in depth: the request guard already answered 403; never compute finance data otherwise.
    if not (current_user.is_authenticated and current_user.can_see_finance):
        raise PreventUpdate


def revenue_figure(df) -> go.Figure:
    fig = go.Figure()
    for column, name, colour in (
        ("collected_kes", "Collected", PRIMARY),
        ("outstanding_kes", "Outstanding", SECONDARY),
    ):
        fig.add_bar(
            x=df["intake_code"],
            y=to_float(df[column]),
            name=name,
            marker_color=colour,
            marker_line={"color": SURFACE, "width": 2},  # the 2px surface gap between stacked segments
            hovertemplate="Intake %{x}<br>" + name + ": KES %{y:,.0f}<extra></extra>",
        )
    # "% collected" above each bar: collected ÷ expected (the newest intakes are mid-instalments).
    collected, expected = to_float(df["collected_kes"]), to_float(df["expected_kes"])
    outstanding = to_float(df["outstanding_kes"])
    for intake, c, e, o in zip(df["intake_code"], collected, expected, outstanding, strict=True):
        if e > 0:
            fig.add_annotation(
                x=intake,
                y=c + o,
                text=f"{100 * c / e:.0f}% collected",
                showarrow=False,
                yshift=12,
                font={"size": 12, "color": INK_SECONDARY},
            )
    base_layout(fig, height=360, x_title="Intake", y_title="KES")
    fig.update_layout(barmode="stack", bargap=0.7, legend={"traceorder": "normal"})
    fig.update_xaxes(type="category", showgrid=False)
    fig.update_yaxes(tickformat="~s", tickprefix="KES ")
    return fig


def cash_figure(df) -> go.Figure:
    """Payments up, refunds down, one axis, per month (barmode relative)."""
    months = df["month"].tolist()
    fig = go.Figure()
    series = (("payments_kes", "Payments", PRIMARY), ("refunds_kes", "Refunds", SECONDARY))
    for column, name, colour in series:
        fig.add_bar(
            x=months,
            y=to_float(df[column]),
            name=name,
            marker_color=colour,
            customdata=to_float(df["net_kes"]),
            hovertemplate="%{x|%b %Y}<br>" + name + ": KES %{y:,.0f}<br>Net: KES %{customdata:,.0f}"
            "<extra></extra>",
        )
    base_layout(fig, height=320, y_title="KES")
    fig.update_layout(barmode="relative", bargap=0.3, legend={"traceorder": "normal"})
    fig.update_xaxes(tickformat="%b %Y", dtick="M1", showgrid=False)
    fig.update_yaxes(tickprefix="KES ", tickformat="~s", zeroline=True, zerolinewidth=1)
    return fig


def register(app: Dash) -> None:
    @app.callback(
        Output("revenue-tiles", "children"),
        Output("revenue-chart", "children"),
        Input("filters", "data"),
    )
    def _revenue(filters):
        _require_finance()
        df = da.get_revenue_by_intake(da.Filters.from_store(filters), user_role())
        recon = da.get_reconciliation(user_role())
        payments = recon[recon["source"] == "payments"]
        unattributed = payments["unattributed_kes"].iloc[0] if len(payments) else 0
        if df.empty:
            return [empty_state()], empty_state()
        channel_note = []
        if da.Filters.from_store(filters).channels:
            channel_note = [
                html.P(
                    "The channel filter does not apply here: fees and payments are not attributed to"
                    " marketing channels. Figures are for all channels.",
                    className="scope-note",
                )
            ]
        tiles = [
            tile("Collected", fmt_kes(df["collected_kes"].sum()), "Payments minus refunds"),
            tile("Outstanding", fmt_kes(df["outstanding_kes"].sum()), "Enrolled students, still to pay"),
            tile("Refunds", fmt_kes(-df["refunds_kes"].sum()), "Already deducted from collected"),
            tile("Unattributed", fmt_kes(unattributed), "Payments matching no student (all intakes)"),
        ]
        chart = [
            *channel_note,
            graph(revenue_figure(df)),
            table_view(
                df,
                [
                    ("intake_code", "Intake", "text"),
                    ("enrolled", "Enrolled", "int"),
                    ("payments_kes", "Payments (KES)", "kes"),
                    ("refunds_kes", "Refunds (KES)", "kes"),
                    ("collected_kes", "Collected (KES)", "kes"),
                    ("expected_kes", "Expected (KES)", "kes"),
                    ("outstanding_kes", "Outstanding (KES)", "kes"),
                ],
            ),
        ]
        return tiles, chart

    @app.callback(Output("revenue-cash-chart", "children"), Input("filters", "data"))
    def _cash(filters):
        _require_finance()
        df = da.get_cash_by_month(da.Filters.from_store(filters), user_role())
        if df.empty:
            return empty_state()
        payments = float(to_float(df["payments_kes"]).sum())
        refunds = -float(to_float(df["refunds_kes"]).sum())  # stored negative
        share = f" ({100 * refunds / payments:.1f}% of payments)" if payments else ""
        return [
            graph(cash_figure(df)),
            html.P(
                f"Payments {fmt_kes(payments)}, refunds {fmt_kes(refunds)}{share}: refunds are small,"
                " so their bars below the line are short.",
                className="finding",
            ),
            table_view(
                df,
                [
                    ("month", "Month", "text"),
                    ("payments", "Payments", "int"),
                    ("payments_kes", "Payments (KES)", "kes"),
                    ("refunds", "Refunds", "int"),
                    ("refunds_kes", "Refunds (KES)", "kes"),
                    ("net_kes", "Net (KES)", "kes"),
                ],
            ),
        ]

    @app.callback(Output("revenue-reconciliation", "children"), Input("filters", "data"))
    def _reconciliation(_filters):
        _require_finance()
        df = da.get_reconciliation(user_role())
        if df.empty:
            return empty_state("No published run yet.")
        pay = df[df["source"] == "payments"]
        money = (
            html.P(
                [
                    html.Strong(f"Payments received: {fmt_kes(pay['raw_kes'].iloc[0])}"),
                    f" = reported {fmt_kes(pay['reported_kes'].iloc[0])}"
                    f" + duplicate copies {fmt_kes(pay['duplicate_kes'].iloc[0])}"
                    f" + matching no student {fmt_kes(pay['unattributed_kes'].iloc[0])}.",
                ],
                className="money-line",
            )
            if len(pay) and pay["raw_kes"].notna().all()
            else None
        )
        details = table_view(
            df,
            [
                ("source", "Source", "text"),
                ("raw_rows", "Rows received", "int"),
                ("loaded_rows", "Loaded", "int"),
                ("merged_rows", "Duplicates merged", "int"),
                ("quarantined_rows", "Quarantined", "int"),
                ("suppressed_rows", "Erased (suppressed)", "int"),
                ("fixed_rows", "Loaded with a fix", "int"),
                ("flagged_rows", "Flagged", "int"),
            ],
            summary="Table",
            sortable=True,
        )
        details.open = True
        return [money, details]
