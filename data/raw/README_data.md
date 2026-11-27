# Moringa Data Engineer Assessment: data notes

All records are synthetic. Names and emails are fictional, and all email domains are reserved `.example` domains.

## Files

The first four files are the source extracts. The last two are small reference tables.

| File | Source system | Rows | Grain |
| --- | --- | --- | --- |
| leads.csv | Salesforce export | 20,000 | One row per lead record |
| applications.csv | Admissions tool | 6,000 | One row per application |
| payments.csv | Finance export | about 9,000 | One row per transaction line |
| campaigns.csv | Marketing sheet | about 285 | One row per campaign per month |
| program_fees.csv | Finance reference | 5 | Fee in KES per program, with effective date |
| intakes.csv | Admissions reference | 7 | Intake code and start date |

## Conventions

- Currency: report in KES. The suggested reference rate is **1 USD = 129 KES**. You may use a different approach if you document and justify it.
- Dates: where a date is not in ISO format (YYYY-MM-DD), the day comes before the month. A format like `MM-DD-YYYY` only appears where the day is greater than 12.
- Intake attribution: a lead belongs to the first intake whose `start_date` is at least 14 days after its `created_date`. Applications carry their own `intake` value.
- Application statuses: `Applied` = awaiting a decision; `Admitted` = offered a place, no payment yet; `Enrolled` = admitted and has paid; `Rejected`; `Withdrawn` = admitted, then withdrew (a refund may exist).
- Payment `type` is `payment` or `refund`. A refund is stored as a negative amount.
- The program was renamed on 2026-03-01 (see `program_fees.csv`). Treat the two names as one program lineage for funnel reporting and say how you did it.
- Campaign names in `leads.csv` come from Salesforce and are not written the same way as in `campaigns.csv`. Matching them is part of the task.
- Today's date for the exercise is 2026-11-20.

You will find problems in the data. Decide how to handle each one, document your rules, and do not drop rows silently.
