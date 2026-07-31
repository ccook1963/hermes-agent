# NVMS database — extraction and AI refactor

Working area for reverse-engineering the NVMS SQL Server database and planning
an AI-integrated successor.

Nothing here connects to NVMS on its own. The extraction scripts run **on your
side**, against a server this repo has no route to, and produce files you commit
back. Everything downstream works from those files.

## Why extract first

The database *is* the specification. Business rules that were never written down
live inside stored procedures, check constraints, and triggers. Until those are
in a repo and readable, any rewrite is guesswork — so step one is getting the
structure out, not designing the replacement.

## What gets extracted

Structure and code only:

- table, column, index, key, and constraint definitions
- full source of every stored procedure, function, view, and trigger
- the object dependency graph (what calls what)
- execution counts per procedure — separates load-bearing code from dead code
- SQL Agent jobs — scheduled work that lives outside the application
- permissions, synonyms, user-defined types, CLR assemblies

**No application table data is read.** Every statement issued is a `SELECT`
against system catalog views, so the output cannot contain borrower names,
addresses, loan numbers, or property records. Row *counts* are included; rows
are not.

The two exceptions worth a manual skim before you commit: default and check
constraint definitions can embed literal values, and Agent job step commands can
contain connection strings. Grep the output for anything that looks like a
credential before pushing.

## Running it

### Option A — Python driver (recommended)

Produces one file per database object, which makes the result reviewable and
diffable as the migration progresses.

```bash
pip install pyodbc          # or: pip install pymssql

# SQL auth
export NVMS_CONN="DRIVER={ODBC Driver 18 for SQL Server};SERVER=sqlhost;DATABASE=NVMS;UID=readonly_user;PWD=..."

# or Windows auth
export NVMS_SERVER=sqlhost NVMS_DATABASE=NVMS NVMS_TRUSTED=1

python nvms/extract/extract_nvms.py --out nvms/schema
```

Output lands in `nvms/schema/`:

```
nvms/schema/
  INVENTORY.md                     summary: counts, hot procs, dead procs, big tables
  objects/<schema>/procedures/*.sql
  objects/<schema>/functions/*.sql
  objects/<schema>/views/*.sql
  objects/<schema>/triggers/*.sql
  catalog/*.json                   tables, columns, indexes, FKs, dependencies, usage, jobs
```

### Option B — SSMS only

If running Python against the server isn't practical, open
`nvms/extract/ssms_inventory.sql` in SSMS and run it. Save each result grid as
CSV into `nvms/schema/catalog/`.

For procedure source, use SSMS's built-in scripter: right-click the database →
Tasks → Generate Scripts → select all objects → Advanced → *Types of data to
script: Schema only* → *Script one file per object* → save into
`nvms/schema/objects/`.

### Which login to use

A read-only login is sufficient and is what you should use. It needs:

| Grant | Why |
| --- | --- |
| `VIEW DEFINITION` on the database | read procedure and function source |
| `VIEW DATABASE STATE` | read execution counts and index usage |
| `SELECT` on `msdb.dbo.sysjobs*` | read Agent jobs (optional) |

```sql
-- run as an admin, once
CREATE LOGIN nvms_reader WITH PASSWORD = '<...>';
USE NVMS;
CREATE USER nvms_reader FOR LOGIN nvms_reader;
GRANT VIEW DEFINITION TO nvms_reader;
GRANT VIEW DATABASE STATE TO nvms_reader;
```

No write permission. No `db_owner`. The extraction cannot modify anything, and
the login shouldn't be able to either.

### Credentials

Pass them through environment variables only. Don't paste them into chat, don't
commit them, and don't put them in a file inside this repo. If a connection
string reaches a transcript, rotate it.

Prefer a read-only replica over the primary if one exists — the DMV queries are
cheap, but there's no reason to touch production at all.

## After extraction

Commit `nvms/schema/` and the analysis can begin: a functional map of what the
system actually does, which procedures are load-bearing, where the business
rules are buried, and which domains are separable enough to migrate
independently.

`INVENTORY.md` is the thing to read first. Two sections matter most:

- **Modules with no readable definition** — encrypted procedures, or ones the
  extracting login couldn't read. These are blind spots and need resolving
  before the behaviour they encode can be relied on.
- **Procedures with no execution recorded** — cross-check against the server
  uptime figure. A procedure that hasn't run in three months of uptime is a
  retirement candidate; one that hasn't run since a restart an hour ago tells
  you nothing.

## On the rewrite itself

A single-cutover rewrite of an operational system is not the plan. Correctness
can't be verified against undocumented rules, and the failure mode is silent —
reports that quietly disagree, integrations that break on a column semantic
nobody documented.

The sequence that works:

1. **Extract and document** — this directory. Low risk, high value, and a
   prerequisite for everything after it.
2. **AI layer alongside the system of record** — reads from a replica, writes
   nothing back initially. Embeddings and semantic search over orders, notes,
   and inspection reports; document extraction; auto-classification; exception
   routing. Ships value without touching NVMS.
3. **Strangler migration** — move one domain at a time, running old and new in
   parallel with output diffing until the legacy core is empty.

Step 2 is where the AI functions currently running outside NVMS come back
in-house. Designing that layer needs the inventory first — where the embeddings
attach, what the extraction pipeline reads, and which writes are safe all depend
on the actual schema.
