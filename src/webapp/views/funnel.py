"""Admissions funnel view (Q1, Q4): how many leads become paying students, through which channel, how fast."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
from dash import Dash, Input, Output, html

from webapp import data_access as da
from webapp.auth import user_role
from webapp.views.components import (
    INK,
    INK_SECONDARY,
    PRIMARY,
    SECONDARY,
    SEQUENTIAL,
    SERIES,
    SURFACE,
    bar_height,
    base_layout,
    chart_card,
    empty_state,
    fmt_int,
    fmt_pct,
    graph,
    sequential_colorscale,
    sequential_colour,
    sequential_index,
    table_view,
    text_on,
    tile,
    to_float,
)

STAGES = (("leads", "Leads"), ("applications", "Applications"), ("admitted", "Admitted"), ("paid", "Paid"))


def layout() -> html.Div:
    return html.Div(
        [
            html.Div(id="funnel-tiles", className="tiles"),
            html.Div(
                className="grid-2",
                children=[
                    chart_card(
                        "How many leads become paying students?",
                        "People at each stage; % = share of the previous stage",
                        "funnel-chart",
                    ),
                    chart_card(
                        "Which program converts best?",
                        "Paying students as a % of the program's leads",
                        "funnel-program-chart",
                    ),
                ],
            ),
            html.Div(
                className="grid-2",
                children=[
                    chart_card(
                        "Which first-touch channel converts best?",
                        "Leads who became paying students, % of the channel's leads",
                        "funnel-channel-chart",
                        note="Applicants with no lead record have channel Unknown: they appear in the"
                        " table and the step chart, not here (they have no leads to convert).",
                    ),
                    chart_card(
                        "Where does each channel lose people?",
                        "Conversion at each step, %; darker = more people move on",
                        "funnel-steps-chart",
                        note="Unknown: applicants with no lead record, so no lead → application rate.",
                    ),
                ],
            ),
            chart_card(
                "Is the funnel steady from intake to intake?",
                "Each step's conversion rate, by intake",
                "funnel-trend-chart",
                note="Hollow points and dotted lines: the intake started less than 60 days before the"
                " data date (or has not started), so its rates are still rising.",
            ),
            chart_card(
                "How long from first contact to applying, and from applying to paying?",
                "Days per program: median (half of people are faster) and 90th percentile"
                " (9 in 10 are faster)",
                "funnel-time-chart",
            ),
            chart_card(
                "How long from first contact to first payment?",
                "People by the number of days from their first lead to their first payment, per week",
                "funnel-days-chart",
            ),
            chart_card(
                "Funnel by intake and program",
                "Counts and step conversion; sort by clicking a column",
                "funnel-table",
            ),
        ]
    )


def _step_pct(totals: dict[str, int]) -> list[float | None]:
    pcts, previous = [], None
    for key, _ in STAGES:
        pcts.append(None if previous in (None, 0) else 100 * totals[key] / previous)
        previous = totals[key]
    return pcts


def funnel_figure(totals: dict[str, int]) -> go.Figure:
    labels = [name for _, name in STAGES]
    values = [totals[k] for k, _ in STAGES]
    pcts = _step_pct(totals)
    text = [
        fmt_int(v) if p is None else f"{fmt_int(v)} · {p:.1f}%" for v, p in zip(values, pcts, strict=True)
    ]
    fig = go.Figure(
        go.Bar(
            x=values,
            y=labels,
            orientation="h",
            marker_color=PRIMARY,
            text=text,
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{y}: %{x:,}<extra></extra>",
        )
    )
    base_layout(fig, height=bar_height(4), x_title="Count (leads are people; later stages are applications)")
    fig.update_yaxes(autorange="reversed", showgrid=False)
    fig.update_xaxes(rangemode="tozero", range=[0, max(values) * 1.25 if max(values) else 1])
    fig.update_layout(bargap=0.4)
    return fig


def channel_figure(df) -> go.Figure:
    df = df[df["lead_to_paid_pct"].notna()].copy()
    df["pct"] = to_float(df["lead_to_paid_pct"])
    df = df.sort_values("pct")  # best at the top of a horizontal chart
    fig = go.Figure(
        go.Bar(
            x=df["pct"],
            y=df["channel"],
            orientation="h",
            marker_color=PRIMARY,
            text=[f"{p:.1f}%" for p in df["pct"]],
            textposition="outside",
            cliponaxis=False,
            customdata=df[["leads", "paid"]].to_numpy(),
            hovertemplate="%{y}: %{x:.1f}%<br>%{customdata[1]:,} paying of %{customdata[0]:,} leads"
            "<extra></extra>",
        )
    )
    base_layout(fig, height=bar_height(len(df)), x_title="Lead to paid conversion (%)")
    fig.update_yaxes(showgrid=False)
    fig.update_xaxes(range=[0, df["pct"].max() * 1.25 if len(df) else 1], ticksuffix="%")
    fig.update_layout(bargap=0.4)
    return fig


STEP_RATES = (
    ("lead_to_application_pct", "Lead → application", PRIMARY),
    ("application_to_admitted_pct", "Application → admitted", SECONDARY),
    ("admitted_to_paid_pct", "Admitted → paid", SERIES[2]),
)


def trend_figure(df) -> go.Figure:
    """Step rates per intake. Settled intakes: solid lines; intakes still filling: dotted, hollow."""
    fig = go.Figure()
    x = df["intake_code"].tolist()
    filling = df["still_filling"].fillna(True).astype(bool).tolist()
    first_filling = next((i for i, f in enumerate(filling) if f), len(x))
    for column, name, colour in STEP_RATES:
        y = to_float(df[column]).tolist()
        settled = list(range(first_filling))
        # the dotted part starts at the last settled point, so the line stays continuous
        moving = list(range(max(first_filling - 1, 0), len(x))) if first_filling < len(x) else []
        hover = "Intake %{x}<br>" + name + ": %{y:.1f}%<extra></extra>"
        if settled:
            fig.add_scatter(
                x=[x[i] for i in settled],
                y=[y[i] for i in settled],
                mode="lines+markers",
                name=name,
                legendgroup=name,
                line={"color": colour, "width": 2},
                marker={"size": 8, "color": colour, "line": {"color": SURFACE, "width": 2}},
                hovertemplate=hover,
            )
        if moving:
            fig.add_scatter(
                x=[x[i] for i in moving],
                y=[y[i] for i in moving],
                mode="lines+markers",
                name=name,
                legendgroup=name,
                showlegend=not settled,
                line={"color": colour, "width": 2, "dash": "dot"},
                # the joining point is already drawn by the solid line: no second marker on it
                marker={
                    "size": [8 if filling[i] else 0 for i in moving],
                    "color": SURFACE,
                    "line": {"color": colour, "width": 2},
                },
                hovertemplate=hover.replace("<extra>", " (still filling)<extra>"),
            )
    base_layout(fig, height=320, x_title="Intake", y_title="Conversion (%)")
    fig.update_xaxes(type="category", showgrid=False)
    fig.update_yaxes(ticksuffix="%", rangemode="tozero", range=[0, 100])
    fig.update_layout(legend={"traceorder": "normal"})
    return fig


def time_figure(df, step: str, title: str) -> go.Figure:
    """Median and 90th percentile days for one journey step ('apply' or 'pay'), per program."""
    df = df.sort_values("program_name", ascending=False)
    fig = go.Figure()
    for suffix, name, colour in (("median", "Median", PRIMARY), ("p90", "90th percentile", SECONDARY)):
        fig.add_bar(
            x=to_float(df[f"{step}_{suffix}"]),
            y=df["program_name"],
            orientation="h",
            name=name,
            marker_color=colour,
            hovertemplate="%{y}<br>" + name + ": %{x:.0f} days<extra></extra>",
        )
    base_layout(fig, height=bar_height(len(df) * 2, per_bar=24, extra=90), x_title=f"Days, {title}")
    fig.update_layout(barmode="group", bargap=0.35, bargroupgap=0.1, legend={"traceorder": "normal"})
    fig.update_yaxes(showgrid=False)
    return fig


def program_table(df):
    """Lead to paid per program, from the intake x program counts (rates from summed counts)."""
    by_program = df.groupby("program_name", as_index=False)[
        ["leads", "applications", "admitted", "paid"]
    ].sum()
    leads = to_float(by_program["leads"])
    by_program["lead_to_paid_pct"] = (100 * to_float(by_program["paid"]) / leads.where(leads > 0)).round(1)
    return by_program


def program_figure(df) -> go.Figure:
    df = df[df["lead_to_paid_pct"].notna()].sort_values("lead_to_paid_pct")  # best at the top
    fig = go.Figure(
        go.Bar(
            x=df["lead_to_paid_pct"],
            y=df["program_name"],
            orientation="h",
            marker_color=PRIMARY,
            text=[f"{p:.1f}%" for p in df["lead_to_paid_pct"]],
            textposition="outside",
            cliponaxis=False,
            customdata=df[["leads", "paid"]].to_numpy(),
            hovertemplate="%{y}: %{x:.1f}%<br>%{customdata[1]:,} paying of %{customdata[0]:,} leads"
            "<extra></extra>",
        )
    )
    base_layout(fig, height=bar_height(4), x_title="Lead to paid conversion (%)")
    fig.update_yaxes(showgrid=False)
    fig.update_xaxes(range=[0, df["lead_to_paid_pct"].max() * 1.25 if len(df) else 1], ticksuffix="%")
    fig.update_layout(bargap=0.4)
    return fig


def steps_figure(df) -> go.Figure:
    """Channel x step heatmap of conversion rates. One blue ramp on a fixed 0-100% scale; every
    cell prints its rate, in navy or white, whichever reads better on that cell's colour."""
    known = df[df["lead_to_paid_pct"].notna()].sort_values("lead_to_paid_pct", ascending=False)
    df = pd.concat([known, df[df["lead_to_paid_pct"].isna()]])  # as the channel chart; Unknown last
    steps = [name for _, name, _ in STEP_RATES]
    rates = [
        [None if pd.isna(v) else float(v) for v in row]
        for row in df[[c for c, _, _ in STEP_RATES]].to_numpy()
    ]
    channels = df["channel"].tolist()
    fig = go.Figure(
        go.Heatmap(
            # z is the ramp STEP, which lands mid-band (see sequential_colorscale); the rate itself
            # is in customdata (hover) and in the printed labels
            z=[[None if v is None else sequential_index(v, 0, 100) for v in row] for row in rates],
            customdata=rates,
            x=steps,
            y=channels,
            zmin=-0.5,
            zmax=len(SEQUENTIAL) - 0.5,
            colorscale=sequential_colorscale(),
            showscale=False,
            xgap=2,
            ygap=2,
            hovertemplate="%{y}, %{x}: %{customdata:.1f}%<extra></extra>",
            hoverongaps=False,
        )
    )
    for channel, row in zip(channels, rates, strict=True):
        for step, value in zip(steps, row, strict=True):
            fig.add_annotation(
                x=step,
                y=channel,
                text="–" if value is None else f"{value:.0f}%",
                showarrow=False,
                font={
                    "color": INK_SECONDARY if value is None else text_on(sequential_colour(value, 0, 100)),
                    "size": 13,
                },
            )
    base_layout(fig, height=bar_height(len(channels)))
    fig.update_xaxes(side="top", showgrid=False, showline=False, tickfont={"color": INK})
    fig.update_yaxes(autorange="reversed", showgrid=False, showline=False)
    return fig


