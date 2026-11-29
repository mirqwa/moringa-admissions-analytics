"""Parse campaign names into (channel, program, month).

Salesforce (leads.csv) writes the same paid campaign three ways:

    facebook-data-science-2026-05      slug, with year and month
    FB_May_DS                          code, month name but NO year
    Facebook May - Data Science        long form, month name but NO year

The marketing sheet (campaigns.csv) names it 'Facebook - Data Science' with a
separate month column. Both are reduced to the same canonical campaign name
plus a month, so leads can be joined to spend.

Missing year: the campaign month is taken as the latest month with that name
on or before the lead's created month. In the data, 94% of campaign months
equal the created month and the rest are 1-2 months earlier, never later.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from pipeline.transform.aliases import CAMPAIGN_PROGRAM_LABELS, Aliases, Channel, alias_key
from pipeline.transform.errors import CleaningError
from pipeline.transform.normalise import month_number

_SLUG_RE = re.compile(r"^([a-z]+)-([a-z-]+)-(\d{4})-(\d{2})$")
_CODE_RE = re.compile(r"^([A-Za-z]{2})_([A-Za-z]{3})_([A-Za-z]+)$")
_LONG_RE = re.compile(r"^(\w+) ([A-Za-z]+) - (.+)$")
_SHEET_RE = re.compile(r"^(.+?) - (.+)$")
_NO_CAMPAIGN = {"", "n/a", "na", "none", "-"}
_BRAND = {"brand", "brand awareness"}


@dataclass(frozen=True)
class CampaignRef:
    campaign_name: str  # canonical, matches dw.dim_campaign.campaign_name
    channel: str
    channel_type: str  # 'paid' | 'unpaid'
    program_code: str | None  # None for brand, offline and "no campaign"
    month: date | None  # first day of the campaign month; paid campaigns only


def paid_campaign_name(channel: str, program_code: str | None) -> str:
    """('Facebook', 'DS') -> 'Facebook - Data Science'; ('Google', None) -> 'Google - Brand Awareness'."""
    return f"{channel} - {CAMPAIGN_PROGRAM_LABELS[program_code]}"


def no_campaign_name(channel: str) -> str:
    return f"No campaign - {channel}"


def resolve_month(month: int, created: date) -> date:
    """Latest first-of-month with this month number on or before the created month."""
    year = created.year if month <= created.month else created.year - 1
    return date(year, month, 1)


def _program_from_token(token: str, aliases: Aliases, raw: str) -> str | None:
    key = alias_key(token.replace("-", " ").replace("_", " "))
    if key in _BRAND:
        return None
    try:
        return aliases.program(key)
    except CleaningError:
        raise CleaningError("UNMAPPED_CAMPAIGN", f"unknown program in campaign name: {raw!r}") from None


def _paid_channel(token: str, aliases: Aliases, raw: str) -> Channel:
    try:
        channel = aliases.channel(token)
    except CleaningError:
        raise CleaningError("UNMAPPED_CAMPAIGN", f"unknown channel in campaign name: {raw!r}") from None
    if channel.channel_type != "paid":
        raise CleaningError("UNMAPPED_CAMPAIGN", f"campaign format used with unpaid channel: {raw!r}")
    return channel


def _paid(channel: Channel, program_code: str | None, month: date) -> CampaignRef:
    return CampaignRef(
        campaign_name=paid_campaign_name(channel.name, program_code),
        channel=channel.name,
        channel_type=channel.channel_type,
        program_code=program_code,
        month=month,
    )


def parse_lead_campaign(raw: str | None, source: str | None, created: date, aliases: Aliases) -> CampaignRef:
    """Campaign of one lead record. `source` is the lead's source column, used
    when there is no campaign ('No campaign - Organic')."""
    text = (raw or "").strip()

    if alias_key(text) in _NO_CAMPAIGN:
        channel = aliases.channel(source)
        return CampaignRef(no_campaign_name(channel.name), channel.name, channel.channel_type, None, None)

    if offline := aliases.offline_campaign(text):
        name, channel_name = offline
        channel = aliases.channel(channel_name)
        return CampaignRef(name, channel.name, channel.channel_type, None, None)

    if m := _SLUG_RE.match(text):
        year, month = int(m[3]), int(m[4])
        if not 1 <= month <= 12:
            raise CleaningError("UNMAPPED_CAMPAIGN", f"bad month in campaign name: {raw!r}")
        channel = _paid_channel(m[1], aliases, raw)
        return _paid(channel, _program_from_token(m[2], aliases, raw), date(year, month, 1))

    if m := _CODE_RE.match(text):
        channel = _paid_channel(m[1], aliases, raw)
        month = _month(m[2], raw)
        return _paid(channel, _program_from_token(m[3], aliases, raw), resolve_month(month, created))

    if m := _LONG_RE.match(text):
        channel = _paid_channel(m[1], aliases, raw)
        month = _month(m[2], raw)
        return _paid(channel, _program_from_token(m[3], aliases, raw), resolve_month(month, created))

    raise CleaningError("UNMAPPED_CAMPAIGN", f"unrecognised campaign name: {raw!r}")


def _month(name: str, raw: str) -> int:
    try:
        return month_number(name)
    except CleaningError:
        raise CleaningError("UNMAPPED_CAMPAIGN", f"bad month in campaign name: {raw!r}") from None


def parse_sheet_campaign(name: str | None, channel_col: str | None, aliases: Aliases) -> CampaignRef:
    """A campaign from the marketing sheet: 'Facebook - Data Science' with channel 'Facebook'.

    The channel column and the name must agree ('Google Ads' and 'Google - ...' both mean Google).
    The month is a separate column, parsed with parse_month().
    """
    text = (name or "").strip()
    m = _SHEET_RE.match(text)
    if not m:
        raise CleaningError("UNMAPPED_CAMPAIGN", f"unrecognised campaign name: {name!r}")
    channel = _paid_channel(m[1], aliases, text)
    if aliases.channel(channel_col).name != channel.name:
        raise CleaningError("UNMAPPED_CAMPAIGN", f"channel {channel_col!r} does not match campaign {name!r}")
    program_code = _program_from_token(m[2], aliases, text)
    return CampaignRef(
        paid_campaign_name(channel.name, program_code), channel.name, "paid", program_code, None
    )


def parse_month(raw: str | None) -> date:
    """'2026-05' -> date(2026, 5, 1)."""
    m = re.fullmatch(r"(\d{4})-(\d{2})", (raw or "").strip())
    if not m or not 1 <= int(m[2]) <= 12:
        raise CleaningError("BAD_DATE", f"expected YYYY-MM, got {raw!r}")
    return date(int(m[1]), int(m[2]), 1)
