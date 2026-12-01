# Preserve usage history when moving to PostgreSQL

`python -m eaaf.migrate_usage` imports the current SQLite `events` ledger into
an empty PostgreSQL ledger. It preserves IDs, UTC timestamps, application/domain
metadata, decisions, simulated costs, HTTP statuses and token counts. Existing
daily consumption and monthly spending therefore remain visible to the limits.

This is an offline operation. This increment provides the tool and real-database
tests; it does not switch the AWS VM or provision a production database.

## Preconditions

- Use a reviewed Core revision containing the PostgreSQL backend and this tool.
- Provision the target PostgreSQL database and a migration account that can
  create the initial table/index, insert rows, lock the table and restart its
  sequence. Use a separate, restricted runtime role afterwards.
- Drain in-flight requests and stop **all** Gateway writers. This includes
  replicas, background jobs and any service using the same ledger.
- Create a SQLite backup using SQLite's backup API after stopping writers.
  For WAL mode, do not copy the main file alone while a writer is active.
  Preserve the original and the verified backup until cutover is accepted.
- Keep PostgreSQL writers stopped throughout import and verification. The tool
  locks SQLite writes and the destination table while applying, but these locks
  cannot keep a forgotten process from writing again after the tool exits.

The destination must be empty or contain exactly the same imported rows.
Merging independent ledgers is deliberately unsupported. If several replicas
have already accumulated separate SQLite histories, review reconciliation before
using this tool.

## Preview and import

Set `EAAF_MIGRATION_DATABASE_URL` through your secret-management process to the
target PostgreSQL connection URL. This separate variable prevents a preview from
switching the application's backend. For a remote server, require TLS hostname
verification and its CA, e.g. `sslmode=verify-full`.

Run in the Core source directory with its dependencies installed:

```powershell
.\.venv\Scripts\python.exe -m eaaf.migrate_usage --source "C:\secure\usage-backup.sqlite3"
```

Preview is the default. It checks the source schema, metadata types and UTC
timestamps, and checks whether the destination is empty or identical. It does
not initialize a missing PostgreSQL schema or change either ledger. The output
contains only status, event count, aggregate simulated cents and token count.
Protect even these operational summaries according to your audit policy.

After confirming that all writers are stopped:

```powershell
.\.venv\Scripts\python.exe -m eaaf.migrate_usage --source "C:\secure\usage-backup.sqlite3" --apply --confirm-writers-stopped
```

Apply holds a SQLite writer lock and an exclusive PostgreSQL table lock. It
copies rows in one PostgreSQL transaction, compares the complete ordered row
fingerprint and aggregate counts, then transactionally advances the sequence
past the largest imported ID. Checked import/verification failures roll back
the inserted rows. Initial empty schema creation is a separate transaction.
The original SQLite events are not updated or deleted.

An identical retry returns `already_imported` and inserts nothing. If PostgreSQL
has acquired new events or any row differs, the tool refuses the import.
Keep writers stopped and inspect the situation before proceeding.

A connection failure during commit can leave an uncertain outcome. Do not
assume the target is empty: rerun preview against the same source. An exact
match is safe; a different nonempty history requires investigation.

## Cutover and rollback

1. Keep all writers stopped and run preview again. Expect `already_imported`
   for a nonempty imported ledger and the same aggregate counts.
2. Set `EAAF_DATABASE_URL` to the verified PostgreSQL target on every Gateway,
   using the same policies, application identities and keys. Deploy one controlled
   revision/configuration across replicas.
3. Check `/readyz`, audit reports, authentication and policy behavior, then resume
   traffic. Test requests are new events and consume the normal limits.
4. Keep SQLite and its backup for recovery. Once PostgreSQL accepts new traffic,
   these SQLite copies no longer contain the complete history.

Before traffic resumes, rollback consists of restoring the prior configuration
and starting the stopped Gateways on the preserved SQLite ledger. After new
PostgreSQL traffic, reverting to the old file would lose newer accounting and
can reset limits. Stop traffic and reconcile/export those events first; this tool
does not provide reverse migration.

Stale `admitted` events are preserved, including their reserved simulated cost;
the migration does not guess whether their upstream calls completed. Client keys,
provider credentials, conversation history and documents are outside this ledger
and are not part of the import.

## Verification

CI runs the migration tests against real PostgreSQL in isolated random databases:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_postgres_usage.py tests/test_usage_migration.py
```

Set `EAAF_TEST_POSTGRES_URL` to a disposable server account with CREATEDB permission.
Tests cover preview without schema changes, report equality across backends,
preserved limits, ID/sequence continuity, exact retries, nonempty-target refusal,
invalid data/schema rejection and rollback after a simulated verification error.