def steps_finding(df) -> str | None:
    """One sentence: at which step the channels differ most (largest spread of rates)."""
    spreads = []
    for column, name, _ in STEP_RATES:
        values = to_float(df[column]).dropna()
        if len(values) > 1:
            spreads.append((values.max() - values.min(), name, values.min(), values.max()))
    if not spreads:
        return None
    widest = max(spreads)
    _, name, lo, hi = widest
    others = ", ".join(f"{n} {a:.0f}–{b:.0f}%" for _, n, a, b in [s for s in spreads if s is not widest])
    return f"Channels differ most at {name}: {lo:.0f}% to {hi:.0f}%." + (
        f" The other steps vary much less ({others})." if others else ""
    )


def days_figure(df) -> go.Figure:
    """People per week of days from first lead to first payment; median and P90 marked and labelled."""
    weeks = to_float(df["from_day"])
    fig = go.Figure(
        go.Bar(
            x=weeks + 3.5,
            y=df["people"],
            width=6.4,  # a 0.6-day gap between weekly bars
            marker_color=PRIMARY,
            customdata=list(zip(weeks.astype(int), (weeks + 6).astype(int), strict=True)),
            hovertemplate="Days %{customdata[0]}–%{customdata[1]}: %{y:,} people<extra></extra>",
        )
    )
    median, p90 = float(df["median_days"].iloc[0]), float(df["p90_days"].iloc[0])
    for value, label, dash in ((median, "Median", "solid"), (p90, "90th percentile", "dash")):
        fig.add_vline(
            x=value,
            line={"color": INK, "width": 2, "dash": dash},
            annotation={"text": f"{label}: {value:.0f} days", "font": {"color": INK, "size": 12}},
            annotation_position="top right",
        )
    base_layout(fig, height=300, x_title="Days from first lead to first payment", y_title="People")
    fig.update_xaxes(rangemode="tozero", showgrid=False)
    fig.update_yaxes(range=[0, float(df["people"].max()) * 1.18])  # room for the line labels
    return fig


