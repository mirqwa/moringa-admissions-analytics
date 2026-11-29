"""Raw rows -> clean staging rows + rejects (design section 6). Pure Python: no database.

`build_staging()` takes the newest raw batch of every source (lists of dicts of
strings, as stored in raw.*) and returns:

* the rows for each staging table, typed and normalised;
* every problem found, as a Reject with a reason code and the original record;
* a reconciliation per source proving that
      raw rows = staged + merged duplicates + quarantined + suppressed (erased).

Order matters, because later sources are resolved against earlier ones:
intakes and programs -> leads (and people) -> applications -> payments -> spend.

Reject actions (ops.reason_code.action):
  quarantined  the row is NOT staged             (e.g. UNKNOWN_STUDENT)
  merged       duplicate of a staged row         (DUPLICATE_TXN)
  fixed        staged with the bad field NULL    (FUTURE_DATE)
  flagged      staged unchanged, but noted       (DUPLICATE_LEAD, BAD_EMAIL)
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pipeline.transform.aliases import Aliases
from pipeline.transform.campaigns import CampaignRef, parse_lead_campaign, parse_month, parse_sheet_campaign
from pipeline.transform.currency import FxRates, Money, parse_spend
from pipeline.transform.errors import CleaningError
from pipeline.transform.identity import Identity, person_hash, resolve_identities
from pipeline.transform.normalise import (
    normalise_currency,
    normalise_email,
    normalise_payment_type,
    normalise_phone,
    normalise_status,
    parse_amount,
    parse_date,
    parse_timestamp,
)

RawRow = Mapping[str, Any]  # source columns as text, plus "_row_num"
OPEN_END = date(9999, 12, 31)


# =============================================================================
# Rejects
# =============================================================================


@dataclass(frozen=True)
class Reject:
    source: str
    row_num: int  # 1 = first data row of its file version
    reason_code: str
    action: str
    message: str
    raw: dict[str, str]
    file_name: str = ""  # file and version the row came from (rows can span several versions)
    file_hash: str = ""
    extra: dict[str, Any] = field(default_factory=dict)  # stored in ops.rejects.details (e.g. amount_kes)

    @property
    def row_key(self) -> tuple[str, int]:
        return (self.file_hash, self.row_num)


class Rejects:
    """Collects every problem found. Methods are named after the action taken."""

    def __init__(self) -> None:
        self.items: list[Reject] = []

    def _add(
        self, action: str, code: str, source: str, row: RawRow, message: str, extra: dict | None = None
    ) -> None:
        raw = {k: v for k, v in row.items() if not k.startswith("_")}
        self.items.append(
            Reject(
                source,
                int(row["_row_num"]),
                code,
                action,
                message,
                raw,
                file_name=row.get("_source_file", ""),
                file_hash=row.get("_file_hash", ""),
                extra=extra or {},
            )
        )

    def quarantine(
        self, code: str, source: str, row: RawRow, message: str, extra: dict | None = None
    ) -> None:
        self._add("quarantined", code, source, row, message, extra)

    def merge(self, code: str, source: str, row: RawRow, message: str, extra: dict | None = None) -> None:
        self._add("merged", code, source, row, message, extra)

    def fix(self, code: str, source: str, row: RawRow, message: str) -> None:
        self._add("fixed", code, source, row, message)

    def flag(self, code: str, source: str, row: RawRow, message: str) -> None:
        self._add("flagged", code, source, row, message)

    def count(self, *, source: str | None = None, action: str | None = None, code: str | None = None) -> int:
        return sum(
            1
            for r in self.items
            if (source is None or r.source == source)
            and (action is None or r.action == action)
            and (code is None or r.reason_code == code)
        )

    def rows_with_action(self, source: str, action: str) -> set[tuple[str, int]]:
        """Source rows (file version, row number) that received this action."""
        return {r.row_key for r in self.items if r.source == source and r.action == action}


# =============================================================================
# Context and result
# =============================================================================


@dataclass(frozen=True)
class Context:
    as_of: date  # the run's "today": later dates are invalid
    aliases: Aliases
    fx: FxRates
    hmac_key: str
    suppressed_hashes: frozenset[str] = frozenset()  # people who asked to be erased


@dataclass
class StagingResult:
    tables: dict[str, list[dict[str, Any]]]
    rejects: Rejects
    reconciliation: dict[str, dict[str, int]]


class ReconciliationError(RuntimeError):
    """Rows were lost or invented: a bug in the transform, never a data problem."""


# =============================================================================
# Helpers
# =============================================================================


def _text(row: RawRow, column: str) -> str:
    return (row.get(column) or "").strip()


def _required_date(raw: str | None, column: str) -> date:
    value = parse_date(raw)
    if value is None:
        raise CleaningError("BAD_DATE", f"{column} is blank")
    return value


def _not_after(value: date, as_of: date, column: str) -> date:
    if value > as_of:
        raise CleaningError("BAD_DATE", f"{column} {value} is after the as-of date {as_of}")
    return value


def _optional(rejects: Rejects, source: str, row: RawRow, fn, raw: str | None):
    """Clean an optional field: a malformed value is flagged and treated as missing."""
    try:
        return fn(raw)
    except CleaningError as e:
        rejects.flag(e.reason_code, source, row, e.message)
        return None


def _unique_keys(rows: Sequence[RawRow], key_col: str, source: str, rejects: Rejects) -> list[RawRow]:
    """Drop rows with a blank or repeated primary key (quarantined). Payments use their own rule."""
    seen: set[str] = set()
    kept = []
    for row in rows:
        key = _text(row, key_col)
        if not key:
            rejects.quarantine("MISSING_KEY", source, row, f"{key_col} is blank")
        elif key in seen:
            rejects.quarantine("DUPLICATE_KEY", source, row, f"{key_col} {key!r} appears more than once")
        else:
            seen.add(key)
            kept.append(row)
    return kept


# =============================================================================
# Reference tables
# =============================================================================


def clean_intakes(rows: Sequence[RawRow], ctx: Context, rejects: Rejects) -> list[dict]:
    out = []
    for row in _unique_keys(rows, "intake", "intakes", rejects):
        try:
            code = _text(row, "intake")
            if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", code):
                raise CleaningError("MISSING_KEY", f"intake code must be YYYY-MM, got {code!r}")
            start = _required_date(row["start_date"], "start_date")
        except CleaningError as e:
            rejects.quarantine(e.reason_code, "intakes", row, e.message)
            continue
        out.append({"intake_code": code, "start_date": start, "_row_num": row["_row_num"]})
    return sorted(out, key=lambda r: r["start_date"])


def clean_programs(rows: Sequence[RawRow], ctx: Context, rejects: Rejects) -> list[dict]:
    """program_fees.csv -> one version per (program lineage, effective date).

    valid_to of each version is the next version's valid_from (exclusive), so
    the versions of a program never overlap and never leave a gap.
    """
    versions: dict[tuple[str, date], dict] = {}
    for row in rows:
        try:
            code = ctx.aliases.program(row["program"])
            valid_from = _required_date(row["effective_from"], "effective_from")
            fee = parse_amount(row["fee_kes"])
            if fee <= 0:
                raise CleaningError("BAD_AMOUNT", f"fee must be positive, got {fee}")
            if (code, valid_from) in versions:
                raise CleaningError("DUPLICATE_KEY", f"two fees for {code} from {valid_from}")
        except CleaningError as e:
            rejects.quarantine(e.reason_code, "program_fees", row, e.message)
            continue
        versions[(code, valid_from)] = {
            "program_code": code,
            "program_name": _text(row, "program"),
            "fee_kes": fee,
            "valid_from": valid_from,
            "_row_num": row["_row_num"],
        }

    out = []
    by_code: dict[str, list[dict]] = defaultdict(list)
    for v in versions.values():
        by_code[v["program_code"]].append(v)
    for code_versions in by_code.values():
        code_versions.sort(key=lambda v: v["valid_from"])
        for current, following in zip(code_versions, [*code_versions[1:], None], strict=True):
            out.append({**current, "valid_to": following["valid_from"] if following else OPEN_END})
    return out


def attribute_intake(created: date, intakes: Sequence[dict]) -> str | None:
    """README_data: first intake whose start date is at least 14 days after creation."""
    for intake in intakes:  # sorted by start_date
        if (intake["start_date"] - created).days >= 14:
            return intake["intake_code"]
    return None


# =============================================================================
# Leads and people
# =============================================================================


@dataclass
class _Lead:
    row: RawRow
    lead_id: str
    email: str | None
    phone: str | None
    full_name: str
    program_code: str
    campaign: CampaignRef
    intake_code: str | None
    created: date
    updated: Any
    identity: Identity | None = None
    person_hash: str | None = None


@dataclass
class _People:
    """Everything later steps need to know about the people found in leads."""

    hash_by_lead: dict[str, str] = field(default_factory=dict)  # staged lead_id -> person_hash
    hash_by_email: dict[str, str] = field(default_factory=dict)  # identity email -> person_hash
    suppressed_leads: set[str] = field(default_factory=set)
    first_lead_date: dict[str, date] = field(default_factory=dict)
    persons: dict[str, dict] = field(default_factory=dict)  # person_hash -> staging.persons row


def clean_leads(
    rows: Sequence[RawRow], intakes: Sequence[dict], ctx: Context, rejects: Rejects
) -> tuple[list[dict], list[CampaignRef], _People, int]:
    """Returns (staging.leads rows, campaign refs seen, people, number suppressed)."""
    cleaned: list[_Lead] = []
    for row in _unique_keys(rows, "lead_id", "leads", rejects):
        try:
            created = _not_after(
                _required_date(row["created_date"], "created_date"), ctx.as_of, "created_date"
            )
            updated = parse_timestamp(row["updated_at"])
            if updated is None:
                raise CleaningError("BAD_DATE", "updated_at is blank")
            program_code = ctx.aliases.program(row["program_interest"])
            campaign = parse_lead_campaign(row["campaign"], row["source"], created, ctx.aliases)
        except CleaningError as e:
            rejects.quarantine(e.reason_code, "leads", row, e.message)
            continue
        cleaned.append(
            _Lead(
                row=row,
                lead_id=_text(row, "lead_id"),
                email=_optional(rejects, "leads", row, normalise_email, row["email"]),
                phone=_optional(rejects, "leads", row, normalise_phone, row["phone"]),
                full_name=_text(row, "full_name"),
                program_code=program_code,
                campaign=campaign,
                intake_code=attribute_intake(created, intakes),
                created=created,
                updated=updated,
            )
        )

    # Identity resolution across all lead records (email first, phone fallback).
    resolved = resolve_identities((lead.lead_id, lead.email, lead.phone) for lead in cleaned)
    people = _People()
    by_person: dict[str, list[_Lead]] = defaultdict(list)
    suppressed = 0
    for lead in cleaned:
        if lead.lead_id in resolved.errors:
            err = resolved.errors[lead.lead_id]
            rejects.quarantine(err.reason_code, "leads", lead.row, err.message)
            continue
        lead.identity = resolved.identities[lead.lead_id]
        lead.person_hash = person_hash(lead.identity.key, ctx.hmac_key)
        if lead.person_hash in ctx.suppressed_hashes:
            people.suppressed_leads.add(lead.lead_id)
            suppressed += 1
            continue
        by_person[lead.person_hash].append(lead)

    staged: list[dict] = []
    for hash_, leads in by_person.items():
        # First touch: earliest created (ties: earliest update, then lead_id) - drives attribution.
        first = min(leads, key=lambda x: (x.created, x.updated, x.lead_id))
        # Latest: most recently updated (Task 1.2 query 5) - drives person details.
        latest = max(leads, key=lambda x: (x.updated, x.created, x.lead_id))
        for lead in leads:
            if lead is not first:
                rejects.flag(
                    "DUPLICATE_LEAD",
                    "leads",
                    lead.row,
                    f"repeat lead for a person first seen as {first.lead_id}",
                )
            people.hash_by_lead[lead.lead_id] = hash_
            staged.append(
                {
                    "lead_id": lead.lead_id,
                    "person_hash": hash_,
                    "program_code": lead.program_code,
                    "campaign_name": lead.campaign.campaign_name,
                    "campaign_month": lead.campaign.month,
                    "intake_code": lead.intake_code,
                    "created_date": lead.created,
                    "updated_at": lead.updated,
                    "is_first_touch": lead is first,
                    "is_latest": lead is latest,
                    "_row_num": lead.row["_row_num"],
                }
            )
        identity = first.identity
        assert identity is not None
        if identity.basis == "email":
            people.hash_by_email[identity.key] = hash_
        people.first_lead_date[hash_] = first.created
        phones = [x.phone for x in sorted(leads, key=lambda x: x.updated, reverse=True) if x.phone]
        people.persons[hash_] = {
            "person_hash": hash_,
            "identity_basis": identity.basis,
            "email": identity.key if identity.basis == "email" else None,
            "phone": phones[0] if phones else None,
            "full_name": latest.full_name or None,
            "first_lead_date": first.created,
            "latest_program_code": latest.program_code,
        }

    return staged, [lead.campaign for lead in cleaned], people, suppressed


# =============================================================================
# Applications
# =============================================================================


def clean_applications(
    rows: Sequence[RawRow], intake_codes: set[str], people: _People, ctx: Context, rejects: Rejects
) -> tuple[list[dict], dict[str, str], set[str], int]:
    """Returns (staging.applications rows, application email -> application_id for
    unambiguous emails, suppressed application IDs, number suppressed)."""
    staged: list[dict] = []
    emails: dict[str, list[str]] = defaultdict(list)
    suppressed_ids: set[str] = set()

    for row in _unique_keys(rows, "application_id", "applications", rejects):
        app_id = _text(row, "application_id")
        lead_id = _text(row, "lead_id") or None
        try:
            status = normalise_status(row["status"])
            program_code = ctx.aliases.program(row["program"])
            intake_code = _text(row, "intake")
            if intake_code not in intake_codes:
                raise CleaningError("UNKNOWN_INTAKE", f"intake {intake_code!r} not in intakes.csv")
            applied = _required_date(row["applied_date"], "applied_date")
            decision = parse_date(row["decision_date"])
            if decision is not None and decision > ctx.as_of:
                raise CleaningError("INCONSISTENT_DATES", f"decision_date {decision} is after the as-of date")
            if (status == "applied") != (decision is None):
                raise CleaningError("INCONSISTENT_DATES", f"status {status!r} with decision_date {decision}")
            email = normalise_email(row["email"])
        except CleaningError as e:
            if e.reason_code == "BAD_EMAIL":  # malformed email: identify through the lead instead
                rejects.flag(e.reason_code, "applications", row, e.message)
                email = None
            else:
                rejects.quarantine(e.reason_code, "applications", row, e.message)
                continue

        # Future application date: a typo (all 20 cases have a decision BEFORE it). Keep the
        # application - status and intake are reliable - but do not guess the right date.
        if applied > ctx.as_of:
            rejects.fix("FUTURE_DATE", "applications", row, f"applied_date {applied} is after {ctx.as_of}")
            applied = None
        if applied is not None and decision is not None and decision < applied:
            rejects.quarantine("INCONSISTENT_DATES", "applications", row, "decision_date before applied_date")
            continue

        # Who applied? The linked lead first, then the email.
        if lead_id is not None and lead_id in people.suppressed_leads:
            suppressed_ids.add(app_id)
            continue
        has_matching_lead = lead_id is not None and lead_id in people.hash_by_lead
        if has_matching_lead:
            hash_ = people.hash_by_lead[lead_id]
        elif email is not None:
            hash_ = people.hash_by_email.get(email) or person_hash(email, ctx.hmac_key)
            if hash_ in ctx.suppressed_hashes:
                suppressed_ids.add(app_id)
                continue
            if hash_ not in people.persons:  # applied without any lead: a new person
                people.persons[hash_] = {
                    "person_hash": hash_,
                    "identity_basis": "email",
                    "email": email,
                    "phone": None,
                    "full_name": None,
                    "first_lead_date": None,
                    "latest_program_code": None,
                }
        else:
            rejects.quarantine(
                "MISSING_IDENTITY", "applications", row, "no matching lead and no usable email"
            )
            continue

        first_lead = people.first_lead_date.get(hash_)
        if applied is not None and first_lead is not None and applied < first_lead:
            rejects.flag(
                "NEGATIVE_DURATION", "applications", row, f"applied {applied} before first lead {first_lead}"
            )

        if email is not None:
            emails[email].append(app_id)
        staged.append(
            {
                "application_id": app_id,
                "person_hash": hash_,
                "lead_id": lead_id,
                "has_matching_lead": has_matching_lead,
                "program_code": program_code,
                "intake_code": intake_code,
                "status": status,
                "applied_date": applied,
                "decision_date": decision,
                "_row_num": row["_row_num"],
            }
        )

    unambiguous = {e: ids[0] for e, ids in emails.items() if len(ids) == 1}
    return staged, unambiguous, suppressed_ids, len(suppressed_ids)


# =============================================================================
# Payments
# =============================================================================


def _payment_signature(row: RawRow) -> tuple:
    """What a payment *means*, ignoring cosmetic differences (email case, +tag, currency case)."""
    try:
        email = normalise_email(row["student_email"])
    except CleaningError:
        email = _text(row, "student_email").lower()
    try:
        amount: Any = parse_amount(row["amount"])
    except CleaningError:
        amount = _text(row, "amount")
    return (
        _text(row, "application_id"),
        email,
        amount,
        _text(row, "currency").upper(),
        _text(row, "payment_date"),
        _text(row, "type").lower(),
    )


def _payment_money(row: RawRow, ctx: Context) -> dict[str, str]:
    """KES amount of a payment row, for reject details. Empty if the row cannot be parsed."""
    try:
        amount = parse_amount(row["amount"])
        paid_on = _required_date(row["payment_date"], "payment_date")
        _, kes = ctx.fx.to_kes(Money(amount, normalise_currency(row["currency"])), paid_on)
    except CleaningError:
        return {}
    return {"amount_kes": str(kes), "payment_type": normalise_payment_type(row["type"])}


def clean_payments(
    rows: Sequence[RawRow],
    app_ids: set[str],
    app_by_email: dict[str, str],
    suppressed_apps: set[str],
    ctx: Context,
    rejects: Rejects,
) -> tuple[list[dict], int]:
    # 1. Duplicate transaction IDs: exact copies are merged; differing copies are all held back.
    groups: dict[str, list[RawRow]] = defaultdict(list)
    for row in rows:
        txn = _text(row, "transaction_id")
        if not txn:
            rejects.quarantine("MISSING_KEY", "payments", row, "transaction_id is blank")
        else:
            groups[txn].append(row)

    singles: list[RawRow] = []
    for txn, group in groups.items():
        if len(group) == 1:
            singles.append(group[0])
        elif len({_payment_signature(r) for r in group}) == 1:
            keep, *copies = sorted(group, key=lambda r: r["_row_num"])
            singles.append(keep)
            for copy in copies:
                rejects.merge(
                    "DUPLICATE_TXN",
                    "payments",
                    copy,
                    f"exact copy of row {keep['_row_num']}",
                    _payment_money(copy, ctx),
                )
        else:
            for r in group:
                rejects.quarantine(
                    "CONFLICTING_TXN", "payments", r, f"{txn} has copies with different values"
                )

    # 2. Clean and resolve each remaining payment.
    staged = []
    suppressed = 0
    for row in sorted(singles, key=lambda r: r["_row_num"]):
        try:
            ptype = normalise_payment_type(row["type"])
            currency = normalise_currency(row["currency"])
            amount = parse_amount(row["amount"])
            if amount == 0 or (ptype == "refund") != (amount < 0):
                raise CleaningError("BAD_AMOUNT", f"{ptype} with amount {amount}")
            paid_on = _not_after(
                _required_date(row["payment_date"], "payment_date"), ctx.as_of, "payment_date"
            )
            rate, kes = ctx.fx.to_kes(Money(amount, currency), paid_on)

            app_id = _text(row, "application_id")
            if app_id in suppressed_apps:
                suppressed += 1
                continue
            if app_id not in app_ids:
                email = _optional(rejects, "payments", row, normalise_email, row["student_email"])
                app_id = app_by_email.get(email) if email else None
                if app_id is None:
                    # Kept out of every intake, but its money is reported as "unattributed" (C-2).
                    money = {
                        "amount_kes": str(kes),
                        "payment_type": ptype,
                        "payment_date": paid_on.isoformat(),
                    }
                    rejects.quarantine(
                        "UNKNOWN_STUDENT", "payments", row, "no matching application, lead or email", money
                    )
                    continue
        except CleaningError as e:
            rejects.quarantine(e.reason_code, "payments", row, e.message)
            continue
        staged.append(
            {
                "transaction_id": _text(row, "transaction_id"),
                "application_id": app_id,
                "payment_type": ptype,
                "amount_orig": amount,
                "currency": currency,
                "fx_rate": rate,
                "amount_kes": kes,
                "payment_date": paid_on,
                "_row_num": row["_row_num"],
            }
        )
    return staged, suppressed


# =============================================================================
# Campaign spend
# =============================================================================


def clean_spend(
    rows: Sequence[RawRow], ctx: Context, rejects: Rejects
) -> tuple[list[dict], list[CampaignRef]]:
    staged, refs = [], []
    seen: set[tuple[str, date]] = set()
    for row in rows:
        try:
            ref = parse_sheet_campaign(row["campaign"], row["channel"], ctx.aliases)
            month = parse_month(row["month"])
            if (ref.campaign_name, month) in seen:
                raise CleaningError(
                    "DUPLICATE_KEY", f"{ref.campaign_name} {month:%Y-%m} appears more than once"
                )
            money = parse_spend(row["spend"], row["currency"])
            rate, kes = ctx.fx.to_kes(money, month)
        except CleaningError as e:
            rejects.quarantine(e.reason_code, "campaigns", row, e.message)
            continue
        seen.add((ref.campaign_name, month))
        refs.append(ref)
        staged.append(
            {
                "campaign_name": ref.campaign_name,
                "month": month,
                "spend_orig": money.amount,
                "currency": money.currency,
                "fx_rate": rate,
                "spend_kes": kes,
                "_row_num": row["_row_num"],
            }
        )
    return staged, refs


def campaign_rows(refs: Sequence[CampaignRef]) -> list[dict]:
    """Distinct campaigns seen in leads and in the spend sheet."""
    out: dict[str, dict] = {}
    for ref in refs:
        row = {
            "campaign_name": ref.campaign_name,
            "channel": ref.channel,
            "channel_type": ref.channel_type,
            "program_code": ref.program_code,
        }
        if out.setdefault(ref.campaign_name, row) != row:
            raise ValueError(f"campaign {ref.campaign_name!r} seen with different attributes")
    return list(out.values())


# =============================================================================
# Orchestration
# =============================================================================

SOURCES = ("intakes", "program_fees", "leads", "applications", "payments", "campaigns")


def build_staging(raw: Mapping[str, Sequence[RawRow]], ctx: Context) -> StagingResult:
    rejects = Rejects()
    intakes = clean_intakes(raw["intakes"], ctx, rejects)
    programs = clean_programs(raw["program_fees"], ctx, rejects)
    leads, lead_refs, people, sup_leads = clean_leads(raw["leads"], intakes, ctx, rejects)
    apps, app_by_email, sup_app_ids, sup_apps = clean_applications(
        raw["applications"], {i["intake_code"] for i in intakes}, people, ctx, rejects
    )
    payments, sup_payments = clean_payments(
        raw["payments"], {a["application_id"] for a in apps}, app_by_email, sup_app_ids, ctx, rejects
    )
    spend, sheet_refs = clean_spend(raw["campaigns"], ctx, rejects)

    tables = {
        "intakes": intakes,
        "programs": programs,
        "persons": list(people.persons.values()),
        "campaigns": campaign_rows([*sheet_refs, *lead_refs]),
        "leads": leads,
        "applications": apps,
        "payments": payments,
        "campaign_spend": spend,
    }
    staged_counts = {
        "intakes": len(intakes),
        "program_fees": len(programs),
        "leads": len(leads),
        "applications": len(apps),
        "payments": len(payments),
        "campaigns": len(spend),
    }
    suppressed = {"leads": sup_leads, "applications": sup_apps, "payments": sup_payments}
    return StagingResult(tables, rejects, reconcile(raw, staged_counts, suppressed, rejects))


def reconcile(
    raw: Mapping[str, Sequence[RawRow]], staged: dict[str, int], suppressed: dict[str, int], rejects: Rejects
) -> dict[str, dict[str, int]]:
    """Every raw row must be accounted for exactly once. Raises if not."""
    result = {}
    for source in SOURCES:
        quarantined_rows = rejects.rows_with_action(source, "quarantined")
        merged_rows = rejects.rows_with_action(source, "merged")
        counts = {
            "raw": len(raw[source]),
            "staged": staged[source],
            "merged": len(merged_rows),
            "quarantined": len(quarantined_rows),
            "suppressed": suppressed.get(source, 0),
        }
        accounted = counts["staged"] + counts["merged"] + counts["quarantined"] + counts["suppressed"]
        if accounted != counts["raw"] or merged_rows & quarantined_rows:
            raise ReconciliationError(f"{source}: {counts} do not add up")
        result[source] = counts
    return result


def unique_rejects(rejects: Rejects) -> list[Reject]:
    """One reject per (file version, row, reason) - the key of ops.rejects."""
    seen: set[tuple] = set()
    out = []
    for r in rejects.items:
        key = (r.source, r.file_hash, r.row_num, r.reason_code)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out
