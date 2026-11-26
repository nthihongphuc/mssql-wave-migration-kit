"""Unit and end-to-end CLI tests for dbatools PowerShell script generators."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from src.cli import main as cli_main
from src.generators import generate_all_scripts
from src.models import MigrationPlan, ServerInventory, WaveDefinition
from tests.conftest import EXAMPLE_WAVES_PATH, FIXTURE_INVENTORY_PATH


def test_generate_all_scripts_creates_expected_files_and_cmdlets(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan, tmp_path: Path
) -> None:
    written = generate_all_scripts(sample_inventory, approved_plan, tmp_path)
    names = [p.name for p in written]

    assert names == [
        "01_security_logins.ps1",
        "02_server_objects.ps1",
        "03_wave_1_databases.ps1",
        "03_wave_2_databases.ps1",
        "04_agent_jobs.ps1",
        "05_finalize_verify.ps1",
    ]

    sec = (tmp_path / "01_security_logins.ps1").read_text(encoding="utf-8")
    assert "Copy-DbaLogin" in sec
    assert "Copy-DbaServerRole" in sec
    assert "Repair-DbaDbOrphanUser" in sec
    assert "[switch]$TrustServerCertificate" in sec
    assert "Set-DbatoolsConfig -FullName sql.connection.trustcert -Value $true" in sec
    assert "'CORP\\svc_retail_app'" in sec
    assert "legacy_unused_login" in sec  # noted in comment as skipped disabled login

    srv = (tmp_path / "02_server_objects.ps1").read_text(encoding="utf-8")
    assert "Get-DbaSpConfigure" in srv
    assert "Copy-DbaSpConfigure" in srv
    assert "Copy-DbaCredential" in srv
    assert "-Name $credentialsToCopy" in srv
    assert "-Credential $credentialsToCopy" not in srv
    assert "Copy-DbaLinkedServer" in srv
    assert "[switch]$ExcludeSecrets" in srv
    # max server memory (MB) must NOT be blindly copied to target
    assert "'max server memory (MB)'" not in srv.split("$spConfigOptions =")[1].split("if ($spConfigOptions")[0]

    w1 = (tmp_path / "03_wave_1_databases.ps1").read_text(encoding="utf-8")
    assert "Backup-DbaDatabase" in w1
    assert "Restore-DbaDatabase" in w1
    assert "-NoRecovery" in w1
    assert "-Continue" in w1
    assert "-Recover" in w1
    # Backup-DbaDatabase does NOT have -WithNorecovery in dbatools 2.x; tail-log must use T-SQL via Invoke-DbaQuery
    assert "-WithNorecovery" not in w1
    assert "SET SINGLE_USER WITH ROLLBACK IMMEDIATE" in w1
    assert "BACKUP LOG [" in w1
    assert "WITH NORECOVERY, COMPRESSION, CHECKSUM" in w1
    assert "RESTORE VERIFYONLY FROM DISK = @BackupFile WITH CHECKSUM" in w1
    assert "-SqlParameter @{ BackupFile = $tailLogFile }" in w1
    assert "'standalone_crm'" in w1

    w2 = (tmp_path / "03_wave_2_databases.ps1").read_text(encoding="utf-8")
    assert "'retail_reporting'" in w2
    assert "-Type Diff" in w2  # SIMPLE recovery cutover path
    assert "SET READ_ONLY WITH ROLLBACK IMMEDIATE" in w2
    assert "SET READ_WRITE" in w2
    assert "-WithNorecovery" not in w2

    agent = (tmp_path / "04_agent_jobs.ps1").read_text(encoding="utf-8")
    assert "Copy-DbaAgentOperator" in agent
    assert "Copy-DbaAgentJobCategory" in agent
    assert "Copy-DbaAgentSchedule" in agent
    assert "Copy-DbaAgentJob" in agent
    assert "-DisableOnDestination" in agent
    assert "-Disabled" in agent
    assert "Get-DbaAgentJob @destConnParams -Job $agentJobs" in agent
    assert "'Hourly_Billing_Reconcile'" in agent

    fin = (tmp_path / "05_finalize_verify.ps1").read_text(encoding="utf-8")
    assert "DBCC CHECKDB" in fin
    assert "DATA_PURITY" in fin
    assert "sp_updatestats" in fin
    assert "Get-DbaDbCompatibility" in fin
    assert "Set-DbaDbCompatibility" in fin
    assert '"Version$TargetCompatibilityLevel"' in fin
    assert "Get-DbaDbOrphanUser" in fin


def test_backup_restore_strategy_uses_copy_dbadatabase(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan, tmp_path: Path
) -> None:
    direct_plan = replace(
        approved_plan,
        waves=(
            replace(approved_plan.waves[0], strategy="backup_restore"),
            approved_plan.waves[1],
        ),
    )
    generate_all_scripts(sample_inventory, direct_plan, tmp_path)
    w1 = (tmp_path / "03_wave_1_databases.ps1").read_text(encoding="utf-8")
    # Start-DbaMigration does not accept -Database; Copy-DbaDatabase is the valid dbatools 2.x cmdlet
    assert "Copy-DbaDatabase" in w1
    assert "Start-DbaMigration" not in w1
    assert "-Database $waveDatabases" in w1
    assert "-BackupRestore" in w1
    assert "-WithReplace" in w1


def test_mixed_case_wave_plan_generates_canonical_database_names(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan, tmp_path: Path
) -> None:
    mixed_plan = replace(
        approved_plan,
        waves=(
            replace(approved_plan.waves[0], databases=("Standalone_CRM",)),
            replace(
                approved_plan.waves[1],
                databases=("RETAIL_AUDIT", "Retail_Billing", "Retail_Core", "Retail_Reporting"),
            ),
        ),
    )
    generate_all_scripts(sample_inventory, mixed_plan, tmp_path)
    w1 = (tmp_path / "03_wave_1_databases.ps1").read_text(encoding="utf-8")
    w2 = (tmp_path / "03_wave_2_databases.ps1").read_text(encoding="utf-8")
    assert "'standalone_crm'" in w1
    assert "'retail_core'" in w2
    assert "'retail_reporting'" in w2


def test_cli_end_to_end_workflow(tmp_path: Path) -> None:
    draft_path = tmp_path / "draft_waves.yml"
    graph_path = tmp_path / "deps.mmd"
    out_dir = tmp_path / "scripts"

    # 1. plan
    rc = cli_main(
        [
            "plan",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--target",
            "sql-dst-01.corp.example",
            "--backup-share",
            r"\\nas-backup-01.corp.example\sql_migrations\sql-src-01",
            "--output",
            str(draft_path),
        ]
    )
    assert rc == 0
    assert draft_path.exists()

    # 2. validate unapproved draft fails without --allow-unapproved
    rc_unapproved = cli_main(
        [
            "validate",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(draft_path),
        ]
    )
    assert rc_unapproved == 2

    # 3. validate approved example waves passes
    rc_approved = cli_main(
        [
            "validate",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(EXAMPLE_WAVES_PATH),
        ]
    )
    assert rc_approved == 0

    # 4. graph export
    rc_graph = cli_main(
        [
            "graph",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(EXAMPLE_WAVES_PATH),
            "--output",
            str(graph_path),
        ]
    )
    assert rc_graph == 0
    assert "flowchart LR" in graph_path.read_text(encoding="utf-8")

    # 5. generate scripts from approved plan
    rc_gen = cli_main(
        [
            "generate",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(EXAMPLE_WAVES_PATH),
            "--output-dir",
            str(out_dir),
        ]
    )
    assert rc_gen == 0
    assert len(list(out_dir.glob("*.ps1"))) == 6
