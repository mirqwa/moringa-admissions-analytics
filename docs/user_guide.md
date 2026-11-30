# Admissions & Revenue Dashboard: User Guide

The dashboard is refreshed automatically every **Monday at 05:00** (Nairobi time) from the
Salesforce, admissions, finance and marketing extracts. Sign in with the account the data team
gave you. **Revenue** is visible to finance users only.

## Every page

- **Header:** *Data last refreshed* shows when the latest successful update finished and which
  day the data runs to. A green badge means the last update worked. A **red banner** means the
  last update failed: you're seeing the previous week's figures, and the data team has already
  been alerted.
- **Filters** (intake, program, channel, date range) apply to every tab, and *Clear filters*
  resets them. The date range selects intakes by their **start date**. On *Marketing efficiency*
  it selects calendar **months**, because spend is recorded by month, not by intake. The
  **channel** filter (the channel of a person's first contact) applies to the funnel and
  marketing tabs; fees aren't attributed to channels, so the Revenue tab says when it is ignored.
- Every chart has *Show as table* to see its exact numbers. *No data for these filters* means
  the filters exclude everything.
- All money is in **Kenya shillings (KES)**. USD amounts are converted at 1 USD = 129 KES.

## Admissions funnel

| Chart | What it shows |
|---|---|
| How many leads become paying students? | The four stages and the share of each stage that reached the next |
| Which first-touch channel converts best? | Leads who became paying students, as a % of the channel's leads; the table below it gives every step for each channel |
| Is the funnel steady from intake to intake? | Each step's conversion rate per intake. Hollow points and dotted lines mark intakes that started less than 60 days ago (or haven't started): their rates are still rising |
| How long from first contact to applying, and from applying to paying? | Median and 90th-percentile days per program |
| Funnel by intake and program | All counts and step rates in one sortable table |

## Marketing efficiency
- **Cost per lead** and **cost per enrolled student**, for each paid channel.
- **Monthly cost per lead with its 3-month rolling average.** A **hollow dot** marks a month in
  which at least one campaign has no spend recorded, so that month's cost is understated.
- **Unpaid channels** (WhatsApp, referrals, events, organic) bring leads without spend. They have
  no cost, rather than a cost of zero.

## Revenue (finance only)
- **Collected and outstanding fees per intake**, with the share collected above each bar and
  tiles for collected, outstanding, refunds and unattributed payments.
- **Where did every source row and every shilling go?** This reconciliation table runs from the
  rows and money received in the files to the figures on the dashboard.

## How each number is defined

| Metric | Definition |
|---|---|
| **Lead** | A **person**, counted once even if they enquired several times. They are counted in the intake and program of their **first** enquiry. A lead belongs to the first intake starting at least 14 days after the enquiry. |
| **Application** | One application, in the intake written on it. |
| **Admitted** | Applications with status Admitted, Enrolled or Withdrawn: everyone who was offered a place. |
| **Paid** | Applications with at least one payment (refunds don't count). |
| **Enrolled** | Applications with status Enrolled. |
| **Conversion** | Count at a stage ÷ count at the previous stage. Shown as "–" when the previous stage is 0. |
| **Channel** | The channel of the person's **first** contact (first touch). The 240 applicants with no enquiry on record have channel *Unknown*. |
| **Spend** | Campaign spend in KES, by the campaign's channel and the month it was spent. Months missing from the marketing sheet are left missing, not counted as zero. |
| **Cost per lead** | Spend ÷ people whose first contact came through the channel, in the month of that contact. |
| **Cost per enrolled student** | Spend ÷ enrolled applications whose person's first contact was the channel, in the month of that contact. Only months that ended at least 60 days ago count: people who enquired more recently are still enrolling (9 in 10 pay within 60 days of first contact), so including them would make the cost look too high. The chart states the last month it counts. |
| **3-month rolling average** | Spend of the last 3 months ÷ leads (or enrolled) of the same 3 months. It is not an average of three monthly costs, which a month with few leads would distort. |
| **Collected** | Payments minus refunds, for the intake's applications, with duplicate transactions removed. |
| **Expected** | For enrolled students, the program fee in effect on the **intake start date**. Software Engineering costs 210,000 KES from the March 2026 intake and 200,000 KES before it. For withdrawn students, what they kept (so they owe nothing). Other statuses owe nothing. |
| **Outstanding** | Expected minus collected, for each **enrolled** student, never below 0, added up. |
| **Unattributed** | Payments that match no application or student. They count in total cash but belong to no intake. |
| **Days to apply / to pay** | Days from the person's first enquiry to their first application, then from that application to their first payment. A person is shown under the program and intake of their first application. A step not yet reached is left out. A negative duration (a date out of order) is left out and counted; there are none today. |
| **Median / 90th percentile** | Half of people are faster than the median, and 90% are faster than the 90th percentile. |

## When a number looks wrong

1. **Check the header.** A red banner or an old refresh date means the figures are from an
   earlier week.
2. **Check the filters,** and remember that the newest intakes are still filling up. Their
   rates and collections grow every week.
3. **Comparing with a spreadsheet?** The dashboard removes duplicate payments, subtracts
   refunds, and leaves out payments that match no student. A plain sum of the finance export
   is therefore higher: 6.1% for the May 2026 intake. Finance users can see the exact
   breakdown in the reconciliation table.
4. **Still unsure?** Email the data team with a screenshot, the filters you used and the
   refresh time from the header. Each refresh is logged, together with its checks and any
   rows set aside, so the team can trace any figure back to the source files.
