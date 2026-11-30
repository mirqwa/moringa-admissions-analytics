"""Marketing efficiency view (Q2): cost per lead and per enrolled student, by channel and month."""

from __future__ import annotations

import plotly.graph_objects as go
from dash import Dash, Input, Output, html
from plotly.subplots import make_subplots

from webapp import data_access as da
from webapp.auth import user_role
from webapp.views.components import (
    DE_EMPHASIS,
    INK_SECONDARY,
    PRIMARY,
    SECONDARY,
    SURFACE,
    bar_height,
    base_layout,
    chart_card,
    empty_state,
    fmt_int,
    fmt_kes,
    graph,
    table_view,
    to_float,
)


def layout() -> html.Div:
    return html.Div(
        [
            html.P(
                "Spend is recorded per month and channel, not per intake or program: on this view only"
                " the date range and channel filters apply.",
                className="scope-note",
            ),
            html.Div(
                className="grid-2",
                children=[
                    chart_card(
                        "What does a new lead cost on each paid channel?",
                        "Spend ÷ new leads (people whose first contact came through the channel), KES",
                        "marketing-cpl-chart",
                    ),
                    chart_card(
                        "What does an enrolled student cost on each paid channel?",
                        "Spend ÷ enrolled students whose first contact came through the channel, KES",
                        "marketing-cpe-chart",
                    ),
                ],
            ),
            chart_card(
                "Where does the money go, and where do the students come from?",
                "Each paid channel's share of paid spend and of enrolled students from paid channels, %",
                "marketing-share-chart",
                note="A channel whose spend share is larger than its student share costs more per student"
                " than the paid-channel average. Matured first-contact months only, as for cost per"
                " enrolled student.",
            ),
            chart_card(
                "Is cost per lead rising or falling?",
                "Monthly cost per lead and its 3-month rolling average"
                " (3 months' spend ÷ 3 months' leads), KES",
                "marketing-trend-chart",
                note="Hollow dots: at least one campaign of the channel has no spend recorded that month, so "
                "the cost is understated (missing months are not treated as zero).",
            ),
            chart_card(
                "Unpaid channels",
                "WhatsApp, referrals, events and organic bring leads without campaign spend:"
                " no cost is shown",
                "marketing-unpaid",
            ),
        ]
    )


def cost_figure(df, column: str, x_title: str) -> go.Figure:
    df = df[df[column].notna()].copy()
    df["value"] = to_float(df[column])
    df = df.sort_values("value", ascending=False)  # cheapest at the top
    fig = go.Figure(
        go.Bar(
            x=df["value"],
            y=df["channel"],
            orientation="h",
            marker_color=PRIMARY,
            text=[fmt_kes(v, compact=False) for v in df["value"]],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{y}: KES %{x:,.0f}<extra></extra>",
        )
    )
    base_layout(fig, height=bar_height(len(df)), x_title=x_title)
    fig.update_yaxes(showgrid=False)
    fig.update_xaxes(range=[0, df["value"].max() * 1.3], tickprefix="KES ", tickformat=",.0f")
    fig.update_layout(bargap=0.4)
    return fig


def trend_figure(df) -> go.Figure:
    channels = sorted(df["channel"].unique())
    fig = make_subplots(
        rows=1, cols=len(channels), shared_yaxes=True, subplot_titles=channels, horizontal_spacing=0.03
    )
    for i, channel in enumerate(channels, start=1):
        d = df[df["channel"] == channel]
        complete = d["campaigns_missing_spend"].fillna(0) == 0
        fig.add_scatter(
            x=d["month"],
            y=to_float(d["cost_per_lead_3m_avg_kes"]),
            mode="lines",
            name="3-month rolling average",
            line={"color": PRIMARY, "width": 2},
            legendgroup="avg",
            row=1,
            col=i,
            hovertemplate="%{x|%b %Y}: KES %{y:,.0f} (3-month)<extra>" + channel + "</extra>",
        )
        for mask, name, fill in (
            (complete, "Monthly", DE_EMPHASIS),
            (~complete, "Monthly, spend incomplete", SURFACE),
        ):
            if mask.any():
                fig.add_scatter(
                    x=d["month"][mask],
                    y=to_float(d["cost_per_lead_kes"][mask]),
                    mode="markers",
                    name=name,
                    marker={
                        "size": 8,
                        "color": fill,
                        "line": {"color": DE_EMPHASIS if fill == SURFACE else SURFACE, "width": 2},
                    },
                    legendgroup=name,
                    row=1,
                    col=i,
                    hovertemplate="%{x|%b %Y}: KES %{y:,.0f}<extra>" + channel + "</extra>",
                )
    base_layout(fig, height=320)
    fig.update_xaxes(tickformat="%b", dtick="M3", showgrid=False)
    fig.update_yaxes(tickprefix="KES ", tickformat=",.0f", rangemode="tozero")
    fig.update_yaxes(title_text="Cost per lead (KES)", row=1, col=1)
    fig.update_layout(margin={"l": 8, "r": 8, "t": 80, "b": 8}, legend={"y": 1.22})
    seen: set[str] = set()  # one legend entry per series, not one per small chart
    for trace in fig.data:
        trace.showlegend = trace.name not in seen
        seen.add(trace.name)
    return fig


SHARES = (
    ("spend_share_pct", "Share of spend", PRIMARY),
    ("enrolled_share_pct", "Share of enrolled", SECONDARY),
)


