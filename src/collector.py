"""Strictly read-only SQL Server DMV metadata collector.

This module enforces a hard read-only boundary:
1. Every SQL query is statically checked before execution to forbid DDL/DML/EXEC tokens.
2. Connections are opened with ``ApplicationIntent=ReadOnly``.
3. No target-instance writes ever occur in Python; all changes are performed via
   human-reviewed dbatools PowerShell scripts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
from typing import Any

from src.models import MigrationKitError, ValidationError


_FORBIDDEN_SQL_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|EXEC|EXECUTE|"
    r"GRANT|REVOKE|DENY|BACKUP|RESTORE|DBCC|SHUTDOWN|RECONFIGURE|SP_CONFIGURE|"
    r"INTO|KILL|WAITFOR|OPENROWSET|OPENDATASOURCE|BULK|CHECKPOINT|WRITETEXT|"
    r"UPDATETEXT|USE|SET|DECLARE)\b",
    re.IGNORECASE,
)


READ_ONLY_QUERIES: dict[str, str] = {
    "instance": """
        SELECT
            CAST(SERVERPROPERTY('ServerName') AS NVARCHAR(128)) AS server_name,
            CAST(SERVERPROPERTY('ProductVersion') AS NVARCHAR(128)) AS product_version,
            CAST(SERVERPROPERTY('ProductLevel') AS NVARCHAR(128)) AS product_level,
            CAST(SERVERPROPERTY('Edition') AS NVARCHAR(256)) AS edition,
            CAST(SERVERPROPERTY('Collation') AS NVARCHAR(128)) AS collation,
            (SELECT CAST(value_in_use AS INT) FROM sys.configurations WHERE name = 'max server memory (MB)') AS max_memory_mb,
            (SELECT cpu_count FROM sys.dm_os_sys_info) AS cpu_count;
    """,
    "databases": """
        SELECT
            d.name,
            d.state_desc AS state,
            d.recovery_model_desc AS recovery_model,
            d.compatibility_level,
            CAST(ISNULL(SUM(CAST(mf.size AS BIGINT)), 0) * 8.0 / 1024.0 / 1024.0 AS DECIMAL(12, 2)) AS size_gb,
            ISNULL(SUSER_SNAME(d.owner_sid), 'UNKNOWN') AS owner,
            ISNULL(d.collation_name, '') AS collation,
            d.page_verify_option_desc AS page_verify_option,
            d.is_read_only,
            d.is_cdc_enabled,
            d.is_encrypted AS has_tde
        FROM sys.databases AS d
        LEFT JOIN sys.master_files AS mf ON mf.database_id = d.database_id
        WHERE d.database_id > 4
          AND d.source_database_id IS NULL
        GROUP BY
            d.name, d.state_desc, d.recovery_model_desc, d.compatibility_level,
            d.owner_sid, d.collation_name, d.page_verify_option_desc,
            d.is_read_only, d.is_cdc_enabled, d.is_encrypted
        ORDER BY d.name;
    """,
    "logins": r"""
        SELECT
            sp.name,
            sp.type_desc AS login_type,
            ISNULL(sp.default_database_name, 'master') AS default_database,
            sp.is_disabled
        FROM sys.server_principals AS sp
        WHERE sp.type IN ('S', 'U', 'G')
          AND sp.sid <> 0x01
          AND sp.name NOT LIKE '##%'
          AND sp.name NOT LIKE 'NT SERVICE\%'
          AND sp.name NOT LIKE 'NT AUTHORITY\%'
          AND sp.name <> 'sa'
        ORDER BY sp.name;
    """,
    "custom_server_roles": """
        SELECT name
        FROM sys.server_principals
        WHERE type = 'R'
          AND is_fixed_role = 0
          AND name <> 'public'
        ORDER BY name;
    """,
    "login_server_roles": r"""
        SELECT
            m.name AS login_name,
            r.name AS role_name
        FROM sys.server_role_members AS srm
        INNER JOIN sys.server_principals AS r ON r.principal_id = srm.role_principal_id
        INNER JOIN sys.server_principals AS m ON m.principal_id = srm.member_principal_id
        WHERE m.type IN ('S', 'U', 'G')
          AND m.sid <> 0x01
          AND m.name NOT LIKE '##%'
          AND m.name NOT LIKE 'NT SERVICE\%'
          AND m.name NOT LIKE 'NT AUTHORITY\%'
          AND m.name <> 'sa'
        ORDER BY m.name, r.name;
    """,
    "cross_db_dependencies_template": """
        SELECT DISTINCT
            DB_NAME() AS source_db,
            SCHEMA_NAME(o.schema_id) + '.' + o.name AS source_object,
            o.type_desc AS object_type,
            d.referenced_database_name AS target_db,
            ISNULL(d.referenced_schema_name, 'dbo') + '.' + d.referenced_entity_name AS target_object
        FROM sys.sql_expression_dependencies AS d
        INNER JOIN sys.objects AS o ON o.object_id = d.referencing_id
        WHERE d.referenced_database_name IS NOT NULL
          AND d.referenced_server_name IS NULL
          AND d.referenced_database_name <> DB_NAME()
        UNION ALL
        SELECT DISTINCT
            DB_NAME() AS source_db,
            SCHEMA_NAME(s.schema_id) + '.' + s.name AS source_object,
            'SYNONYM' AS object_type,
            PARSENAME(s.base_object_name, 3) AS target_db,
            ISNULL(PARSENAME(s.base_object_name, 2), 'dbo') + '.' + PARSENAME(s.base_object_name, 1) AS target_object
        FROM sys.synonyms AS s
        WHERE PARSENAME(s.base_object_name, 4) IS NULL
          AND PARSENAME(s.base_object_name, 3) IS NOT NULL
          AND PARSENAME(s.base_object_name, 3) <> DB_NAME();
    """,
    "agent_jobs": """
        SELECT
            j.name,
            j.enabled,
            ISNULL(SUSER_SNAME(j.owner_sid), 'sa') AS owner,
            ISNULL(c.name, '[Uncategorized (Local)]') AS category,
            js.database_name AS target_database
        FROM msdb.dbo.sysjobs AS j
        LEFT JOIN msdb.dbo.syscategories AS c ON c.category_id = j.category_id
        LEFT JOIN msdb.dbo.sysjobsteps AS js ON js.job_id = j.job_id
        ORDER BY j.name;
    """,
    "linked_servers": """
        SELECT
            s.name,
            s.provider,
            s.data_source,
            CAST(ISNULL(ll.uses_self_credential, 0) AS BIT) AS uses_self_mapping
        FROM sys.servers AS s
        LEFT JOIN sys.linked_logins AS ll ON ll.server_id = s.server_id AND ll.local_principal_id = 0
        WHERE s.is_linked = 1
        ORDER BY s.name;
    """,
    "credentials": """
        SELECT name, credential_identity AS [identity]
        FROM sys.credentials
        ORDER BY name;
    """,
    "sp_configure": """
        SELECT
            name,
            CAST(value AS INT) AS configured_value,
            CAST(value_in_use AS INT) AS run_value,
            is_dynamic
        FROM sys.configurations
        ORDER BY name;
    """,
}


def _strip_sql_comments_and_literals(sql: str) -> str:
    """Remove comments and single-quoted literals before static read-only keyword checks."""
    no_block_comments = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    no_line_comments = re.sub(r"--[^\n]*", " ", no_block_comments)
    no_string_literals = re.sub(r"'(?:''|[^'])*'", "''", no_line_comments)
    return no_string_literals


def verify_query_is_read_only(sql: str) -> None:
    """Assert that a T-SQL query is strictly a single read-only SELECT statement."""
    cleaned = _strip_sql_comments_and_literals(sql).strip()
    if not cleaned:
        raise ValidationError("Empty SQL query is not permitted.")
    body = cleaned[:-1].rstrip() if cleaned.endswith(";") else cleaned
    if ";" in body:
        raise ValidationError(
            "Read-only guard rejected query: multi-statement SQL batches are forbidden."
        )
    if not re.match(r"^(WITH|SELECT)\b", body, re.IGNORECASE):
        raise ValidationError(
            "Read-only guard rejected query: statement must begin with SELECT or WITH."
        )
    match = _FORBIDDEN_SQL_PATTERN.search(body)
    if match:
        raise ValidationError(
            f"Read-only guard rejected query containing forbidden keyword '{match.group(0)}'."
        )


def validate_all_builtin_queries() -> None:
    """Verify every built-in DMV collector query satisfies the read-only guard."""
    for name, sql in READ_ONLY_QUERIES.items():
        try:
            verify_query_is_read_only(sql)
        except ValidationError as exc:
            raise ValidationError(f"Built-in query '{name}' failed read-only check: {exc}") from exc


def _validate_odbc_token(field_name: str, value: str, disallow_braces: bool = False) -> str:
    if not value or not value.strip():
        raise ValidationError(f"ODBC connection field '{field_name}' must be non-empty.")
    forbidden = {";", "\r", "\n", "\x00"}
    if disallow_braces:
        forbidden.update({"{", "}"})
    if any(ch in value for ch in forbidden):
        raise ValidationError(
            f"ODBC connection field '{field_name}' contains forbidden delimiter or control character."
        )
    return value.strip()


def build_readonly_connection_string(
    server: str,
    driver: str = "ODBC Driver 18 for SQL Server",
    trusted_connection: bool = True,
    username: str | None = None,
    password: str | None = None,
) -> str:
    """Construct an ODBC connection string locked to ApplicationIntent=ReadOnly."""
    clean_server = _validate_odbc_token("server", server)
    clean_driver = _validate_odbc_token("driver", driver, disallow_braces=True)
    parts = [
        f"DRIVER={{{clean_driver}}}",
        f"SERVER={clean_server}",
        "DATABASE=master",
        "ApplicationIntent=ReadOnly",
        "Encrypt=yes",
        "TrustServerCertificate=no",
    ]
    if trusted_connection:
        parts.append("Trusted_Connection=yes")
    else:
        if not username or not password:
            raise ValidationError(
                "SQL authentication requires both username and password from environment/vault."
            )
        clean_user = _validate_odbc_token("username", username)
        clean_pass = _validate_odbc_token("password", password, disallow_braces=True)
        parts.append(f"UID={clean_user}")
        parts.append(f"PWD={{{clean_pass}}}")
    return ";".join(parts) + ";"


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def write_inventory_snapshot(inventory_dict: dict[str, Any], output_path: str | Path) -> Path:
    """Persist collected metadata as a formatted JSON snapshot."""
    payload = dict(inventory_dict)
    payload.setdefault("schema_version", "1.0")
    payload.setdefault("collected_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    payload["collection_mode"] = "READ_ONLY"
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, default=_json_default) + "\n", encoding="utf-8")
    return target


def collect_live_inventory(
    server: str,
    output_path: str | Path,
    driver: str = "ODBC Driver 18 for SQL Server",
    trusted_connection: bool = True,
    username: str | None = None,
    password: str | None = None,
) -> Path:
    """Collect read-only SQL Server metadata using optional pyodbc dependency."""
    validate_all_builtin_queries()
    try:
        import pyodbc  # type: ignore[import-not-found]
    except ImportError as exc:
        raise MigrationKitError(
            "Live collection requires optional dependency 'pyodbc'. "
            "Install with `pip install .[collect]` or run offline against inventory.json."
        ) from exc

    conn_str = build_readonly_connection_string(
        server=server,
        driver=driver,
        trusted_connection=trusted_connection,
        username=username,
        password=password,
    )

    with pyodbc.connect(conn_str, autocommit=True, readonly=True) as conn:
        cursor = conn.cursor()

        def fetch_dicts(query_name: str) -> list[dict[str, Any]]:
            sql = READ_ONLY_QUERIES[query_name]
            verify_query_is_read_only(sql)
            cursor.execute(sql)
            cols = [col[0] for col in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]

        instance_rows = fetch_dicts("instance")
        databases = fetch_dicts("databases")
        logins = fetch_dicts("logins")
        custom_server_roles = [row["name"] for row in fetch_dicts("custom_server_roles")]
        login_role_rows = fetch_dicts("login_server_roles")
        roles_by_login: dict[str, list[str]] = {}
        for lr in login_role_rows:
            roles_by_login.setdefault(lr["login_name"], []).append(lr["role_name"])
        for login in logins:
            login["server_roles"] = roles_by_login.get(login["name"], [])
        linked_servers = fetch_dicts("linked_servers")
        credentials = fetch_dicts("credentials")
        sp_configure = fetch_dicts("sp_configure")

        raw_jobs = fetch_dicts("agent_jobs")
        jobs_by_name: dict[str, dict[str, Any]] = {}
        for row in raw_jobs:
            job = jobs_by_name.setdefault(
                row["name"],
                {
                    "name": row["name"],
                    "enabled": bool(row["enabled"]),
                    "owner": row["owner"] or "sa",
                    "category": row["category"] or "[Uncategorized (Local)]",
                    "target_databases": [],
                    "schedule_summary": "",
                },
            )
            tdb = row.get("target_database")
            if tdb and tdb not in job["target_databases"]:
                job["target_databases"].append(tdb)

        snapshot = {
            "schema_version": "1.0",
            "collected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "collection_mode": "READ_ONLY",
            "instance": instance_rows[0] if instance_rows else {"server_name": server},
            "databases": databases,
            "logins": logins,
            "custom_server_roles": custom_server_roles,
            "cross_db_dependencies": [],
            "agent_jobs": list(jobs_by_name.values()),
            "linked_servers": linked_servers,
            "credentials": credentials,
            "sp_configure": sp_configure,
        }
        return write_inventory_snapshot(snapshot, output_path)
