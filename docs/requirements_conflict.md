# Requirements conflict: the 6% revenue gap and the retention chart

**What to do first.** The revenue gap comes first, because leadership won't use a dashboard
whose money figures Finance disputes. It's also small: a few hours to explain, against days to
build a new chart.

**Investigating the gap.** I'd ask for her spreadsheet and rebuild her figure from
`payments.csv`. Summing every May 2026 payment as received gives **KES 114.14M**. The dashboard
shows **KES 107.15M**, which is 6.1% lower. The whole difference has two causes:
- **KES 3.83M** in transactions recorded twice in the finance export (same ID, same amount);
- **KES 3.16M** in refunds, which reduce revenue.

That leaves no unexplained shilling, so the dashboard isn't wrong. If her total still differs,
the reconciliation table shows exactly where.

**What I'd tell Finance, today:** "Here is your figure, rebuilt line by line. These duplicate
transaction IDs and refunds are the difference." If Finance prefers another rule, such as
reporting refunds separately, that is a definition choice we agree in writing. It changes in
one place and in the user guide, and isn't a quick fix to the number.

**What I'd tell the Admissions Director:** "Yes, but let's agree what 'retention' means first.
We hold enrolment and withdrawal status, not attendance." A first version, enrolled versus
withdrawn by intake, is realistic by Friday because the gap work is quick. Richer retention
needs progression data we don't receive yet.

Both stakeholders get the plan in writing, so the trade-off is visible rather than decided
quietly.
