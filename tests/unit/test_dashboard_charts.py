"""The dashboard's chart logic, without a database: rates, shares, colours and the stated finding."""

from __future__ import annotations

import pandas as pd
import pytest

from webapp.views import funnel, marketing
from webapp.views.components import (
    SEQUENTIAL,
    contrast,
    sequential_colorscale,
    sequential_colour,
    sequential_index,
    text_on,
)

CHANNELS = pd.DataFrame(
    {
        "channel": ["Referral", "TikTok", "Unknown"],
        "channel_type": ["unpaid", "paid", "unknown"],
        "leads": [100, 200, 0],
        "applications": [53, 20, 10],
        "admitted": [37, 15, 7],
        "paid": [27, 11, 5],
        "lead_to_application_pct": [53.0, 10.0, None],
        "application_to_admitted_pct": [69.0, 76.0, 72.0],
        "admitted_to_paid_pct": [73.0, 75.0, 79.0],
        "lead_to_paid_pct": [27.0, 5.5, None],
    }
)


def test_every_heatmap_cell_prints_readable_text():
    for colour in SEQUENTIAL:
        assert contrast(text_on(colour), colour) >= 4.5, colour


def test_the_colour_drawn_is_the_colour_the_text_was_chosen_for():
    """Cells are drawn from their step index, which lands mid-band: never on an ambiguous edge."""
    scale, n = sequential_colorscale(), len(SEQUENTIAL)
    bands = list(zip(scale[::2], scale[1::2], strict=True))
    for value in (0, 7, 33.3, 50, 50.0001, 66.6, 99, 100):  # 50 sits exactly on a band edge
        i = sequential_index(value, 0, 100)
        t = (i + 0.5) / n  # where Plotly places z = i with zmin -0.5 and zmax n - 0.5
        drawn = [c for (lo, c), (hi, _) in bands if lo < t < hi]
        assert drawn == [sequential_colour(value, 0, 100)], value


def test_ramp_runs_light_to_dark():
    from webapp.views.components import _luminance

    lums = [_luminance(c) for c in SEQUENTIAL]
    assert lums == sorted(lums, reverse=True)


def test_heatmap_rows_follow_the_channel_chart_with_unknown_last_and_every_cell_labelled():
    fig = funnel.steps_figure(CHANNELS)
    assert list(fig.data[0].y) == ["Referral", "TikTok", "Unknown"]
    texts = [a.text for a in fig.layout.annotations]
    assert len(texts) == 9 and texts[6] == "–"  # Unknown has no lead → application rate


def test_the_finding_names_the_step_where_channels_differ_most():
    text = funnel.steps_finding(CHANNELS)
    assert text.startswith("Channels differ most at Lead → application: 10% to 53%.")
    assert text.index("Application → admitted") < text.index("Admitted → paid")  # funnel order


def test_program_rates_come_from_summed_counts():
    table = pd.DataFrame(
        {
            "program_name": ["DS", "DS", "SE"],
            "leads": [100, 300, 0],
            "applications": [30, 90, 5],
            "admitted": [20, 60, 3],
            "paid": [10, 50, 2],
        }
    )
    by_program = funnel.program_table(table).set_index("program_name")
    assert by_program.loc["DS", "lead_to_paid_pct"] == pytest.approx(15.0)  # 60 / 400, not mean(10, 16.7)
    assert pd.isna(by_program.loc["SE", "lead_to_paid_pct"])  # no leads: no rate, not 0 or infinity


def test_spend_and_student_shares_each_add_up_to_100():
    paid = pd.DataFrame(
        {"channel": ["A", "B", "C"], "matured_spend_kes": [500, 300, 200], "matured_enrolled": [10, 30, 60]}
    )
    shares = marketing.share_table(paid)
    assert shares["spend_share_pct"].sum() == pytest.approx(100)
    assert shares["enrolled_share_pct"].sum() == pytest.approx(100)
    assert list(shares["channel"]) == ["A", "B", "C"]  # largest spend share first
