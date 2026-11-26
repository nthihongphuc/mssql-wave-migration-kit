"""Unit tests for wave planning, validation gates, and read-only SQL guards."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import pytest

from src.collector import (
    READ_ONLY_QUERIES,
    build_readonly_connection_string,
    validate_all_builtin_queries,
    verify_query_is_read_only,
)
from src.models import (
    DependencyViolationError,
    MigrationPlan,
    ServerInventory,
    ValidationError,
    WaveDefinition,
    WaveSplitAcknowledgment,
)
from src.planner import generate_draft_plan, load_plan, save_plan, validate_plan


def test_generate_draft_plan_defaults_to_unapproved(
    sample_inventory: ServerInventory, tmp_path: Path
) -> None:
    draft = generate_draft_plan(
        inventory=sample_inventory,
        source_instance="sql-src-01.corp.example",
        target_instance="sql-dst-01.corp.example",
        backup_share=r"\\nas-backup-01.corp.example\sql_migrations\sql-src-01",
    )
    assert draft.approved is False
    assert draft.approved_by == ""
    assert len(draft.waves) == 2
    assert draft.waves[0].databases == ("standalone_crm",)
    assert "SIMPLE recovery" in draft.waves[1].notes

    out_file = save_plan(draft, tmp_path / "waves.yml")
    reloaded = load_plan(out_file)
    assert reloaded == draft

    with pytest.raises(ValidationError, match="Human-Approval Gate"):
        validate_plan(reloaded, sample_inventory, require_approval=True)

    # Without approval enforcement, draft structure and dependency grouping are valid
    report = validate_plan(reloaded, sample_inventory, require_approval=False)
    assert report.is_valid is True


def test_approved_example_plan_passes_validation_with_advisories(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    report = validate_plan(approved_plan, sample_inventory, require_approval=True)
    assert report.is_valid is True
    assert not report.errors
    assert not report.dependency_violations
    # Should warn on SIMPLE recovery in log_shipping wave + external legacy_archive ref
    assert any("SIMPLE recovery model" in w for w in report.warnings)
    assert any("legacy_archive" in w for w in report.warnings)


def test_splitting_cross_db_dependency_fails_without_acknowledgment(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    split_plan = replace(
        approved_plan,
        waves=(
            WaveDefinition(
                wave_number=1,
                name="wave-1",
                strategy="backup_restore_norecovery",
                databases=("standalone_crm", "retail_core"),
            ),
            WaveDefinition(
                wave_number=2,
                name="wave-2",
                strategy="log_shipping",
                databases=("retail_audit", "retail_billing", "retail_reporting"),
            ),
        ),
    )

    with pytest.raises(DependencyViolationError, match="Cross-DB dependency split"):
        validate_plan(split_plan, sample_inventory, require_approval=True)


def test_splitting_cross_db_dependency_passes_when_explicitly_acknowledged(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    # Split only retail_audit into Wave 1 while keeping core/billing/reporting in Wave 2
    # Only dependency crossing waves is retail_core -> retail_audit
    split_plan = replace(
        approved_plan,
        waves=(
            WaveDefinition(
                wave_number=1,
                name="wave-1",
                strategy="backup_restore_norecovery",
                databases=("standalone_crm", "retail_audit"),
            ),
            WaveDefinition(
                wave_number=2,
                name="wave-2",
                strategy="log_shipping",
                databases=("retail_billing", "retail_core", "retail_reporting"),
            ),
        ),
        acknowledged_splits=(
            WaveSplitAcknowledgment(
                source_db="retail_core",
                target_db="retail_audit",
                reason="Audit sink can be redirected via temporary linked server synonym.",
                mitigation="Update dbo.syn_AuditEvents to four-part linked server name during interim week.",
            ),
        ),
    )

    report = validate_plan(split_plan, sample_inventory, require_approval=True)
    assert report.is_valid is True
    assert any("Acknowledged cross-wave split" in w for w in report.warnings)


def test_unassigned_database_fails_validation(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    incomplete = replace(approved_plan, waves=(approved_plan.waves[0],))
    with pytest.raises(ValidationError, match="not assigned to any wave"):
        validate_plan(incomplete, sample_inventory, require_approval=True)


def test_readonly_collector_guards() -> None:
    validate_all_builtin_queries()
    # Reserved keyword IDENTITY must be bracketed in T-SQL alias
    assert "AS [identity]" in READ_ONLY_QUERIES["credentials"]
    assert "CAST(mf.size AS BIGINT)" in READ_ONLY_QUERIES["databases"]
    assert "source_database_id IS NULL" in READ_ONLY_QUERIES["databases"]

    conn = build_readonly_connection_string("sql-src-01.corp.example")
    assert "ApplicationIntent=ReadOnly" in conn
    assert "Trusted_Connection=yes" in conn

    with pytest.raises(ValidationError, match="forbidden delimiter"):
        build_readonly_connection_string("sql-src-01;ApplicationIntent=ReadWrite")

    for unsafe_sql in [
        "UPDATE sys.databases SET name = 'x'",
        "SELECT 1; DROP TABLE dbo.Orders;",
        "SELECT 1; SELECT 2;",
        "SELECT * INTO dbo.Exfil FROM sys.databases;",
        "SELECT 1; WAITFOR DELAY '00:00:05';",
        "SELECT * FROM OPENROWSET('SQLNCLI', 'Server=x;', 'SELECT 1');",
        "EXEC sp_configure 'max degree of parallelism', 4;",
        "BACKUP DATABASE retail_core TO DISK = 'NUL';",
    ]:
        with pytest.raises(ValidationError):
            verify_query_is_read_only(unsafe_sql)


def test_case_insensitive_waves_and_duplicate_detection(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    # Mixed-case names in waves.yml should resolve cleanly against lowercase inventory
    mixed_case_plan = replace(
        approved_plan,
        waves=(
            replace(approved_plan.waves[0], databases=("Standalone_CRM",)),
            replace(
                approved_plan.waves[1],
                databases=("RETAIL_AUDIT", "Retail_Billing", "Retail_Core", "retail_reporting"),
            ),
        ),
    )
    report = validate_plan(mixed_case_plan, sample_inventory, require_approval=True)
    assert report.is_valid is True

    # Duplicate across waves differing only in case MUST fail
    dup_across = replace(
        approved_plan,
        waves=(
            replace(approved_plan.waves[0], databases=("standalone_crm", "Retail_Core")),
            approved_plan.waves[1],
        ),
    )
    with pytest.raises(ValidationError, match="assigned to multiple waves"):
        validate_plan(dup_across, sample_inventory, require_approval=True)

    # Duplicate within the same wave differing only in case MUST fail
    dup_within = replace(
        approved_plan,
        waves=(
            replace(approved_plan.waves[0], databases=("standalone_crm", "STANDALONE_CRM")),
            approved_plan.waves[1],
        ),
    )
    with pytest.raises(ValidationError, match="listed multiple times in wave 1"):
        validate_plan(dup_within, sample_inventory, require_approval=True)


def test_unknown_databases_and_exclusion_conflicts_fail(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    unknown_in_wave = replace(
        approved_plan,
        waves=(
            replace(approved_plan.waves[0], databases=("standalone_crm", "ghost_db")),
            approved_plan.waves[1],
        ),
    )
    with pytest.raises(ValidationError, match="unknown database 'ghost_db'"):
        validate_plan(unknown_in_wave, sample_inventory, require_approval=True)

    unknown_excluded = replace(approved_plan, excluded_databases=("ghost_excl",))
    with pytest.raises(ValidationError, match="Excluded database 'ghost_excl'"):
        validate_plan(unknown_excluded, sample_inventory, require_approval=True)

    both_wave_and_excl = replace(approved_plan, excluded_databases=("STANDALONE_CRM",))
    with pytest.raises(ValidationError, match="both wave 1 and excluded_databases"):
        validate_plan(both_wave_and_excl, sample_inventory, require_approval=True)


def test_acknowledged_splits_edge_cases(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    # 1. Unknown source/target in acknowledged_splits rejected
    bad_unknown = replace(
        approved_plan,
        acknowledged_splits=(
            WaveSplitAcknowledgment("retail_core", "nonexistent_db", "reason", "mitigation"),
        ),
    )
    with pytest.raises(ValidationError, match="unknown target_db 'nonexistent_db'"):
        validate_plan(bad_unknown, sample_inventory, require_approval=True)

    # 2. Self-split rejected
    bad_self = replace(
        approved_plan,
        acknowledged_splits=(
            WaveSplitAcknowledgment("Retail_Core", "retail_core", "reason", "mitigation"),
        ),
    )
    with pytest.raises(ValidationError, match="cannot reference the same database"):
        validate_plan(bad_self, sample_inventory, require_approval=True)

    # 3. Missing mitigation rejected
    bad_empty = replace(
        approved_plan,
        acknowledged_splits=(
            WaveSplitAcknowledgment("retail_core", "retail_audit", "reason", ""),
        ),
    )
    with pytest.raises(ValidationError, match="non-empty 'reason' and 'mitigation'"):
        validate_plan(bad_empty, sample_inventory, require_approval=True)

    # 4. Stale acknowledgment (no cross-wave split actually exists) warns
    stale_ack = replace(
        approved_plan,
        acknowledged_splits=(
            WaveSplitAcknowledgment("Retail_Core", "Retail_Audit", "old waiver", "none needed"),
        ),
    )
    report = validate_plan(stale_ack, sample_inventory, require_approval=True)
    assert report.is_valid is True
    assert any("Stale acknowledged_splits entry" in w for w in report.warnings)


def test_string_false_cannot_bypass_approval_gate(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad_waves.yml"
    bad_yaml.write_text(
        'schema_version: "1.0"\n'
        'source_instance: "sql-src-01"\n'
        'target_instance: "sql-dst-01"\n'
        'backup_share: "\\\\\\\\nas\\\\share"\n'
        'approved: "false"\n'
        'approved_by: "dba@corp.example"\n'
        'excluded_databases:\n'
        'acknowledged_splits:\n'
        'waves: []\n',
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="must be a YAML boolean"):
        load_plan(bad_yaml)
