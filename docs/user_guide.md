# Admissions & Revenue Dashboard: User Guide

Updated automatically every **Monday at 05:00** (Nairobi time). **Revenue** is for finance
users only. All money is in **KES** (1 USD = 129 KES).

**On every page.** The header shows when the data was last refreshed. A **red banner** means the
last update failed: you're seeing the previous week's figures, and the data team has been
alerted. The filters apply to every tab. The date range selects intakes by **start date**, and
on *Marketing efficiency* it selects spend **months**. The channel filter doesn't apply to
Revenue, because fees aren't attributed to channels. *Show as table* gives each chart's numbers.

**The tabs.**
- **Admissions funnel:** the four stages and each step's conversion; paying students as a share
  of each program's and each channel's leads; each channel's rate at every step (darker cells:
  more people move on); conversion per intake (hollow points: intakes under 60 days old, whose
  rates are still rising); days to apply and to pay, by program; and how many days people take
  from first contact to first payment.
- **Marketing efficiency:** cost per lead and per enrolled student for each paid channel; the
  monthly cost per lead with its 3-month rolling average (hollow dot: a campaign has no spend
  recorded that month, so its cost is understated); each channel's share of spend next to its
  share of enrolled students. Unpaid channels have no cost, not zero.
- **Revenue:** collected and outstanding fees per intake; payments and refunds by month; a table
  tracing every source row and shilling to the figures shown.

**How each number is defined**

| Metric | Definition |
|---|---|
| **Lead** | A **person**, counted once, in the intake and program of their **first** enquiry: the first intake starting at least 14 days after it. |
| **Application** | One application, in the intake written on it. |
| **Admitted** | Applications with status Admitted, Enrolled or Withdrawn: everyone offered a place. |
| **Paid** | Applications with at least one payment (refunds don't count). |
| **Enrolled** | Applications with status Enrolled. |
| **Conversion** | Count at a stage ÷ count at the previous stage ("–" when that is 0). |
| **Channel** | The channel of the person's **first** contact. Applicants with no enquiry: *Unknown*. |
| **Cost per lead** | Campaign spend (by the campaign's channel and the month spent) ÷ people whose first contact came through the channel, in the month of that contact. Months missing from the marketing sheet stay missing, not zero. |
| **Cost per enrolled student** | Spend ÷ enrolled applications whose person's first contact was the channel, in the month of that contact, counting only months that ended at least 60 days ago (9 in 10 pay within 60 days, so newer months would look too expensive). |
| **3-month rolling average** | 3 months' spend ÷ 3 months' leads (or enrolled), not an average of three monthly costs. |
| **Collected** | Payments minus refunds, for the intake's applications, duplicate transactions removed. |
| **Expected** | Enrolled: the program fee on the **intake start date** (Software Engineering 210,000 from the March 2026 intake, 200,000 before). Withdrawn: what they kept. Others: nothing. |
| **Outstanding** | Expected minus collected per **enrolled** student, never below 0, added up. |
| **Unattributed** | Payments matching no application or student: in total cash, but in no intake. |
| **Days to apply / to pay** | First enquiry → first application → its first payment, under the program and intake of the first application. Steps not reached, and negative durations (none today), are left out. |
| **Median / 90th percentile** | Half of people are faster than the median; 90% are faster than the 90th percentile. |

**When a number looks wrong**
1. **Check the header:** a red banner or an old date means last week's figures.
2. **Check the filters,** and remember that the newest intakes are still filling up.
3. **Comparing with a spreadsheet?** The dashboard removes duplicate payments, subtracts refunds
   and leaves out unmatched payments, so a plain sum of the finance export is higher (6.1% for
   May 2026). The Revenue tab's reconciliation table shows the breakdown.
4. **Still unsure?** Email the data team a screenshot, your filters and the refresh time. Every
   refresh is logged with its checks, so any figure can be traced to the source files.
