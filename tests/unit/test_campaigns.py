"""Program/channel aliases and campaign-name parsing."""

from datetime import date

import pytest

from pipeline.transform import CleaningError
from pipeline.transform.aliases import load_aliases
from pipeline.transform.campaigns import parse_lead_campaign, parse_month, parse_sheet_campaign, resolve_month


@pytest.fixture(scope="module")
def aliases():
    return load_aliases()


# --------------------------------------------------------------------------- programs and channels


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("Software Engineering", "SE"),
        ("software engineering", "SE"),
        ("Software Eng", "SE"),
        ("SE", "SE"),
        ("Full-Stack Software Engineering", "SE"),  # renamed 2026-03-01, same lineage
        ("Data Science ", "DS"),
        ("DS", "DS"),
        ("CYBER", "CYB"),
        ("Cyber Security", "CYB"),
        ("ui/ux design", "UX"),
        ("UI/UX", "UX"),
        ("UX Design", "UX"),
    ],
)
def test_program_variants_map_to_one_lineage(aliases, raw, code):
    assert aliases.program(raw) == code


def test_unknown_program_is_quarantined(aliases):
    with pytest.raises(CleaningError, match="UNMAPPED_PROGRAM"):
        aliases.program("Blockchain Bootcamp")


@pytest.mark.parametrize(
    ("raw", "channel", "kind"),
    [
        ("FB", "Facebook", "paid"),
        ("Facebook Ads", "Facebook", "paid"),
        ("facebook", "Facebook", "paid"),
        ("Tik Tok", "TikTok", "paid"),
        ("LI", "LinkedIn", "paid"),
        ("Google Ads", "Google", "paid"),  # campaigns.csv channel column
        ("Organic", "Organic", "unpaid"),
        ("WhatsApp", "WhatsApp", "unpaid"),
    ],
)
def test_channel_variants(aliases, raw, channel, kind):
    assert (aliases.channel(raw).name, aliases.channel(raw).channel_type) == (channel, kind)


def test_unknown_channel_is_quarantined(aliases):
    with pytest.raises(CleaningError, match="UNMAPPED_CHANNEL"):
        aliases.channel("Carrier pigeon")


# --------------------------------------------------------------------------- campaign names in leads.csv

JAN_10 = date(2026, 1, 10)


@pytest.mark.parametrize(
    "raw",
    ["facebook-data-science-2026-01", "FB_Jan_DS", "Facebook January - Data Science"],
)
def test_three_formats_give_the_same_campaign(aliases, raw):
    ref = parse_lead_campaign(raw, "Facebook", JAN_10, aliases)
    assert (ref.campaign_name, ref.channel, ref.program_code, ref.month) == (
        "Facebook - Data Science",
        "Facebook",
        "DS",
        date(2026, 1, 1),
    )


@pytest.mark.parametrize(
    ("raw", "name", "program"),
    [
        ("googleads-cybersecurity-2025-12", "Google - Cybersecurity", "CYB"),
        ("instagram-uiux-design-2025-12", "Instagram - UI/UX Design", "UX"),
        ("instagram-brand-awareness-2025-12", "Instagram - Brand Awareness", None),
        ("GA_Dec_CS", "Google - Cybersecurity", "CYB"),
        ("TT_Dec_UX", "TikTok - UI/UX Design", "UX"),
        ("FB_Dec_BRAND", "Facebook - Brand Awareness", None),
        ("LinkedIn December - Software Engineering", "LinkedIn - Software Engineering", "SE"),
    ],
)
def test_real_campaign_names(aliases, raw, name, program):
    ref = parse_lead_campaign(raw, "x-unused", date(2025, 12, 20), aliases)
    assert (ref.campaign_name, ref.program_code, ref.channel_type) == (name, program, "paid")


def test_month_without_year_resolves_to_latest_month_not_after_lead(aliases):
    # A lead created in January 2026 from a "Dec" campaign -> December 2025, not 2026.
    assert parse_lead_campaign("FB_Dec_DS", "FB", date(2026, 1, 5), aliases).month == date(2025, 12, 1)
    assert parse_lead_campaign(
        "Facebook November - Data Science", "FB", date(2026, 11, 18), aliases
    ).month == (date(2026, 11, 1))


@pytest.mark.parametrize(
    ("month", "created", "expected"),
    [
        (12, date(2025, 12, 1), date(2025, 12, 1)),
        (12, date(2026, 2, 1), date(2025, 12, 1)),
        (1, date(2026, 1, 31), date(2026, 1, 1)),
    ],
)
def test_resolve_month(month, created, expected):
    assert resolve_month(month, created) == expected


@pytest.mark.parametrize(
    ("raw", "source", "name", "channel"),
    [
        ("", "Organic", "No campaign - Organic", "Organic"),
        ("N/A", "WhatsApp", "No campaign - WhatsApp", "WhatsApp"),
        ("Referral Program", "Referral", "Referral Program", "Referral"),
        ("Open Day Westlands", "Events", "Open Day Westlands", "Events"),
        ("WhatsApp Broadcast", "WhatsApp", "WhatsApp Broadcast", "WhatsApp"),
    ],
)
def test_unpaid_and_missing_campaigns(aliases, raw, source, name, channel):
    ref = parse_lead_campaign(raw, source, JAN_10, aliases)
    assert (ref.campaign_name, ref.channel, ref.channel_type, ref.program_code, ref.month) == (
        name,
        channel,
        "unpaid",
        None,
        None,
    )


@pytest.mark.parametrize(
    "raw",
    [
        "Summer Promo",  # unknown free text
        "myspace-data-science-2026-01",  # unknown channel
        "facebook-astrology-2026-01",  # unknown program
        "facebook-data-science-2026-13",  # impossible month
        "FB_Foo_DS",  # bad month name
        "Organic January - Data Science",  # paid format with an unpaid channel
    ],
)
def test_unrecognised_campaigns_are_quarantined_not_guessed(aliases, raw):
    with pytest.raises(CleaningError) as e:
        parse_lead_campaign(raw, "Facebook", JAN_10, aliases)
    assert e.value.reason_code == "UNMAPPED_CAMPAIGN"


# --------------------------------------------------------------------------- campaigns.csv


def test_sheet_campaign_matches_lead_campaign(aliases):
    sheet = parse_sheet_campaign("Google - UI/UX Design", "Google Ads", aliases)
    lead = parse_lead_campaign("GA_Dec_UX", "Google", date(2025, 12, 5), aliases)
    assert sheet.campaign_name == lead.campaign_name == "Google - UI/UX Design"


def test_sheet_channel_must_agree_with_name(aliases):
    with pytest.raises(CleaningError, match="does not match"):
        parse_sheet_campaign("Google - Data Science", "Facebook", aliases)


def test_parse_month():
    assert parse_month("2026-05") == date(2026, 5, 1)
    with pytest.raises(CleaningError, match="BAD_DATE"):
        parse_month("May 2026")