def register(app: Dash) -> None:
    @app.callback(Output("funnel-tiles", "children"), Input("filters", "data"))
    def _tiles(filters):
        totals = da.get_funnel_totals(da.Filters.from_store(filters), user_role())
        if totals["leads"] == 0 and totals["applications"] == 0:
            return [empty_state()]
        pcts = _step_pct(totals)
        details = [
            "People, counted once (first lead)",
            f"{fmt_pct(pcts[1])} of leads",
            f"{fmt_pct(pcts[2])} of applications",
            f"{fmt_pct(pcts[3])} of admitted",
        ]
        return [tile(name, fmt_int(totals[k]), d) for (k, name), d in zip(STAGES, details, strict=True)]

    @app.callback(Output("funnel-chart", "children"), Input("filters", "data"))
    def _funnel(filters):
        totals = da.get_funnel_totals(da.Filters.from_store(filters), user_role())
        if not any(totals.values()):
            return empty_state()
        return graph(funnel_figure(totals))

    @app.callback(Output("funnel-channel-chart", "children"), Input("filters", "data"))
    def _channels(filters):
        df = da.get_funnel_by_channel(da.Filters.from_store(filters), user_role())
        if df.empty or df["lead_to_paid_pct"].notna().sum() == 0:
            return empty_state()
        return [
            graph(channel_figure(df)),
            table_view(
                df,
                [
                    ("channel", "Channel", "text"),
                    ("leads", "Leads", "int"),
                    ("applications", "Applications", "int"),
                    ("admitted", "Admitted", "int"),
                    ("paid", "Paid", "int"),
                    ("lead_to_application_pct", "Lead → application %", "pct"),
                    ("application_to_admitted_pct", "Application → admitted %", "pct"),
                    ("admitted_to_paid_pct", "Admitted → paid %", "pct"),
                    ("lead_to_paid_pct", "Lead → paid %", "pct"),
                ],
                summary="Every step by channel",
            ),
        ]

    @app.callback(Output("funnel-program-chart", "children"), Input("filters", "data"))
    def _programs(filters):
        df = program_table(da.get_funnel_table(da.Filters.from_store(filters), user_role()))
        if df.empty or df["lead_to_paid_pct"].notna().sum() == 0:
            return empty_state()
        return [
            graph(program_figure(df)),
            table_view(
                df,
                [
                    ("program_name", "Program", "text"),
                    ("leads", "Leads", "int"),
                    ("applications", "Applications", "int"),
                    ("admitted", "Admitted", "int"),
                    ("paid", "Paid", "int"),
                    ("lead_to_paid_pct", "Lead → paid %", "pct"),
                ],
            ),
        ]

    @app.callback(Output("funnel-steps-chart", "children"), Input("filters", "data"))
    def _steps(filters):
        df = da.get_funnel_by_channel(da.Filters.from_store(filters), user_role())
        if df.empty:
            return empty_state()
        finding = steps_finding(df)
        return [graph(steps_figure(df)), html.P(finding, className="finding") if finding else None]

    @app.callback(Output("funnel-days-chart", "children"), Input("filters", "data"))
    def _days(filters):
        df = da.get_days_to_payment(da.Filters.from_store(filters), user_role())
        if df.empty:
            return empty_state()
        excluded = int(df["excluded_negative"].iloc[0])
        return [
            graph(days_figure(df)),
            html.P(
                f"Half of paying people paid within {float(df['median_days'].iloc[0]):.0f} days of their"
                f" first contact, and 9 in 10 within {float(df['p90_days'].iloc[0]):.0f}."
                f" Counted: {fmt_int(df['people'].sum())} people with both a lead and a payment"
                + (f"; {excluded:,} excluded (payment dated before the lead)." if excluded else "."),
                className="note",
            ),
            table_view(
                df.assign(to_day=to_float(df["from_day"]) + 6),
                [("from_day", "From day", "int"), ("to_day", "To day", "int"), ("people", "People", "int")],
            ),
        ]

    @app.callback(Output("funnel-trend-chart", "children"), Input("filters", "data"))
    def _trend(filters):
        df = da.get_conversion_by_intake(da.Filters.from_store(filters), user_role())
        if df.empty or df["lead_to_application_pct"].isna().all():
            return empty_state()
        return [
            graph(trend_figure(df)),
            table_view(
                df,
                [
                    ("intake_code", "Intake", "text"),
                    ("lead_to_application_pct", "Lead → application %", "pct"),
                    ("application_to_admitted_pct", "Application → admitted %", "pct"),
                    ("admitted_to_paid_pct", "Admitted → paid %", "pct"),
                ],
            ),
        ]

    @app.callback(Output("funnel-time-chart", "children"), Input("filters", "data"))
    def _time(filters):
        df = da.get_time_to_convert(da.Filters.from_store(filters), user_role())
        if df.empty or df["apply_median"].isna().all():
            return empty_state()
        excluded = int(df["excluded_negative"].sum())
        return [
            html.Div(
                className="grid-2",
                children=[
                    graph(time_figure(df, "apply", "first lead → application")),
                    graph(time_figure(df, "pay", "application → first payment")),
                ],
            ),
            html.P(
                f"{excluded:,} people excluded because a step is dated before the previous one.",
                className="note",
                style={"color": INK_SECONDARY},
            ),
            table_view(
                df,
                [
                    ("program_name", "Program", "text"),
                    ("apply_median", "To apply: median", "days"),
                    ("apply_p90", "To apply: P90", "days"),
                    ("pay_median", "To pay: median", "days"),
                    ("pay_p90", "To pay: P90", "days"),
                    ("applicants", "Applicants", "int"),
                ],
            ),
        ]

    @app.callback(Output("funnel-table", "children"), Input("filters", "data"))
    def _table(filters):
        df = da.get_funnel_table(da.Filters.from_store(filters), user_role())
        if df.empty:
            return empty_state()
        details = table_view(
            df,
            [
                ("intake_code", "Intake", "text"),
                ("program_name", "Program", "text"),
                ("leads", "Leads", "int"),
                ("applications", "Applications", "int"),
                ("admitted", "Admitted", "int"),
                ("paid", "Paid", "int"),
                ("lead_to_application_pct", "Lead → application %", "pct"),
                ("application_to_admitted_pct", "Application → admitted %", "pct"),
                ("admitted_to_paid_pct", "Admitted → paid %", "pct"),
            ],
            summary="Table",
        )
        details.open = True
        return details
