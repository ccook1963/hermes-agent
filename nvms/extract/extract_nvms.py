#!/usr/bin/env python3
"""Extract the full structure of a SQL Server database into reviewable, diffable files.

Read-only: every statement issued is a SELECT against system catalog views. The
script never reads application table data, so the output contains schema and code
only -- no borrower names, addresses, or property records.

Usage:
    export NVMS_CONN="DRIVER={ODBC Driver 18 for SQL Server};SERVER=host;DATABASE=NVMS;UID=user;PWD=..."
    python extract_nvms.py --out ../schema

    # or, with discrete settings and Windows auth
    export NVMS_SERVER=sqlhost NVMS_DATABASE=NVMS NVMS_TRUSTED=1
    python extract_nvms.py --out ../schema

Requires either pyodbc (preferred) or pymssql.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

# --------------------------------------------------------------------------
# Catalog queries. All read-only.
# --------------------------------------------------------------------------

Q_MODULES = """
SELECT  s.name        AS schema_name,
        o.name        AS object_name,
        o.type        AS object_type,
        o.type_desc   AS object_type_desc,
        o.create_date,
        o.modify_date,
        m.definition,
        CAST(CASE WHEN m.definition IS NULL THEN 1 ELSE 0 END AS int) AS is_encrypted
FROM    sys.objects o
JOIN    sys.schemas s ON s.schema_id = o.schema_id
LEFT JOIN sys.sql_modules m ON m.object_id = o.object_id
WHERE   o.type IN ('P','FN','IF','TF','FS','FT','V','TR')
  AND   o.is_ms_shipped = 0
ORDER BY s.name, o.name
"""

Q_TABLES = """
SELECT  s.name AS schema_name,
        t.name AS table_name,
        t.create_date,
        t.modify_date,
        ISNULL(ps.row_count, 0) AS row_count
FROM    sys.tables t
JOIN    sys.schemas s ON s.schema_id = t.schema_id
LEFT JOIN (
        SELECT object_id, SUM(row_count) AS row_count
        FROM   sys.dm_db_partition_stats
        WHERE  index_id IN (0, 1)
        GROUP BY object_id
) ps ON ps.object_id = t.object_id
WHERE   t.is_ms_shipped = 0
ORDER BY s.name, t.name
"""

Q_COLUMNS = """
SELECT  s.name  AS schema_name,
        t.name  AS table_name,
        c.column_id,
        c.name  AS column_name,
        ty.name AS data_type,
        c.max_length,
        c.precision,
        c.scale,
        c.is_nullable,
        c.is_identity,
        c.is_computed,
        cc.definition AS computed_definition,
        dc.definition AS default_definition,
        ep.value      AS description
FROM    sys.columns c
JOIN    sys.tables  t  ON t.object_id = c.object_id
JOIN    sys.schemas s  ON s.schema_id = t.schema_id
JOIN    sys.types   ty ON ty.user_type_id = c.user_type_id
LEFT JOIN sys.computed_columns  cc ON cc.object_id = c.object_id AND cc.column_id = c.column_id
LEFT JOIN sys.default_constraints dc ON dc.parent_object_id = c.object_id
                                    AND dc.parent_column_id = c.column_id
LEFT JOIN sys.extended_properties ep ON ep.major_id = c.object_id
                                    AND ep.minor_id = c.column_id
                                    AND ep.name = 'MS_Description'