def share_table(paid):
    """Each paid channel's share of matured spend and of matured enrolled students, %."""
    df = paid[["channel", "matured_spend_kes", "matured_enrolled"]].copy()
    spend, enrolled = to_float(df["matured_spend_kes"]), to_float(df["matured_enrolled"])
    df["spend_share_pct"] = (100 * spend / spend.sum()).round(1) if spend.sum() else None
    df["enrolled_share_pct"] = (100 * enrolled / enrolled.sum()).round(1) if enrolled.sum() else None
    return df.sort_values("spend_share_pct", ascending=False)


def share_figure(df) -> go.Figure:
    df = df.iloc[::-1]  # largest spend share at the top of a horizontal chart
    fig = go.Figure()
    for column, name, colour in reversed(SHARES):  # spend drawn last = top bar of each pair
        fig.add_bar(
            x=df[column],
            y=df["channel"],
            orientation="h",
            name=name,
            marker_color=colour,
            text=[f"{v:.0f}%" for v in df[column]],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{y}<br>" + name + ": %{x:.1f}%<extra></extra>",
        )
    base_layout(fig, height=bar_height(len(df) * 2, per_bar=24, extra=90), x_title="% of paid channels")
    top = max(df["spend_share_pct"].max(), df["enrolled_share_pct"].max())
    fig.update_layout(barmode="group", bargap=0.3, bargroupgap=0.1, legend={"traceorder": "reversed"})
    fig.update_xaxes(range=[0, top * 1.2], ticksuffix="%")
    fig.update_yaxes(showgrid=False)
    return fig


def _cost_per_enrolled(paid) -> list:
    """Matured first-contact months only: students from the latest months are still enrolling."""
    through = da.enrolment_matured_through(da.data_as_of())
    if through is None or paid["cost_per_enrolled_kes"].isna().all():
        return [
            empty_state(
                "No month in this range has matured yet: students who first made contact in the last"
                f" {da.MATURITY_DAYS} days are still enrolling. Widen the date range to earlier months."
            )
        ]
    note = (
        f"Counts first-contact months up to {through:%b %Y}. Later months are left out: their students"
        f" are still enrolling (9 in 10 pay within {da.MATURITY_DAYS} days of first contact),"
        " so their cost would look too high."
    )
    return [
        graph(cost_figure(paid, "cost_per_enrolled_kes", "KES per enrolled student")),
        html.P(note, className="note", style={"color": INK_SECONDARY}),
    ]


def register(app: Dash) -> None:
    @app.callback(
        Output("marketing-cpl-chart", "children"),
        Output("marketing-cpe-chart", "children"),
        Output("marketing-unpaid", "children"),
        Output("marketing-share-chart", "children"),
        Input("filters", "data"),
    )
    def _by_channel(filters):
        df = da.get_marketing_by_channel(da.Filters.from_store(filters), user_role())
        paid = df[df["channel_type"] == "paid"]
        unpaid = df[df["channel_type"] != "paid"]
        share = empty_state()
        if paid.empty or paid["spend_kes"].isna().all():
            cpl = cpe = empty_state()
        else:
            columns = [
                ("channel", "Channel", "text"),
                ("spend_kes", "Spend (KES)", "kes"),
                ("new_leads", "New leads", "int"),
                ("enrolled", "Enrolled", "int"),
                ("cost_per_lead_kes", "Cost per lead (KES)", "kes"),
                ("matured_enrolled", "Enrolled (matured months)", "int"),
                ("cost_per_enrolled_kes", "Cost per enrolled, matured months (KES)", "kes"),
                ("incomplete_months", "Months with missing spend", "int"),
            ]
            cpl = [
                graph(cost_figure(paid, "cost_per_lead_kes", "KES per new lead")),
                table_view(paid, columns),
            ]
            cpe = _cost_per_enrolled(paid)
            shares = share_table(paid)
            if shares["spend_share_pct"].notna().any() and shares["enrolled_share_pct"].notna().any():
                share = [
                    graph(share_figure(shares)),
                    table_view(
                        shares,
                        [
                            ("channel", "Channel", "text"),
                            ("matured_spend_kes", "Spend, matured months (KES)", "kes"),
                            ("spend_share_pct", "Share of spend %", "pct"),
                            ("matured_enrolled", "Enrolled, matured months", "int"),
                            ("enrolled_share_pct", "Share of enrolled %", "pct"),
                        ],
                    ),
                ]
        if unpaid.empty:
            unpaid_body = empty_state()
        else:
            unpaid_body = html.Ul(
                className="plain-list",
                children=[
                    html.Li(
                        f"{r.channel}: {fmt_int(r.new_leads)} new leads, "
                        f"{fmt_int(r.enrolled)} enrolled · no spend"
                    )
                    for r in unpaid.itertuples()
                ],
            )
        return cpl, cpe, unpaid_body, share

    @app.callback(Output("marketing-trend-chart", "children"), Input("filters", "data"))
    def _trend(filters):
        df = da.get_marketing_monthly(da.Filters.from_store(filters), user_role())
        if df.empty or df["cost_per_lead_kes"].isna().all():
            return empty_state()
        return [
            graph(trend_figure(df)),
            table_view(
                df,
                [
                    ("channel", "Channel", "text"),
                    ("month", "Month", "text"),
                    ("spend_kes", "Spend (KES)", "kes"),
                    ("new_leads", "New leads", "int"),
                    ("cost_per_lead_kes", "Cost per lead (KES)", "kes"),
                    ("cost_per_lead_3m_avg_kes", "3-month average (KES)", "kes"),
                    ("campaigns_missing_spend", "Campaigns missing spend", "int"),
                ],
            ),
        ]
