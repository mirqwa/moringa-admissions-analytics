"""Severity rules of the data-quality checks (no database needed)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from pipeline.quality import CHECKS, Check, CheckResult, DataQualityError, evaluate, raise_on_critical

BOTH = Check("both", "x <= 5 (warning), <= 20 (critical)", "SELECT 1", Decimal(5), Decimal(20))
CRITICAL_ONLY = Check("crit", "0 rows", "SELECT 1", fail_above=Decimal(0))
WARNING_ONLY = Check("warn", "0 rows", "SELECT 1", warn_above=Decimal(0))


@pytest.mark.parametrize(
    ("check", "observed", "severity", "passed"),
    [
        (BOTH, 0, "critical", True),
        (BOTH, 5, "critical", True),  # on the threshold = still passes
        (BOTH, 6, "warning", False),
        (BOTH, 20, "warning", False),
        (BOTH, 21, "critical", False),
        (CRITICAL_ONLY, 0, "critical", True),
        (CRITICAL_ONLY, 1, "critical", False),
        (WARNING_ONLY, 0, "warning", True),
        (WARNING_ONLY, 10**6, "warning", False),  # a warning-only check never fails the run
    ],
)
def test_thresholds(check, observed, severity, passed):
    result = evaluate(check, Decimal(observed))
    assert (result.severity, result.passed) == (severity, passed)


def test_only_critical_failures_raise_and_the_message_names_them():
    results = [
        evaluate(WARNING_ONLY, Decimal(3)),
        evaluate(CRITICAL_ONLY, Decimal(0)),
    ]
    raise_on_critical(results)  # warnings alone do not raise

    results.append(evaluate(BOTH, Decimal(25)))
    with pytest.raises(DataQualityError, match=r"both: observed 25, expected x <= 5") as exc:
        raise_on_critical(results)
    assert "warn: observed" not in str(exc.value) and len(exc.value.results) == 3


def test_check_names_are_unique_and_every_check_has_a_threshold():
    names = [c.name for c in CHECKS]
    assert len(names) == len(set(names))
    assert all(c.warn_above is not None or c.fail_above is not None for c in CHECKS)


def test_summary_is_readable():
    r = CheckResult("freshness.leads", "critical", False, Decimal(22), "<= 14 days")
    assert r.summary() == "freshness.leads: observed 22, expected <= 14 days"