WHERE   t.is_ms_shipped = 0
ORDER BY s.name, t.name, c.column_id
"""

Q_INDEXES = """
SELECT  s.name AS schema_name,
        t.name AS table_name,
        i.name AS index_name,
        i.type_desc,
        i.is_unique,
        i.is_primary_key,
        i.has_filter,
        i.filter_definition,
        STUFF((
            SELECT ', ' + c2.name + CASE WHEN ic2.is_descending_key = 1 THEN ' DESC' ELSE '' END
            FROM   sys.index_columns ic2
            JOIN   sys.columns c2 ON c2.object_id = ic2.object_id AND c2.column_id = ic2.column_id
            WHERE  ic2.object_id = i.object_id AND ic2.index_id = i.index_id
              AND  ic2.is_included_column = 0
            ORDER BY ic2.key_ordinal
            FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 2, '') AS key_columns,
        STUFF((
            SELECT ', ' + c3.name
            FROM   sys.index_columns ic3
            JOIN   sys.columns c3 ON c3.object_id = ic3.object_id AND c3.column_id = ic3.column_id
            WHERE  ic3.object_id = i.object_id AND ic3.index_id = i.index_id
              AND  ic3.is_included_column = 1
            ORDER BY ic3.index_column_id
            FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 2, '') AS included_columns
FROM    sys.indexes i
JOIN    sys.tables  t ON t.object_id = i.object_id
JOIN    sys.schemas s ON s.schema_id = t.schema_id
WHERE   i.type > 0 AND t.is_ms_shipped = 0
ORDER BY s.name, t.name, i.name
"""

Q_FOREIGN_KEYS = """
SELECT  fk.name AS fk_name,
        ps.name AS parent_schema,
        pt.name AS parent_table,
        rs.name AS referenced_schema,
        rt.name AS referenced_table,
        fk.delete_referential_action_desc,
        fk.update_referential_action_desc,
        fk.is_disabled,
        STUFF((
            SELECT ', ' + pc.name
            FROM   sys.foreign_key_columns fkc
            JOIN   sys.columns pc ON pc.object_id = fkc.parent_object_id
                                 AND pc.column_id = fkc.parent_column_id
            WHERE  fkc.constraint_object_id = fk.object_id
            ORDER BY fkc.constraint_column_id
            FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 2, '') AS parent_columns,
        STUFF((
            SELECT ', ' + rc.name
            FROM   sys.foreign_key_columns fkc
            JOIN   sys.columns rc ON rc.object_id = fkc.referenced_object_id
                                 AND rc.column_id = fkc.referenced_column_id
            WHERE  fkc.constraint_object_id = fk.object_id
            ORDER BY fkc.constraint_column_id
            FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 2, '') AS referenced_columns
FROM    sys.foreign_keys fk
JOIN    sys.tables  pt ON pt.object_id = fk.parent_object_id
JOIN    sys.schemas ps ON ps.schema_id = pt.schema_id
JOIN    sys.tables  rt ON rt.object_id = fk.referenced_object_id
JOIN    sys.schemas rs ON rs.schema_id = rt.schema_id
ORDER BY ps.name, pt.name, fk.name
"""

Q_CHECK_CONSTRAINTS = """
SELECT  s.name  AS schema_name,
        t.name  AS table_name,
        cc.name AS constraint_name,
        cc.definition,
        cc.is_disabled
FROM    sys.check_constraints cc
JOIN    sys.tables  t ON t.object_id = cc.parent_object_id
JOIN    sys.schemas s ON s.schema_id = t.schema_id
ORDER BY s.name, t.name, cc.name
"""

Q_DEPENDENCIES = """
SELECT  s.name  AS referencing_schema,
        o.name  AS referencing_object,
        o.type_desc AS referencing_type,
        d.referenced_schema_name,
        d.referenced_entity_name,
        d.is_caller_dependent
FROM    sys.sql_expression_dependencies d
JOIN    sys.objects o ON o.object_id = d.referencing_id
JOIN    sys.schemas s ON s.schema_id = o.schema_id
WHERE   o.is_ms_shipped = 0
ORDER BY s.name, o.name, d.referenced_entity_name
"""

# Usage stats are cumulative since the last service restart -- treat as a hint,
# not as proof that an unlisted proc is dead.
Q_PROC_USAGE = """
SELECT  s.name AS schema_name,
        o.name AS object_name,
        ps.execution_count,
        ps.total_elapsed_time,
        ps.total_worker_time,
        ps.last_execution_time,
        ps.cached_time
FROM    sys.dm_exec_procedure_stats ps
JOIN    sys.objects o ON o.object_id = ps.object_id
JOIN    sys.schemas s ON s.schema_id = o.schema_id
WHERE   ps.database_id = DB_ID()
ORDER BY ps.execution_count DESC
"""

Q_INDEX_USAGE = """
SELECT  s.name AS schema_name,
        t.name AS table_name,
        i.name AS index_name,
        us.user_seeks, us.user_scans, us.user_lookups, us.user_updates,
        us.last_user_seek, us.last_user_scan
FROM    sys.indexes i
JOIN    sys.tables  t ON t.object_id = i.object_id
JOIN    sys.schemas s ON s.schema_id = t.schema_id
LEFT JOIN sys.dm_db_index_usage_stats us ON us.object_id = i.object_id
                                        AND us.index_id = i.index_id
                                        AND us.database_id = DB_ID()
WHERE   i.type > 0 AND t.is_ms_shipped = 0
ORDER BY s.name, t.name, i.name
"""

Q_EXTENDED_PROPS = """
SELECT  s.name AS schema_name,
        o.name AS object_name,
        o.type_desc,
        ep.name  AS property_name,
        CAST(ep.value AS nvarchar(max)) AS property_value
FROM    sys.extended_properties ep
JOIN    sys.objects o ON o.object_id = ep.major_id
JOIN    sys.schemas s ON s.schema_id = o.schema_id
WHERE   ep.minor_id = 0 AND o.is_ms_shipped = 0
ORDER BY s.name, o.name
"""

Q_SYNONYMS = """
SELECT  s.name AS schema_name,
        sn.name AS synonym_name,
        sn.base_object_name
FROM    sys.synonyms sn
JOIN    sys.schemas s ON s.schema_id = sn.schema_id
ORDER BY s.name, sn.name
"""

Q_USER_TYPES = """
SELECT  s.name AS schema_name,
        t.name AS type_name,
        TYPE_NAME(t.system_type_id) AS base_type,
        t.max_length, t.precision, t.scale, t.is_nullable, t.is_table_type
FROM    sys.types t
JOIN    sys.schemas s ON s.schema_id = t.schema_id
WHERE   t.is_user_defined = 1
ORDER BY s.name, t.name
"""

Q_ASSEMBLIES = """
SELECT  name, permission_set_desc, create_date, is_visible
FROM    sys.assemblies
WHERE   is_user_defined = 1
ORDER BY name
"""

Q_PERMISSIONS = """
SELECT  pr.name AS principal_name,
        pr.type_desc AS principal_type,
        pe.permission_name,
        pe.state_desc,
        pe.class_desc,
        OBJECT_SCHEMA_NAME(pe.major_id) AS object_schema,
        OBJECT_NAME(pe.major_id) AS object_name
FROM    sys.database_permissions pe
JOIN    sys.database_principals pr ON pr.principal_id = pe.grantee_principal_id
WHERE   pr.is_fixed_role = 0 AND pr.name NOT IN ('public','dbo','guest','sys','INFORMATION_SCHEMA')
ORDER BY pr.name, pe.permission_name
"""

# msdb -- Agent jobs. Requires access to msdb; skipped gracefully if denied.
Q_JOBS = """
SELECT  j.name AS job_name,
        j.enabled,
        j.description,
        js.step_id,
        js.step_name,
        js.subsystem,
        js.command,
        js.database_name
FROM    msdb.dbo.sysjobs j
LEFT JOIN msdb.dbo.sysjobsteps js ON js.job_id = j.job_id
ORDER BY j.name, js.step_id
"""

Q_JOB_SCHEDULES = """
SELECT  j.name AS job_name,
        s.name AS schedule_name,
        s.enabled,
        s.freq_type, s.freq_interval, s.freq_subday_type, s.freq_subday_interval,
        s.active_start_time
FROM    msdb.dbo.sysjobs j
JOIN    msdb.dbo.sysjobschedules jss ON jss.job_id = j.job_id
JOIN    msdb.dbo.sysschedules s ON s.schedule_id = jss.schedule_id
ORDER BY j.name, s.name
"""

# Which extractions land in which file.
DATASETS = [
    ("tables", Q_TABLES),
    ("columns", Q_COLUMNS),
    ("indexes", Q_INDEXES),
    ("foreign_keys", Q_FOREIGN_KEYS),
    ("check_constraints", Q_CHECK_CONSTRAINTS),
    ("dependencies", Q_DEPENDENCIES),
    ("proc_usage", Q_PROC_USAGE),
    ("index_usage", Q_INDEX_USAGE),
    ("extended_properties", Q_EXTENDED_PROPS),
    ("synonyms", Q_SYNONYMS),
    ("user_types", Q_USER_TYPES),
    ("clr_assemblies", Q_ASSEMBLIES),
    ("permissions", Q_PERMISSIONS),
]

MSDB_DATASETS = [
    ("agent_jobs", Q_JOBS),
    ("agent_job_schedules", Q_JOB_SCHEDULES),
]

# Directory name per module type.
TYPE_DIRS = {
    "P": "procedures",
    "FN": "functions",
    "IF": "functions",
    "TF": "functions",
    "FS": "functions",
    "FT": "functions",
    "V": "views",
    "TR": "triggers",
}


# --------------------------------------------------------------------------
# Connection
# --------------------------------------------------------------------------

def connect():
    """Open a connection from environment settings. pyodbc preferred, pymssql fallback."""
    conn_str = os.environ.get("NVMS_CONN")
    server = os.environ.get("NVMS_SERVER")
    database = os.environ.get("NVMS_DATABASE")
    user = os.environ.get("NVMS_USER")
    password = os.environ.get("NVMS_PASSWORD")
    trusted = os.environ.get("NVMS_TRUSTED", "").lower() in ("1", "true", "yes")

    try:
        import pyodbc  # type: ignore
    except ImportError:
        pyodbc = None

    if pyodbc is not None:
        if not conn_str:
            if not server or not database:
                sys.exit(
                    "Set NVMS_CONN, or NVMS_SERVER and NVMS_DATABASE "
                    "(plus NVMS_USER/NVMS_PASSWORD or NVMS_TRUSTED=1)."
                )
            driver = os.environ.get("NVMS_DRIVER", "ODBC Driver 18 for SQL Server")
            parts = [f"DRIVER={{{driver}}}", f"SERVER={server}", f"DATABASE={database}"]
            if trusted:
                parts.append("Trusted_Connection=yes")
            else:
                parts += [f"UID={user}", f"PWD={password}"]
            # Legacy servers often have self-signed certs.
            parts.append(os.environ.get("NVMS_ENCRYPT_OPTS", "Encrypt=yes;TrustServerCertificate=yes"))
            conn_str = ";".join(parts)
        return pyodbc.connect(conn_str, timeout=int(os.environ.get("NVMS_TIMEOUT", "60")))

    try:
        import pymssql  # type: ignore
    except ImportError:
        sys.exit("Install a driver first:  pip install pyodbc   (or)   pip install pymssql")

    if not server or not database:
        sys.exit("pymssql path needs NVMS_SERVER, NVMS_DATABASE, NVMS_USER, NVMS_PASSWORD.")
    return pymssql.connect(server=server, database=database, user=user, password=password)


def run(conn, query):
    """Execute a SELECT and return a list of dicts. Returns None if the query is denied."""
    cur = conn.cursor()
    try:
        cur.execute(query)
    except Exception as exc:  # permission denied, missing DMV on old versions, etc.
        print(f"    skipped: {type(exc).__name__}: {str(exc)[:160]}")
        cur.close()
        return None
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    cur.close()
    return rows


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def jsonable(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def write_rows(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [{k: jsonable(v) for k, v in row.items()} for row in rows]
    path.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def safe_name(name: str) -> str:
    """Make an object name safe for a filename on any platform."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    return cleaned.rstrip(". ") or "_unnamed"


def write_modules(out: Path, modules):
    """One file per programmable object, so git diffs are meaningful."""
    encrypted, written = [], 0
    for m in modules:
        schema = safe_name(m["schema_name"])
        name = safe_name(m["object_name"])
        subdir = TYPE_DIRS.get((m["object_type"] or "").strip(), "other")
        target = out / "objects" / schema / subdir / f"{name}.sql"
        target.parent.mkdir(parents=True, exist_ok=True)

        definition = m["definition"]
        if definition is None:
            encrypted.append(f"{m['schema_name']}.{m['object_name']}")
            definition = (
                f"-- Definition unavailable for {m['schema_name']}.{m['object_name']}.\n"
                f"-- The module is encrypted (WITH ENCRYPTION) or the extracting login\n"
                f"-- lacks VIEW DEFINITION on it. Both cases need resolving by hand.\n"
            )
        header = (
            f"-- {m['schema_name']}.{m['object_name']}  ({m['object_type_desc']})\n"
            f"-- created: {m['create_date']}    last modified: {m['modify_date']}\n"
            f"-- extracted by nvms/extract/extract_nvms.py\n\n"
        )
        target.write_text(header + definition.replace("\r\n", "\n"), encoding="utf-8")
        written += 1
    return written, encrypted


def write_summary(out: Path, modules, datasets, encrypted, database):
    by_type = Counter(m["object_type_desc"] for m in modules)
    tables = datasets.get("tables") or []
    columns = datasets.get("columns") or []
    usage = {
        (u["schema_name"], u["object_name"]): u["execution_count"]
        for u in (datasets.get("proc_usage") or [])
    }

    lines = [
        f"# NVMS structural inventory",
        "",
        f"Database: `{database}`  ",
        f"Extracted: {date.today().isoformat()}  ",
        f"Source: `nvms/extract/extract_nvms.py` (read-only catalog queries; no row data)",
        "",
        "## Object counts",
        "",
        "| Object type | Count |",
        "| --- | ---: |",
    ]
    for type_desc, count in sorted(by_type.items()):
        lines.append(f"| {type_desc} | {count} |")
    lines.append(f"| TABLE | {len(tables)} |")
    lines.append("")
    lines.append(f"Total columns across all tables: **{len(columns)}**")
    lines.append("")

    if encrypted:
        lines += [
            "## Modules with no readable definition",
            "",
            "Encrypted, or the extracting login lacks `VIEW DEFINITION`. These are the",
            "blind spots -- each one must be resolved before its behaviour can be relied on.",
            "",
        ]
        lines += [f"- `{name}`" for name in encrypted]
        lines.append("")

    if usage:
        lines += [
            "## Most-executed procedures",
            "",
            "Cumulative since the last SQL Server restart. A procedure missing from this",
            "list is not necessarily dead -- it may simply not have run in this window.",
            "",
            "| Procedure | Executions |",
            "| --- | ---: |",
        ]
        for (schema, name), count in sorted(usage.items(), key=lambda kv: -(kv[1] or 0))[:40]:
            lines.append(f"| {schema}.{name} | {count:,} |")
        lines.append("")

        never_seen = [
            f"{m['schema_name']}.{m['object_name']}"
            for m in modules
            if m["object_type"].strip() == "P"
            and (m["schema_name"], m["object_name"]) not in usage
        ]
        lines += [
            f"## Procedures with no execution recorded ({len(never_seen)})",
            "",
            "Candidates for retirement -- verify against the uptime window before acting.",
            "",
        ]
        lines += [f"- `{name}`" for name in sorted(never_seen)]
        lines.append("")

    if tables:
        lines += [
            "## Largest tables by row count",
            "",
            "| Table | Rows |",
            "| --- | ---: |",
        ]
        biggest = sorted(tables, key=lambda t: -(t["row_count"] or 0))[:30]
        for t in biggest:
            lines.append(f"| {t['schema_name']}.{t['table_name']} | {t['row_count']:,} |")
        lines.append("")

    (out / "INVENTORY.md").write_text("\n".join(lines), encoding="utf-8")


# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="schema", help="output directory (default: schema)")
    ap.add_argument("--skip-msdb", action="store_true", help="don't query msdb for Agent jobs")
    args = ap.parse_args()

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    conn = connect()
    database = (run(conn, "SELECT DB_NAME() AS n") or [{"n": "unknown"}])[0]["n"]
    version = (run(conn, "SELECT @@VERSION AS v") or [{"v": "unknown"}])[0]["v"]
    print(f"connected to {database}")
    print(f"  {version.splitlines()[0]}")

    print("extracting programmable objects...")
    modules = run(conn, Q_MODULES) or []
    written, encrypted = write_modules(out, modules)
    print(f"  wrote {written} object files ({len(encrypted)} with no readable definition)")

    datasets = {}
    queries = list(DATASETS) + ([] if args.skip_msdb else MSDB_DATASETS)
    for name, query in queries:
        print(f"extracting {name}...")
        rows = run(conn, query)
        if rows is None:
            continue
        datasets[name] = rows
        write_rows(out / "catalog" / f"{name}.json", rows)
        print(f"  {len(rows)} rows")

    write_summary(out, modules, datasets, encrypted, database)
    conn.close()

    print(f"\ndone -> {out}")
    print("Review INVENTORY.md, then commit the whole directory.")


if __name__ == "__main__":
    main()
