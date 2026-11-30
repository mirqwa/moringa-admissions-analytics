"""Shared chart pieces: one look for every chart, plus tiles, empty states and table views.

Chart rules (design decision 11.1): every chart has a title that states the
question, labelled axes with units, sorted categories; no 3D, no pies, no
dual axes. Colour follows the entity (a channel keeps its colour whatever the
filters), and every chart has a "Show as table" view, so no value is reachable
only by hovering or by colour.
"""

from __future__ import annotations

from collections.abc import Sequence

import pandas as pd
import plotly.graph_objects as go
from dash import dash_table, dcc, html

# Categorical palette in fixed slot order, led by Moringa's orange and blue (moringaschool.com).
# Validated (light mode, white surface) with the dataviz palette validator: every adjacent pair
# is >= 16.8 Delta E apart for each colour-vision deficiency and 17.2 for normal vision. Gold,
# teal and pink are below 3:1 against white, so every chart keeps its legend and table view.
SERIES = ("#fa510f", "#0a96c1", "#f2a600", "#ee7fac", "#008a17", "#00b894", "#6a4ce2", "#ec4647")
PRIMARY, SECONDARY = SERIES[0], SERIES[1]
INK, INK_SECONDARY = "#101f3c", "#5a6478"  # Moringa navy; navy-tinted grey (6:1 on white)
GRID, AXIS, SURFACE = "#e7e7e7", "#c2c2c2", "#ffffff"
DE_EMPHASIS = "#a3a3a3"

# Colour follows the channel, never its rank.
CHANNEL_COLORS = dict(zip(("Facebook", "Google", "Instagram", "LinkedIn", "TikTok"), SERIES, strict=False))

# Sequential ramp (one hue, light -> dark) for magnitude on a grid (the funnel heatmap): the
# dataviz reference blue, steps 100-700. Text on each cell is navy or white, whichever has the
# higher WCAG contrast with that cell (text_on): at least 4.77:1 on every step. Step 450
# (#257de0) is left out: neither navy (3.9:1) nor white (4.1:1) reaches 4.5:1 on it.
SEQUENTIAL = (
    "#cce3fd", "#b6d5f8", "#9dc8f7", "#84b9f3", "#6aabf1", "#519ced", "#338ced",
    "#2370cd", "#1b64be", "#1757ac", "#0f4a96", "#0e3d7e",
)  # fmt: skip

FONT = '"Gotham Rounded", system-ui, -apple-system, "Segoe UI", sans-serif'
NO_DATA = "No data for these filters. Clear or widen the filters above."


def base_layout(fig: go.Figure, *, height: int, x_title: str = "", y_title: str = "") -> go.Figure:
    fig.update_layout(
        height=height,
        margin={"l": 8, "r": 24, "t": 8, "b": 8},
        paper_bgcolor=SURFACE,
        plot_bgcolor=SURFACE,
        font={"family": FONT, "size": 13, "color": INK},
        hoverlabel={"font": {"family": FONT}, "bgcolor": SURFACE, "bordercolor": AXIS},
        legend={"orientation": "h", "y": 1.02, "yanchor": "bottom", "x": 0, "font": {"color": INK_SECONDARY}},
        barcornerradius=4,
        separators=".,",
    )
    axis = {
        "gridcolor": GRID,
        "linecolor": AXIS,
        "zerolinecolor": AXIS,
        "tickfont": {"color": INK_SECONDARY},
        "title": {"font": {"color": INK_SECONDARY, "size": 12}},
        "automargin": True,
    }
    fig.update_xaxes(**axis, title_text=x_title)
    fig.update_yaxes(**axis, title_text=y_title)
    return fig


def bar_height(n_bars: int, per_bar: int = 40, extra: int = 60) -> int:
    """Horizontal bars stay ~24px thick: the chart grows with the number of bars."""
    return max(160, n_bars * per_bar + extra)


def chart_card(title: str, subtitle: str, body_id: str, *, note: str | None = None) -> html.Div:
    """A titled card whose body is filled by a callback; dcc.Loading shows progress."""
    return html.Div(
        className="card",
        children=[
            html.H3(title),
            html.P(subtitle, className="subtitle"),
            dcc.Loading(html.Div(id=body_id), type="dot", delay_show=300),
            html.P(note, className="note") if note else None,
        ],
    )


def graph(fig: go.Figure) -> dcc.Graph:
    return dcc.Graph(figure=fig, config={"displayModeBar": False, "responsive": True})


def empty_state(message: str = NO_DATA) -> html.Div:
    return html.Div(message, className="empty", role="status")


