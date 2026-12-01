# From the demo to a replicated Core

The next platform milestone is a shared EAAF Core running on Kubernetes,
consumed by independently deployed Work, DevOps and Ops clients. Terraform
will provision AWS EKS infrastructure; Helm will deliver application workloads.
The current Docker Compose / SQLite demo remains supported.

## First increment: shared usage and audit

```mermaid
flowchart LR
  Clients["Work · DevOps · Ops"] --> Entry["API entry point"]
  Entry --> A["Gateway replica A"]
  Entry --> B["Gateway replica B"]
  A --> DB[("Shared PostgreSQL\nquotas · budgets · audit")]
  B --> DB
  A --> Router["LiteLLM"]
  B --> Router
  Router --> Providers["Mock · OpenAI · Claude"]
```

This increment adds the PostgreSQL ledger and replica-safety tests. It does
not create Kubernetes infrastructure or establish production readiness.

- Without `EAAF_DATABASE_URL`, Core uses `EAAF_USAGE_DB` and SQLite as before.
- Set `EAAF_DATABASE_URL` to a PostgreSQL connection URL to use the shared ledger.
  Keep the full URL in a secret, never in Git. For a remote database use TLS
  verification, for example `sslmode=verify-full` and an appropriate CA file.
- Every replica must use the same database, application identities, keys and
  policy configuration. Limits are keyed by application name and UTC periods.
- Reservations acquire a PostgreSQL transaction advisory lock for the application
  before reading consumption and inserting the audit event. The transaction runs
  at READ COMMITTED, so a waiter sees the preceding reservation's commit.
- A reservation, including one whose upstream later fails, keeps its simulated
  cost, matching the SQLite demo. Audit includes metadata, not message content.
- Database errors return HTTP 503; no provider request is admitted when its
  reservation cannot be recorded. Connection/lock/statement waits are bounded.
- `/healthz` is process liveness. `/readyz` checks ledger availability and returns
  503 if storage is unavailable. Use them separately in future Kubernetes probes.

PostgreSQL schema initialization is serialized across workers. The initial
schema uses the same UTC text format and report fields as SQLite. This is an
initial schema, not a versioned migration system. Before broader production use,
introduce controlled schema migrations and a dedicated runtime database role.

## Local use

Set a randomly generated, URL-safe `EAAF_POSTGRES_PASSWORD` in the ignored `.env`
alongside the normal demo keys, then run:

```powershell
docker compose -f compose.yaml -f compose.postgres.yaml up --build --wait
```

PostgreSQL is on the backend network with no published port. Its data is in the
`postgres-usage` volume. The existing SQLite volume is retained but is not read
by this profile. `EAAF_POSTGRES_PASSWORD` must contain only URL-safe characters
(letters, digits, `_`, `-`) because the local override embeds it in a URL.

This profile starts one Gateway and validates configuration compatibility. It
does not add load balancing or change the demo's fixed published Gateway port.
Multi-process integration tests exercise shared admission limits separately.

## Verification

The CI `postgres` job runs against a real PostgreSQL server. Tests create and
drop separate random databases, requiring a test account with CREATEDB permission.
Never supply the production runtime account for this test variable.

```powershell
$env:EAAF_TEST_POSTGRES_URL = "postgresql://TEST_USER:TEST_PASSWORD@127.0.0.1:5432/postgres"
.\.venv\Scripts\python.exe -m pytest -q tests/test_postgres_usage.py
Remove-Item Env:EAAF_TEST_POSTGRES_URL
```

Coverage includes four concurrent processes, quota and budget boundaries,
shared committed audit/token counts, UTC rollovers, simultaneous startup,
two Gateway instances sharing audit, and unavailable storage refusing admission.
This demonstrates correctness under concurrent reservations, not a load benchmark.

## Remaining increments

1. Use the [offline history migration procedure](usage-migration.md), with preview,
   verified transactional import and rollback before resuming traffic. The tool
   and tests are available; applying the migration to the AWS environment remains
   a separate operation. Starting with an empty ledger resets visible consumption.
2. Deploy the independent [Core Helm chart](helm-deployment.md) and Work chart
   using existing secrets, dependency probes, requests/limits and explicit image
   versions. The local disposable rehearsal validates their integration; cloud
   image delivery, secret synchronization and platform security are later work.
3. Provision EKS, managed PostgreSQL, networking and workload identities through
   Terraform. Keep account-specific deployment configuration private.
4. Validate ingress/TLS, multiple replicas, rolling updates, graceful shutdown,
   database backup/restore and observability. Address connection pooling and
   retention as throughput grows; this increment opens short-lived connections.
5. Run measured load and failure tests before enabling autoscaling. Resume the
   Dev/Ops client increments against the shared Core.

The existing AWS VM deployment continues to use SQLite until an explicit
migration is reviewed and executed. No AWS resources are changed by this increment.

References: [PostgreSQL advisory locks](https://www.postgresql.org/docs/17/explicit-locking.html#ADVISORY-LOCKS),
[Psycopg transactions](https://www.psycopg.org/psycopg3/docs/basic/transactions.html).
