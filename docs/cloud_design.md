# Moving the stack to GCP

The same containers and SQL go onto managed services, with no rewrite. Region:
**africa-south1** (Johannesburg). Data leaves Kenya, so the Data Protection Act's
cross-border safeguards (s.48) must be documented first.

| Need | Service | ~USD/month |
|---|---|---:|
| Storage | **Cloud Storage**: a versioned bucket where the weekly extracts land, with a 24-month lifecycle rule | 1 |
| Warehouse | **Cloud SQL for PostgreSQL 16**: 2 vCPU / 8 GB, 50 GB SSD, backups and point-in-time recovery; every restore re-applies the erasure register, as the local backups do. The DDL, roles, materialised views and `pii` functions move unchanged | 110 |
| Orchestration | **Cloud Composer 3** (managed Airflow, small): the same DAG, unchanged; failures alert to Slack and Cloud Monitoring | 350 |
| Hosting | **Cloud Run** dashboard service (1 minimum instance) behind **Identity-Aware Proxy**, which gives Google sign-in through the `authenticate()` hook | 40 |
| Secrets, images, logs | **Secret Manager** (HMAC key, passwords), **Artifact Registry**, **Cloud Logging** (the JSON logs are searchable by `run_id`) | 5 |

**Rough total: USD 500 a month** (about KES 65,000), mostly Composer and Cloud SQL. **To save
USD 350:** Cloud Scheduler and Workflows run the same `start`/`step`/`finish` commands as Cloud
Run jobs, with the same exit codes, but without Airflow's UI. Database high availability isn't
needed for a weekly batch.

**Not moving yet:**
- **BigQuery:** 1M rows fit PostgreSQL comfortably. Moving would mean rewriting the roles,
  the PII functions and the upserts for no gain. Revisit near 100M rows.
- **Looker:** the Dash app already answers the four questions.
