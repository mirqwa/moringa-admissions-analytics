"""Map free-text program and channel names to controlled values.

The mappings live in config/*.csv rather than in code, so someone in the
business can review or extend them without reading Python. Any value not in
a table is quarantined, never guessed, so new spellings surface as rejects.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pipeline.config import PROJECT_ROOT
from pipeline.transform.errors import CleaningError

CONFIG_DIR = PROJECT_ROOT / "config"

# Display label of each program lineage in campaign names (campaigns.csv uses
# "Software Engineering" for SE throughout, even after the 2026-03 rename).
CAMPAIGN_PROGRAM_LABELS: dict[str | None, str] = {
    "SE": "Software Engineering",
    "DS": "Data Science",
    "CYB": "Cybersecurity",
    "UX": "UI/UX Design",
    None: "Brand Awareness",
}


def alias_key(raw: str) -> str:
    """Lower-case, trim and collapse internal whitespace: '  Data  Science ' -> 'data science'."""
    return re.sub(r"\s+", " ", raw.strip().lower())


@dataclass(frozen=True)
class Channel:
    name: str  # 'Facebook', 'Organic', ...
    channel_type: str  # 'paid' | 'unpaid'


@dataclass(frozen=True)
class Aliases:
    programs: dict[str, str]  # alias key -> program_code
    channels: dict[str, Channel]  # alias key -> channel
    offline_campaigns: dict[str, tuple[str, str]]  # alias key -> (campaign_name, channel)

    def program(self, raw: str | None) -> str:
        """'Software Eng', 'SE', 'Full-Stack Software Engineering' -> 'SE'."""
        code = self.programs.get(alias_key(raw or ""))
        if code is None:
            raise CleaningError("UNMAPPED_PROGRAM", f"program not in config/program_aliases.csv: {raw!r}")
        return code

    def channel(self, raw: str | None) -> Channel:
        """'FB', 'Facebook Ads', 'Tik Tok' -> Channel('Facebook', 'paid') etc."""
        channel = self.channels.get(alias_key(raw or ""))
        if channel is None:
            raise CleaningError("UNMAPPED_CHANNEL", f"channel not in config/channel_aliases.csv: {raw!r}")
        return channel

    def offline_campaign(self, raw: str) -> tuple[str, str] | None:
        """Canonical (name, channel) for a known offline campaign, else None."""
        return self.offline_campaigns.get(alias_key(raw))


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _unique(pairs: list[tuple[str, object]], path: Path) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result and result[key] != value:
            raise ValueError(f"{path.name}: alias {key!r} maps to two different values")
        result[key] = value
    return result


@lru_cache(maxsize=4)
def load_aliases(config_dir: Path = CONFIG_DIR) -> Aliases:
    """Load the three alias tables once per process."""
    p_path = config_dir / "program_aliases.csv"
    c_path = config_dir / "channel_aliases.csv"
    o_path = config_dir / "offline_campaigns.csv"
    programs = _unique([(alias_key(r["alias"]), r["program_code"]) for r in _read_csv(p_path)], p_path)
    channels = _unique(
        [(alias_key(r["alias"]), Channel(r["channel"], r["channel_type"])) for r in _read_csv(c_path)], c_path
    )
    offline = _unique(
        [(alias_key(r["campaign_name"]), (r["campaign_name"], r["channel"])) for r in _read_csv(o_path)],
        o_path,
    )
    return Aliases(programs, channels, offline)
