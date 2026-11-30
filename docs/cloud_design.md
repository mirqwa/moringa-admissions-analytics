# Moving the stack to GCP

The same containers and SQL go onto managed services, with no rewrite. Region:
**africa-south1** (Johannesburg). Data leaves Kenya, so the Data Protection Act's
cross-border safeguards (s.48) must be documented first.

| Need | Service | ~USD/month |
|---|---|---:|
| Storage | **Cloud Storage**: a versioned bucket where the weekly extracts land, with a 24-month lifecycle rule | 1 |
| Warehouse | **Cloud SQL for PostgreSQL 16**: 2 vCPU / 8 GB, 50 GB SSD, backups and point-in-time recovery. The DDL, roles, materialised views and `pii` functions move unchanged | 110 |
| Orchestration | **Cloud Run job** (`moringa-flow run`) started by **Cloud Scheduler** on Mondays at 05:00 EAT. Prefect's task retries still run inside the job; failures alert to Slack and Cloud Monitoring | 1 |
| Hosting | **Cloud Run** dashboard service (1 minimum instance) behind **Identity-Aware Proxy**, which gives Google sign-in through the `authenticate()` hook | 40 |
| Secrets, images, logs | **Secret Manager** (HMAC key, passwords), **Artifact Registry**, **Cloud Logging** (the JSON logs are searchable by `run_id`) | 5 |

**Rough total: USD 150–160 a month** (about KES 20,000) for a small team, mostly Cloud SQL.
High availability would double the database cost, which isn't needed for a weekly batch.

**Not moving yet:**
- **BigQuery:** 1M rows fit PostgreSQL comfortably. Moving would mean rewriting the roles,
  the PII functions and the upserts for no gain. Revisit near 100M rows.
- **Cloud Composer (managed Airflow):** about USD 300+ a month for one weekly job.
- **Looker:** the Dash app already answers the four questions.
- **The Prefect server:** Cloud Scheduler and Cloud Run's run history replace it.
