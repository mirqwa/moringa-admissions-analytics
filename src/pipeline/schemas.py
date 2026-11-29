"""pandera schemas for the staging tables (Task 2.2 data-quality checks, layer 1).

These run on the cleaned rows *before* anything is written, as a second,
independent check of the cleaning code: keys unique and not null, accepted
values, formats, and the business rules each table must satisfy. A failure
means a bug in the transform, so the run stops (it is not a data problem:
bad source rows were already quarantined).

The warehouse has its own constraints, and Stage 7 adds SQL checks
(referential integrity, reconciliation, freshness) after the load.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import pandas as pd
import pandera.pandas as pa
from pandera.errors import SchemaErrors

HASH = r"^[0-9a-f]{64}$"
E164_KE = r"^\+254\d{9}$"
PROGRAM = r"^[A-Z]{2,4}$"
INTAKE = r"^\d{4}-(0[1-9]|1[0-2])$"


class StagingValidationError(RuntimeError):
    """The cleaned data breaks a rule it should satisfy by construction: a transform bug."""


def _key(dtype=str, **kw) -> pa.Column:
    return pa.Column(dtype, nullable=False, unique=True, **kw)


def _is_decimal(s: pd.Series) -> bool:
    return bool(s.map(lambda v: isinstance(v, Decimal)).all())


def _kes_matches(df: pd.DataFrame, amount: str, kes: str) -> pd.Series:
    """kes == round(amount * fx_rate, 2), halves away from zero (same rule as the warehouse CHECK)."""
    return df.apply(
        lambda r: (r[amount] * r["fx_rate"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == r[kes],
        axis=1,
    )


def _one_per_person(flag: str):
    return pa.Check(
        lambda df: bool((df.groupby("person_hash")[flag].sum() == 1).all()),
        error=f"every person needs exactly one {flag} lead",
    )


SCHEMAS: dict[str, pa.DataFrameSchema] = {
    "intakes": pa.DataFrameSchema(
        {"intake_code": _key(checks=pa.Check.str_matches(INTAKE)), "start_date": _key(object)}
    ),
    "programs": pa.DataFrameSchema(
        {
            "program_code": pa.Column(str, pa.Check.str_matches(PROGRAM)),
            "program_name": pa.Column(str, pa.Check.str_length(min_value=1)),
            "fee_kes": pa.Column(
                object, [pa.Check(_is_decimal), pa.Check(lambda s: s > 0, element_wise=True)]
            ),
            "valid_from": pa.Column(object),
            "valid_to": pa.Column(object),
        },
        checks=[
            pa.Check(
                lambda df: bool((df["valid_to"] > df["valid_from"]).all()), error="valid_to after valid_from"
            ),
            pa.Check(
                lambda df: not df.duplicated(["program_code", "valid_from"]).any(), error="unique version"
            ),
        ],
    ),
    "persons": pa.DataFrameSchema(
        {
            "person_hash": _key(checks=pa.Check.str_matches(HASH)),
            "identity_basis": pa.Column(str, pa.Check.isin(["email", "phone"])),
            "email": pa.Column(str, pa.Check.str_contains("@"), nullable=True),
            "phone": pa.Column(str, pa.Check.str_matches(E164_KE), nullable=True),
        },
        checks=pa.Check(
            lambda df: bool((df["email"].notna() | df["phone"].notna()).all()),
            error="email or phone required",
        ),
    ),
    "campaigns": pa.DataFrameSchema(
        {
            "campaign_name": _key(),
            "channel": pa.Column(str),
            "channel_type": pa.Column(str, pa.Check.isin(["paid", "unpaid"])),
            "program_code": pa.Column(str, pa.Check.str_matches(PROGRAM), nullable=True),
        }
    ),
    "leads": pa.DataFrameSchema(
        {
            "lead_id": _key(),
            "person_hash": pa.Column(str, pa.Check.str_matches(HASH)),
            "program_code": pa.Column(str, pa.Check.str_matches(PROGRAM)),
            "campaign_name": pa.Column(str),
            "intake_code": pa.Column(str, pa.Check.str_matches(INTAKE), nullable=True),
            "created_date": pa.Column(object),
            "is_first_touch": pa.Column(bool),
            "is_latest": pa.Column(bool),
        },
        checks=[_one_per_person("is_first_touch"), _one_per_person("is_latest")],
    ),
    "applications": pa.DataFrameSchema(
        {
            "application_id": _key(),
            "person_hash": pa.Column(str, pa.Check.str_matches(HASH)),
            "lead_id": pa.Column(str, nullable=True),
            "has_matching_lead": pa.Column(bool),
            "program_code": pa.Column(str, pa.Check.str_matches(PROGRAM)),
            "intake_code": pa.Column(str, pa.Check.str_matches(INTAKE)),
            "status": pa.Column(
                str, pa.Check.isin(["applied", "admitted", "enrolled", "rejected", "withdrawn"])
            ),
            "applied_date": pa.Column(object, nullable=True),
            "decision_date": pa.Column(object, nullable=True),
        },
        checks=pa.Check(
            lambda df: bool(((df["status"] == "applied") == df["decision_date"].isna()).all()),
            error="decision_date present exactly when status is not 'applied'",
        ),
    ),
    "payments": pa.DataFrameSchema(
        {
            "transaction_id": _key(),
            "application_id": pa.Column(str),
            "payment_type": pa.Column(str, pa.Check.isin(["payment", "refund"])),
            "amount_orig": pa.Column(object, pa.Check(_is_decimal)),
            "currency": pa.Column(str, pa.Check.isin(["KES", "USD"])),
            "fx_rate": pa.Column(object, pa.Check(lambda s: s > 0, element_wise=True)),
            "amount_kes": pa.Column(object, pa.Check(_is_decimal)),
            "payment_date": pa.Column(object),
        },
        checks=[
            pa.Check(
                lambda df: bool(((df["payment_type"] == "refund") == (df["amount_orig"] < 0)).all()),
                error="refunds negative, payments positive",
            ),
            pa.Check(lambda df: _kes_matches(df, "amount_orig", "amount_kes"), error="amount_kes conversion"),
        ],
    ),
    "campaign_spend": pa.DataFrameSchema(
        {
            "campaign_name": pa.Column(str),
            "month": pa.Column(object, pa.Check(lambda d: d.day == 1, element_wise=True)),
            "spend_orig": pa.Column(object, pa.Check(lambda s: s >= 0, element_wise=True)),
            "currency": pa.Column(str, pa.Check.isin(["KES", "USD"])),
            "spend_kes": pa.Column(object, pa.Check(_is_decimal)),
        },
        checks=[
            pa.Check(
                lambda df: not df.duplicated(["campaign_name", "month"]).any(), error="unique campaign-month"
            ),
            pa.Check(lambda df: _kes_matches(df, "spend_orig", "spend_kes"), error="spend_kes conversion"),
        ],
    ),
}


def validate_staging(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
    """Validate every staging table; raise StagingValidationError listing all failures."""
    problems = []
    for name, schema in SCHEMAS.items():
        rows = tables[name]
        if not rows:
            continue  # empty tables are checked by row-count reconciliation, not here
        frame = pd.DataFrame(list(rows))
        try:
            schema.validate(frame, lazy=True)  # lazy: collect every failure, not just the first
        except SchemaErrors as exc:
            summary = exc.failure_cases[["column", "check"]].drop_duplicates().head(10).to_dict("records")
            problems.append(f"staging.{name}: {summary}")
    if problems:
        raise StagingValidationError("staging validation failed: " + "; ".join(problems))
