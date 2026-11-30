"""The dashboard's chart logic, without a database: rates, shares, colours and the stated finding."""

from __future__ import annotations

import pandas as pd
import pytest

from webapp.views import funnel, marketing
from webapp.views.components import (
    SEQUENTIAL,
    contrast,
    sequential_colour,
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


def test_values_map_to_the_ramp_in_equal_bins():
    assert sequential_colour(0, 0, 100) == SEQUENTIAL[0]
    assert sequential_colour(100, 0, 100) == SEQUENTIAL[-1]
    assert sequential_colour(-5, 0, 100) == SEQUENTIAL[0] and sequential_colour(250, 0, 100) == SEQUENTIAL[-1]
    assert sequential_colour(50, 0, 100) == SEQUENTIAL[len(SEQUENTIAL) // 2]


def test_ramp_runs_light_to_dark():
    from webapp.views.components import _luminance

    lums = [_luminance(c) for c in SEQUENTIAL]
    assert lums == sorted(lums, reverse=True)


def test_heatmap_rows_follow_the_channel_chart_with_unknown_last_and_every_cell_labelled():
    grid = funnel.steps_grid(CHANNELS)
    rows = grid.children[1].children
    assert [r.children[0].children for r in rows] == ["Referral", "TikTok", "Unknown"]
    cells = [c for r in rows for c in r.children[1:]]
    assert len(cells) == 9 and cells[6].children == "–"  # Unknown has no lead → application rate
    for c in cells:
        if c.children != "–":  # the text colour drawn is the one chosen for that cell's colour
            assert contrast(c.style["color"], c.style["backgroundColor"]) >= 4.5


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
