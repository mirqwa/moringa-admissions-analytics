"""Decide which records belong to the same person (design section 6.2).

Ground rule from the brief: a person is identified by normalised email, then by
normalised phone as a fallback.

- A record with an email belongs to that email's person.
- A record without an email joins the person whose records carry the same
  phone, if exactly one email is known for that phone. In the data every
  email has one phone and every phone one email, so this merges the 62
  email-less leads with their emailed records safely.
- If a phone is shared by several emails (e.g. a family phone), the email-less
  record is NOT merged into any of them: it becomes its own phone-based person.
  Merging would be a guess.
- A record with neither is quarantined (MISSING_IDENTITY).

Different emails are never merged, even if they share a phone.
"""

from __future__ import annotations

import hashlib
import hmac
from collections import defaultdict
from collections.abc import Hashable, Iterable
from dataclasses import dataclass, field

from pipeline.transform.errors import CleaningError


@dataclass(frozen=True)
class Identity:
    key: str  # 'name@domain' or 'phone:+2547...'
    basis: str  # 'email' | 'phone'


@dataclass
class IdentityResult:
    identities: dict[Hashable, Identity] = field(default_factory=dict)
    errors: dict[Hashable, CleaningError] = field(default_factory=dict)


def resolve_identities(records: Iterable[tuple[Hashable, str | None, str | None]]) -> IdentityResult:
    """`records` are (record_id, normalised_email, normalised_phone)."""
    records = list(records)

    emails_by_phone: dict[str, set[str]] = defaultdict(set)
    for _, email, phone in records:
        if email and phone:
            emails_by_phone[phone].add(email)

    result = IdentityResult()
    for record_id, email, phone in records:
        if email:
            result.identities[record_id] = Identity(email, "email")
        elif phone:
            known = emails_by_phone.get(phone, set())
            if len(known) == 1:
                result.identities[record_id] = Identity(next(iter(known)), "email")
            else:
                result.identities[record_id] = Identity(f"phone:{phone}", "phone")
        else:
            result.errors[record_id] = CleaningError("MISSING_IDENTITY", "no usable email or phone")
    return result


def person_hash(identity_key: str, secret: str | bytes) -> str:
    """HMAC-SHA256 of the identity key, as 64 hex characters (design decision 12.1).

    Deterministic (same person -> same hash, so joins and de-duplication work),
    but not reversible without the secret, unlike a plain hash, which can be
    reversed by hashing a list of candidate emails.
    """
    key = secret.encode() if isinstance(secret, str) else secret
    if not key:
        raise ValueError("PII_HMAC_KEY must not be empty")
    return hmac.new(key, identity_key.encode("utf-8"), hashlib.sha256).hexdigest()