TABLE_FORMATS = {"int": "{:,.0f}", "kes": "{:,.2f}", "pct": "{:.1f}", "days": "{:.1f}"}


def _records(df: pd.DataFrame, columns: Sequence[tuple[str, str, str]]) -> list[dict]:
    records = df[[c for c, _, _ in columns]].astype(object).where(df.notna(), None).to_dict("records")
    for r in records:  # Decimal -> float for JSON
        for k, v in r.items():
            if v is not None and not isinstance(v, (str, int, float)):
                r[k] = float(v) if hasattr(v, "as_tuple") else str(v)
    return records


def table_view(
    df: pd.DataFrame,
    columns: Sequence[tuple[str, str, str]],
    summary: str = "Show as table",
    *,
    sortable: bool = False,
):
    """Collapsible table of the chart's numbers. columns: (field, header, kind: text|int|kes|pct|days).

    A plain HTML table, formatted here: cheap to draw, so a tab with many charts stays fast
    (measured at 1M rows: each hidden DataTable cost the browser drawing time). `sortable=True`
    (the open main tables) uses a sortable DataTable instead.
    """
    records = _records(df, columns)
    if not sortable:

        def cell(value, kind):
            if value is None:
                text = "–"
            elif kind in TABLE_FORMATS:
                text = TABLE_FORMATS[kind].format(float(value))
            else:
                text = str(value)
            return html.Td(text, className="num" if kind in TABLE_FORMATS else None)

        table = html.Table(
            className="plain-table",
            children=[
                html.Thead(
                    html.Tr(
                        [
                            html.Th(name, className="num" if kind in TABLE_FORMATS else None)
                            for _, name, kind in columns
                        ]
                    )
                ),
                html.Tbody([html.Tr([cell(r[c], kind) for c, _, kind in columns]) for r in records]),
            ],
        )
        return html.Details(className="table-view", children=[html.Summary(summary), table])
    fmt = {kind: {"specifier": spec.strip("{:}")} for kind, spec in TABLE_FORMATS.items()}
    cols = [
        {"id": c, "name": name, **({"type": "numeric", "format": fmt[kind]} if kind in fmt else {})}
        for c, name, kind in columns
    ]
    return html.Details(
        className="table-view",
        children=[
            html.Summary(summary),
            dash_table.DataTable(
                data=records,
                columns=cols,
                sort_action="native",
                style_as_list_view=True,
                style_cell={
                    "fontFamily": FONT,
                    "fontSize": 13,
                    "padding": "6px 10px",
                    "textAlign": "right",
                    "color": INK,
                },
                style_cell_conditional=[
                    {"if": {"column_id": c}, "textAlign": "left"} for c, _, kind in columns if kind == "text"
                ],
                style_table={"overflowX": "auto"},
                style_header={
                    "fontWeight": 600,
                    "color": INK_SECONDARY,
                    "backgroundColor": SURFACE,
                    "borderBottom": "2px solid #feb281",  # Moringa peach, as on the tiles
                },
            ),
        ],
    )


def tile(label: str, value: str, detail: str | None = None, tone: str | None = None) -> html.Div:
    return html.Div(
        className=f"tile {tone or ''}".strip(),
        children=[
            html.Div(label, className="tile-label"),
            html.Div(value, className="tile-value"),
            html.Div(detail, className="tile-detail") if detail else None,
        ],
    )


def _luminance(hex_colour: str) -> float:
    rgb = [int(hex_colour.lstrip("#")[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    """WCAG 2 contrast ratio of two colours."""
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def text_on(fill: str) -> str:
    """Navy or white text, whichever reads better on `fill`."""
    return INK if contrast(INK, fill) >= contrast("#ffffff", fill) else "#ffffff"


def sequential_colour(value: float, lo: float, hi: float) -> str:
    """The ramp step for `value` on a lo..hi scale, in equal bins (0 = lightest)."""
    t = 0.0 if hi <= lo else min(max((value - lo) / (hi - lo), 0.0), 1.0)
    return SEQUENTIAL[min(int(t * len(SEQUENTIAL)), len(SEQUENTIAL) - 1)]


def fmt_int(n) -> str:
    return f"{int(n):,}"


def fmt_kes(amount, compact: bool = True) -> str:
    """KES 503.1M / KES 584 / KES 12.5K. Whole shillings: cents are rounding noise on a dashboard."""
    x = float(amount or 0)
    if compact:
        for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
            if abs(x) >= size:
                return f"KES {x / size:,.1f}{suffix}"
    return f"KES {x:,.0f}"


def fmt_pct(p) -> str:
    return "–" if p is None or pd.isna(p) else f"{float(p):.1f}%"


def to_float(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").astype(float)
