# Governance and privacy

Everything below is built and tested unless it is marked *proposed*.

## 1. Kenya Data Protection Act 2019 and ODPC principles

The leads, applications and payments include names, emails and phone numbers: personal data
under the Act. Moringa is the data controller and must be registered with the Office of the
Data Protection Commissioner (ODPC, s.18). The principles in s.25 shape the design:

| Principle | In this design |
|---|---|
| **Data minimisation** | Contact details are stored in **one** table, `pii.person_contact`. The warehouse, the marts, the dashboard and the logs hold no names, emails or phones, only a pseudonymous `person_key`. The dashboard shows aggregates only. |
| **Purpose limitation** | Contact data is used for one purpose: recognising the same person across the four systems. Analysts get the funnel, marketing and revenue figures without it (section 2). |
| **Storage limitation / retention** (s.39) | *Built* (`retention` in `config/pipeline.yaml`, applied after every successful run): a raw file version is removed 24 months after it stopped being current (the newest full export is always kept); rejects after 12 months (the latest run's stay). *Proposed:* run logs kept 12 months; contact details deleted 24 months after a person's last activity unless they enrolled. Erasure on request is built (section 5). |
| **Access control / confidentiality** | Database roles with grants per table (`bi_viewer`, `bi_finance`, `pii_admin`); secrets only in environment variables; every re-identification is logged. |
| **Accuracy** | The cleaning rules normalise and validate; nothing is guessed, and doubtful rows are quarantined with a reason code. |
| **Data protection by design** (s.41) | Pseudonymisation happens in the transform, before anything reaches the warehouse. |

Also: data-subject rights (s.26, s.40) are handled in section 5. *Proposed:* a data protection
impact assessment (DPIA, s.31) before adding more personal fields, and a breach runbook that
notifies the ODPC within 72 hours (s.43).

## 2. Pseudonymising contact details for analysts

**Technique: keyed-hash pseudonymisation with HMAC-SHA256.** The transform normalises each
email (or, without one, the phone), then computes `HMAC-SHA256(PII_HMAC_KEY, identity)`. The key
lives only in the pipeline's environment, never in the database or in Git. The 64-character
result, `person_hash`, identifies the person in `dw.dim_person`. Facts carry the integer
`person_key`.

**Why not a plain hash:** a plain or unsalted hash can be reversed by hashing a list of likely
emails, and a fixed salt stored next to the data doesn't stop that. An HMAC can't be recomputed
without the secret key. Unlike random tokens, it is **deterministic**: the same email always
gives the same hash, so de-duplication and joins across leads, applications and payments work
exactly as they would on the email itself.

**Trade-offs:**
- Only values that normalise identically match, so normalisation must happen first. The
  pipeline lower-cases emails, removes `+tags` and puts phones in +254 form.
- Typos (`jane.doe@gmal.com`) can't be fuzzy-matched on a hash.
- Rotating the key means re-hashing everyone.
- The hash is still personal data (pseudonymous, not anonymous), so the warehouse remains in
  scope of the Act.

**Analysts never touch the `pii` schema.** Re-identification goes through one function that
logs who, when and why *before* it returns anything:

```sql
-- An analyst (role bi_viewer): May 2026 funnel by channel, no personal data involved.
SELECT channel, sum(leads) AS leads, sum(applications) AS applications, sum(paid) AS paid
FROM mart.mart_funnel WHERE intake_code = '2026-05' GROUP BY channel ORDER BY leads DESC;

SELECT email FROM pii.person_contact;           -- ERROR: permission denied for schema pii

-- An authorised person (role pii_admin) re-identifies ONE person, with a reason (≥ 10 characters):
SELECT * FROM pii.reidentify(4182, 'Applicant asked for a call back, ticket ADM-311');
SELECT accessed_at, accessed_by, person_key, reason FROM ops.pii_access_log;   -- the audit trail
```

`pii.reidentify()` is a `SECURITY DEFINER` function. Callers need only EXECUTE on it, which is
granted to `pii_admin` alone, and never read access to the table. These rules are tested in
`tests/integration/test_schema.py`.

## 3. Who sees finance data, and how it is enforced

**Finance and admins** see payments, revenue and the money reconciliation. Admissions and
marketing users (`viewer`) see the funnel and marketing views, which hold no money per student.

It is enforced twice, so one mistake is not enough to leak anything:
- **Database:** only `bi_finance` can read `dw.fact_payment`, `mart.mart_revenue` and
  `mart.mart_reconciliation`. Every dashboard query runs under the signed-in user's role
  (`SET LOCAL ROLE`), so even a bug in the app gets *permission denied* from PostgreSQL for a
  viewer. The dashboard's own login, `bi_web`, has **no privileges of its own**, and neither it
  nor the pipeline's login is a superuser: a compromised dashboard reads what a viewer or
  finance user can, nothing more ([data model: who connects as what](data_model.md)).
- **App:** Flask-Login gives each user a role. Viewers don't get the Revenue tab, and any
  request for a revenue chart is refused with 403 on the server. Hiding the tab is not the
  protection.

Both layers are tested in `tests/integration/test_webapp.py`. For SSO, the login view is the
single hook (`webapp/auth.py: authenticate()`): an OIDC provider's groups map to the same three
roles.

## 4. A data-quality incident that has reached leadership dashboards

**Detect.**
- 21 automated checks run on every load: reconciliation, integrity, accepted values,
  freshness, reject rates and sanity checks. A critical failure stops the data from being
  published, and an alert goes to Slack.
- The reconciliation table shows where every row and shilling went.
- Users report problems as the dashboard footer tells them to.
- An incident means something got past all of that, so it is most likely found by a person.

**First three actions:**
1. **Contain:**
   - within the hour, tell the people who use the affected view which figures are wrong and
     since when;
   - if the error is serious, republish the last good week by re-running the pipeline on the
     previous file versions, which the raw layer keeps, or by restoring the pre-run snapshot.
2. **Find the cause and the extent:**
   - find the run from the refresh time shown in the header (`ops.pipeline_run`), then read
     `ops.step_log`, `ops.dq_result` and `ops.rejects` for that run;
   - compare with the source file;
   - list the views, intakes and dates affected.
3. **Fix and confirm:**
   - correct the rule or the data and re-run; the pipeline is idempotent, so a re-run is safe;
   - send the corrected figures, with one paragraph saying what happened, to the same people.

**Stop it recurring:**
- Turn the failure into a check, critical if it would mislead, and a test fixture that
  reproduces it, so the same error can't be published again.
- Write a short incident note.
- Review whether a warning should have been critical.

## 5. Right to erasure (about 200 words)

**Where to search.**
- Normalise the email and phone in the request exactly as the pipeline does: case, `+tags`,
  any phone format.
- Look up every matching `person_key` in `pii.person_contact`. Rows with no email are linked
  through the phone, `lead_id` or `application_id`.
- That finds the person in raw, staging, the warehouse and the rejects. Logs and the dashboard
  cache hold no personal data.
- Forward the request to the owners of the source systems: Salesforce, the admissions tool and
  Finance.

**Delete, anonymise, keep.**
- **Delete:** contact details, raw and staging rows, quarantined copies, and lead records.
- **Anonymise:** applications and payments stay, because Finance must keep payment records
  for five years (Tax Procedures Act 2015, s.23). Their person row loses its hash and details,
  so nothing links them to the individual.

**Avoid reloading.** Only the person's HMAC is added to `ops.erasure_suppression`. The
transform drops matching rows on every future run. Backups are kept 14 days, and every
restore automatically re-applies the erasure register (tested in CI).

**Prove it.** The erasure record holds the request reference, timestamps and the row counts
per table, with no personal data. Before committing, the function checks that nothing
matching the person remains. Anyone holding the requester's email can recompute its HMAC and
confirm it is suppressed and found nowhere else.

### Runbook

```sql
-- 1. Find (pii_admin). Normalisation is the pipeline's own, in SQL:
SELECT person_key FROM pii.person_contact
WHERE email = pii.normalise_email('Jane.Doe+apply@Mail.example')
   OR phone = pii.normalise_phone('0712 345 678');

-- 2. Erase each person_key found (one transaction; logged; refuses a second time):
SELECT pii.erase_person(4182, 'REQ-2026-001');
-- returns the evidence, e.g. {"raw.leads": 2, "raw.applications": 1, "raw.payments": 3, "ops.rejects": 0,
--  "pii.person_contact": 1, "dw.fact_lead": 2,
--  "dw.fact_application anonymised": 1, "dw.fact_payment anonymised": 3}
```

3. Run the pipeline (`docker compose run --rm pipeline`). This refreshes the marts, so the
   dashboard cache, which is keyed by run, no longer serves the old figures.
4. Reply to the requester with the date and the request reference.

`tests/integration/test_erasure.py` erases a real person from the source data and checks:
- nothing matching them is left in any layer;
- the next run passes every check and doesn't bring them back;
- the funnel has one person fewer and revenue is unchanged.

**Limit:** if a source system still sends the person, the raw layer stores the new file as
received. The transform then drops their rows, so they never reach the warehouse or the
dashboard. Applying the suppression list at extract time is the next step.
