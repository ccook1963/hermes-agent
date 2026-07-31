/******************************************************************************
  NVMS structural inventory -- SSMS fallback

  Use this if you'd rather not run Python against the server. Open in SSMS,
  point it at the NVMS database, and run. It returns a series of result sets;
  select all, "Save Results As..." CSV, and attach them to the repo under
  nvms/schema/catalog/.

  Read-only. Every statement is a SELECT against system catalog views. No
  application table data is read, so nothing here can surface borrower names,
  addresses, or property records.

  For the full stored-procedure source, either run extract_nvms.py or use
  SSMS: right-click the database > Tasks > Generate Scripts > select all
  objects > Advanced > "Types of data to script: Schema only" > save as
  one file per object.
******************************************************************************/

SET NOCOUNT ON;

-- 1. Where we are -------------------------------------------------------------
SELECT DB_NAME() AS database_name,
       @@VERSION AS sql_server_version,
       (SELECT COUNT(*) FROM sys.tables  WHERE is_ms_shipped = 0) AS table_count,
       (SELECT COUNT(*) FROM sys.objects WHERE type = 'P'  AND is_ms_shipped = 0) AS procedure_count,
       (SELECT COUNT(*) FROM sys.objects WHERE type IN ('FN','IF','TF','FS','FT') AND is_ms_shipped = 0) AS function_count,
       (SELECT COUNT(*) FROM sys.views   WHERE is_ms_shipped = 0) AS view_count,
       (SELECT COUNT(*) FROM sys.triggers WHERE is_ms_shipped = 0) AS trigger_count;

-- 2. Every programmable object, with size and modification date ---------------
SELECT  s.name AS schema_name,
        o.name AS object_name,
        o.type_desc,
        o.create_date,
        o.modify_date,
        LEN(m.definition) AS definition_length,
        CASE WHEN m.definition IS NULL THEN 'YES' ELSE 'no' END AS definition_unavailable
FROM    sys.objects o
JOIN    sys.schemas s ON s.schema_id = o.schema_id
LEFT JOIN sys.sql_modules m ON m.object_id = o.object_id
WHERE   o.type IN ('P','FN','IF','TF','FS','FT','V','TR')
  AND   o.is_ms_shipped = 0
ORDER BY LEN(m.definition) DESC;

-- 3. Tables by row count ------------------------------------------------------
SELECT  s.name AS schema_name,
        t.name AS table_name,
        SUM(ps.row_count) AS row_count,
        COUNT(DISTINCT c.column_id) AS column_count,
        t.create_date,
        t.modify_date
FROM    sys.tables t
JOIN    sys.schemas s ON s.schema_id = t.schema_id
JOIN    sys.columns c ON c.object_id = t.object_id
LEFT JOIN sys.dm_db_partition_stats ps ON ps.object_id = t.object_id AND ps.index_id IN (0,1)
WHERE   t.is_ms_shipped = 0
GROUP BY s.name, t.name, t.create_date, t.modify_date
ORDER BY SUM(ps.row_count) DESC;

-- 4. Full column list ---------------------------------------------------------
SELECT  s.name AS schema_name,
        t.name AS table_name,
        c.column_id,
        c.name AS column_name,
        ty.name AS data_type,
        c.max_length, c.precision, c.scale,
        c.is_nullable, c.is_identity, c.is_computed,
        dc.definition AS default_definition
FROM    sys.columns c
JOIN    sys.tables t   ON t.object_id = c.object_id
JOIN    sys.schemas s  ON s.schema_id = t.schema_id
JOIN    sys.types ty   ON ty.user_type_id = c.user_type_id
LEFT JOIN sys.default_constraints dc ON dc.parent_object_id = c.object_id
                                    AND dc.parent_column_id = c.column_id
WHERE   t.is_ms_shipped = 0
ORDER BY s.name, t.name, c.column_id;

-- 5. Foreign keys (the real entity-relationship map) --------------------------
SELECT  fk.name AS fk_name,
        OBJECT_SCHEMA_NAME(fk.parent_object_id) AS parent_schema,
        OBJECT_NAME(fk.parent_object_id) AS parent_table,
        OBJECT_SCHEMA_NAME(fk.referenced_object_id) AS referenced_schema,
        OBJECT_NAME(fk.referenced_object_id) AS referenced_table,
        fk.delete_referential_action_desc,
        fk.is_disabled
FROM    sys.foreign_keys fk
ORDER BY parent_schema, parent_table;

-- 6. Object-to-object dependency edges ----------------------------------------
SELECT  s.name AS referencing_schema,
        o.name AS referencing_object,
        o.type_desc AS referencing_type,
        d.referenced_schema_name,
        d.referenced_entity_name
FROM    sys.sql_expression_dependencies d
JOIN    sys.objects o ON o.object_id = d.referencing_id
JOIN    sys.schemas s ON s.schema_id = o.schema_id
WHERE   o.is_ms_shipped = 0
ORDER BY s.name, o.name;

-- 7. Procedure execution counts since last restart ----------------------------
--    Tells us what is actually load-bearing vs. what only looks important.
SELECT  DB_NAME(ps.database_id) AS database_name,
        OBJECT_SCHEMA_NAME(ps.object_id) AS schema_name,
        OBJECT_NAME(ps.object_id) AS procedure_name,
        ps.execution_count,
        ps.total_elapsed_time / NULLIF(ps.execution_count, 0) AS avg_elapsed_time_us,
        ps.last_execution_time
FROM    sys.dm_exec_procedure_stats ps
WHERE   ps.database_id = DB_ID()
ORDER BY ps.execution_count DESC;

-- 8. How long those counts cover ----------------------------------------------
SELECT  sqlserver_start_time,
        DATEDIFF(hour, sqlserver_start_time, GETDATE()) AS hours_of_uptime
FROM    sys.dm_os_sys_info;

-- 9. Index usage --------------------------------------------------------------
SELECT  s.name AS schema_name,
        t.name AS table_name,
        i.name AS index_name,
        i.type_desc,
        us.user_seeks, us.user_scans, us.user_lookups, us.user_updates
FROM    sys.indexes i
JOIN    sys.tables t  ON t.object_id = i.object_id
JOIN    sys.schemas s ON s.schema_id = t.schema_id
LEFT JOIN sys.dm_db_index_usage_stats us ON us.object_id = i.object_id
                                        AND us.index_id = i.index_id
                                        AND us.database_id = DB_ID()
WHERE   i.type > 0 AND t.is_ms_shipped = 0
ORDER BY s.name, t.name, i.name;

-- 10. SQL Agent jobs -- scheduled work that lives outside the application ------
--     Needs msdb access; will error harmlessly if the login lacks it.
SELECT  j.name AS job_name,
        j.enabled,
        js.step_id,
        js.step_name,
        js.subsystem,
        js.database_name,
        js.command
FROM    msdb.dbo.sysjobs j
LEFT JOIN msdb.dbo.sysjobsteps js ON js.job_id = j.job_id
ORDER BY j.name, js.step_id;
