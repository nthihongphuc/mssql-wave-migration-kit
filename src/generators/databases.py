"""Generator for per-wave 03_wave_<N>_databases.ps1 migration scripts."""

from __future__ import annotations

from pathlib import Path

from src.estimator import estimate_wave
from src.generators.base import (
    GeneratorContext,
    build_ps_script,
    ps_comment_safe,
    ps_quote,
    ps_string_array,
)
from src.models import WaveDefinition


def _build_wave_script(ctx: GeneratorContext, wave: WaveDefinition) -> str:
    canonical_dbs = [ctx.inventory.canonical_database_name(db) or db for db in wave.databases]
    db_map = ctx.inventory.database_map
    full_log_dbs = [db for db in canonical_dbs if db_map[db].recovery_model in {"FULL", "BULK_LOGGED"}]
    simple_dbs = [db for db in canonical_dbs if db_map[db].recovery_model == "SIMPLE"]
    source_readonly_dbs = [db for db in canonical_dbs if db_map[db].is_read_only]

    wave_est = estimate_wave(ctx.inventory, wave, profile=ctx.throughput_profile)
    sla_status = "PASS" if wave_est.fits_window else "BREACH"
    eta_summary = ps_comment_safe(
        f"Pre-Stage (Online): {wave_est.prestage_minutes:.1f} min | "
        f"Cutover Downtime ETA: {wave_est.cutover_downtime_minutes:.1f} min "
        f"(SLA {wave_est.maintenance_window_minutes:.0f} min: {sla_status}) | "
        f"Post-Cutover Validation: {wave_est.post_cutover_validation_minutes:.1f} min "
        f"[streams={wave_est.parallel_streams_used}, size={wave_est.total_size_gb:.1f} GB]"
    )

    body: list[str] = [
        f"# Wave {wave.wave_number}: {ps_comment_safe(wave.name)}",
        f"# Strategy           : {ps_comment_safe(wave.strategy)}",
        f"# Maintenance Window : {ps_comment_safe(wave.maintenance_window_utc)}",
        f"# Databases          : {ps_comment_safe(', '.join(canonical_dbs))}",
        f"# Cutover ETA        : {eta_summary}",
        "",
        "Write-Host \"[Preflight] Checking backup share path '$BackupShare'...\" -ForegroundColor Yellow",
        "if (-not (Test-Path -LiteralPath $BackupShare)) {",
        "    throw \"Backup share '$BackupShare' is not accessible from the execution host.\"",
        "}",
        "",
        f"$waveDatabases = {ps_string_array(canonical_dbs)}",
        f"$logShippableDatabases = {ps_string_array(full_log_dbs)}",
        f"$simpleRecoveryDatabases = {ps_string_array(simple_dbs)}",
        f"$sourceReadOnlyDatabases = {ps_string_array(source_readonly_dbs)}",
        f"$waveBackupDir = Join-Path -Path $BackupShare -ChildPath {ps_quote(f'wave_{wave.wave_number}')}",
        "if (-not (Test-Path -LiteralPath $waveBackupDir)) {",
        "    New-Item -ItemType Directory -Path $waveBackupDir -Force | Out-Null",
        "}",
        "",
    ]

    if wave.strategy == "backup_restore":
        body.extend(
            [
                "# Direct backup/restore cutover via Copy-DbaDatabase (single maintenance window)",
                "if ($Phase -in @('Cutover', 'All')) {",
                "    if ($PSCmdlet.ShouldProcess($DestinationInstance, \"Migrate $($waveDatabases.Count) wave database(s) via Copy-DbaDatabase\")) {",
                "        Write-Host '[Cutover] Running Copy-DbaDatabase (BackupRestore with compression, checksum, verify)...' -ForegroundColor Yellow",
                "        Copy-DbaDatabase @copyConnParams `",
                "            -Database $waveDatabases `",
                "            -BackupRestore `",
                "            -SharedPath $waveBackupDir `",
                "            -AdvancedBackupParams @{ CompressBackup = $true; Checksum = $true; Verify = $true } `",
                "            -WithReplace `",
                "            -EnableException",
                "        Write-Host '[Cutover] Wave databases restored online on destination.' -ForegroundColor Green",
                "    }",
                "",
                "    foreach ($dbName in $waveDatabases) {",
                "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", 'Verify ONLINE state and repair orphan users')) {",
                "            $destDb = Get-DbaDatabase @destConnParams -Database $dbName -EnableException",
                "            if ($null -eq $destDb -or ($destDb.Status -notmatch '\\bNormal\\b') -or (-not $destDb.IsAccessible)) {",
                "                $stateText = if ($null -eq $destDb) { 'MISSING' } else { \"Status='$($destDb.Status)', IsAccessible='$($destDb.IsAccessible)'\" }",
                "                throw \"Database [$dbName] on $DestinationInstance is not ONLINE/accessible ($stateText).\"",
                "            }",
                "            Repair-DbaDbOrphanUser @destConnParams -Database $dbName -EnableException",
                "        }",
                "    }",
                "} else {",
                "    Write-Host \"[Info] Strategy is 'backup_restore'; run with -Phase Cutover during the maintenance window.\" -ForegroundColor Cyan",
                "}",
            ]
        )
    else:
        body.extend(
            [
                "# Phase 1: SEED (Compressed FULL backup with CHECKSUM/VERIFY -> Restore WITH NORECOVERY on destination)",
                "if ($Phase -in @('Seed', 'All')) {",
                "    foreach ($dbName in $waveDatabases) {",
                "        $safeDirName = (($dbName -replace '[\\\\/:*?\"<>|]', '_') -replace '\\.\\.', '_')",
                "        $dbSeedDir = Join-Path -Path $waveBackupDir -ChildPath $safeDirName",
                "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", 'Seed FULL backup and restore WITH NORECOVERY')) {",
                "            if (-not (Test-Path -LiteralPath $dbSeedDir)) {",
                "                New-Item -ItemType Directory -Path $dbSeedDir -Force | Out-Null",
                "            }",
                "            Write-Host \"[Seed] Taking compressed FULL backup of [$dbName]...\" -ForegroundColor Yellow",
                "            $backupResult = Backup-DbaDatabase @sourceConnParams `",
                "                -Database $dbName `",
                "                -Path $dbSeedDir `",
                "                -Type Full `",
                "                -CompressBackup `",
                "                -Checksum `",
                "                -Verify `",
                "                -EnableException",
                "",
                "            Write-Host \"[Seed] Restoring [$dbName] on destination WITH NORECOVERY...\" -ForegroundColor Yellow",
                "            $backupResult | Restore-DbaDatabase @destConnParams `",
                "                -DatabaseName $dbName `",
                "                -NoRecovery `",
                "                -WithReplace `",
                "                -EnableException",
                "        }",
                "    }",
                "}",
                "",
                "# Phase 2: LOGSYNC (Incremental transaction log shipping for FULL/BULK_LOGGED databases)",
                "if ($Phase -in @('LogSync', 'All')) {",
                "    foreach ($dbName in $logShippableDatabases) {",
                "        $safeDirName = (($dbName -replace '[\\\\/:*?\"<>|]', '_') -replace '\\.\\.', '_')",
                "        $dbRootDir = Join-Path -Path $waveBackupDir -ChildPath $safeDirName",
                "        $dbLogDir = Join-Path -Path $dbRootDir -ChildPath 'logs'",
                "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", 'Backup and restore transaction log WITH NORECOVERY (-Continue)')) {",
                "            $destState = Get-DbaDatabase @destConnParams -Database $dbName -EnableException",
                "            $stateText = if ($null -eq $destState) { 'MISSING' } else { [string]$destState.Status }",
                "            if ($stateText -notmatch 'Restoring') {",
                "                throw \"Database [$dbName] on $DestinationInstance must be in RESTORING state before LogSync (found '$stateText'). Run -Phase Seed first.\"",
                "            }",
                "            if (-not (Test-Path -LiteralPath $dbLogDir)) {",
                "                New-Item -ItemType Directory -Path $dbLogDir -Force | Out-Null",
                "            }",
                "            Write-Host \"[LogSync] Shipping verified transaction log for [$dbName]...\" -ForegroundColor Yellow",
                "            $logBackup = Backup-DbaDatabase @sourceConnParams `",
                "                -Database $dbName `",
                "                -Path $dbLogDir `",
                "                -Type Log `",
                "                -CompressBackup `",
                "                -Checksum `",
                "                -Verify `",
                "                -EnableException",
                "",
                "            $logBackup | Restore-DbaDatabase @destConnParams `",
                "                -DatabaseName $dbName `",
                "                -Continue `",
                "                -NoRecovery `",
                "                -EnableException",
                "        }",
                "    }",
                "    if ($simpleRecoveryDatabases.Count -gt 0) {",
                "        Write-Host \"[LogSync] Skipping SIMPLE recovery database(s) ($($simpleRecoveryDatabases -join ', ')); use Differential backup at Cutover.\" -ForegroundColor Cyan",
                "    }",
                "}",
                "",
                "# Phase 3: CUTOVER (Quiesce source, apply verified tail-log/DIFF with -Continue -NoRecovery, then recover wave atomically)",
                "if ($Phase -in @('Cutover', 'All')) {",
                "    # Step 3a: Tail-log backup (T-SQL SET SINGLE_USER WITH ROLLBACK IMMEDIATE + BACKUP LOG ... WITH NORECOVERY) & restore for FULL/BULK_LOGGED DBs",
                "    foreach ($dbName in $logShippableDatabases) {",
                "        $safeDirName = (($dbName -replace '[\\\\/:*?\"<>|]', '_') -replace '\\.\\.', '_')",
                "        $dbRootDir = Join-Path -Path $waveBackupDir -ChildPath $safeDirName",
                "        $dbCutoverDir = Join-Path -Path $dbRootDir -ChildPath 'cutover'",
                "        if ($PSCmdlet.ShouldProcess(\"$SourceInstance -> $DestinationInstance/$dbName\", 'Quiesce source (SINGLE_USER), take tail-log WITH NORECOVERY, and apply with -Continue -NoRecovery')) {",
                "            $destState = Get-DbaDatabase @destConnParams -Database $dbName -EnableException",
                "            $stateText = if ($null -eq $destState) { 'MISSING' } else { [string]$destState.Status }",
                "            if ($stateText -notmatch 'Restoring') {",
                "                throw \"Database [$dbName] on $DestinationInstance must be in RESTORING state before Cutover (found '$stateText').\"",
                "            }",
                "            if (-not (Test-Path -LiteralPath $dbCutoverDir)) {",
                "                New-Item -ItemType Directory -Path $dbCutoverDir -Force | Out-Null",
                "            }",
                "            $safeDb = $dbName.Replace(']', ']]')",
                "            $tailLogFile = Join-Path -Path $dbCutoverDir -ChildPath ('{0}_taillog_{1}.trn' -f $safeDirName, $timestamp)",
                "            Write-Host \"[Cutover] Quiescing [$dbName] and taking T-SQL tail-log backup WITH NORECOVERY...\" -ForegroundColor Yellow",
                "            $tailLogSql = @(",
                "                'USE [master];',",
                "                ('ALTER DATABASE [' + $safeDb + '] SET SINGLE_USER WITH ROLLBACK IMMEDIATE;'),",
                "                ('BACKUP LOG [' + $safeDb + '] TO DISK = @BackupFile WITH NORECOVERY, COMPRESSION, CHECKSUM, FORMAT, INIT, STATS = 10;')",
                "            ) -join \"`n\"",
                "            Invoke-DbaQuery @sourceConnParams `",
                "                -Database 'master' `",
                "                -Query $tailLogSql `",
                "                -SqlParameter @{ BackupFile = $tailLogFile } `",
                "                -QueryTimeout 0 `",
                "                -EnableException",
                "",
                "            Write-Host \"[Cutover] Verifying tail-log checksum from destination for [$dbName]...\" -ForegroundColor Yellow",
                "            Invoke-DbaQuery @destConnParams `",
                "                -Database 'master' `",
                "                -Query 'RESTORE VERIFYONLY FROM DISK = @BackupFile WITH CHECKSUM;' `",
                "                -SqlParameter @{ BackupFile = $tailLogFile } `",
                "                -QueryTimeout 0 `",
                "                -EnableException",
                "",
                "            Write-Host \"[Cutover] Applying tail-log for [$dbName] onto destination (-Continue -NoRecovery)...\" -ForegroundColor Yellow",
                "            Restore-DbaDatabase @destConnParams `",
                "                -Path $tailLogFile `",
                "                -DatabaseName $dbName `",
                "                -Continue `",
                "                -NoRecovery `",
                "                -EnableException",
                "        }",
                "    }",
                "",
                "    # Step 3b: Freeze source writes (READ_ONLY) and apply final verified DIFFERENTIAL for SIMPLE recovery DBs",
                "    foreach ($dbName in $simpleRecoveryDatabases) {",
                "        $safeDirName = (($dbName -replace '[\\\\/:*?\"<>|]', '_') -replace '\\.\\.', '_')",
                "        $dbRootDir = Join-Path -Path $waveBackupDir -ChildPath $safeDirName",
                "        $dbCutoverDir = Join-Path -Path $dbRootDir -ChildPath 'cutover'",
                "        if ($PSCmdlet.ShouldProcess(\"$SourceInstance -> $DestinationInstance/$dbName\", 'Freeze SIMPLE DB READ_ONLY on source, take final DIFF, and apply with -Continue -NoRecovery')) {",
                "            $destState = Get-DbaDatabase @destConnParams -Database $dbName -EnableException",
                "            $stateText = if ($null -eq $destState) { 'MISSING' } else { [string]$destState.Status }",
                "            if ($stateText -notmatch 'Restoring') {",
                "                throw \"Database [$dbName] on $DestinationInstance must be in RESTORING state before Cutover (found '$stateText').\"",
                "            }",
                "            if (-not (Test-Path -LiteralPath $dbCutoverDir)) {",
                "                New-Item -ItemType Directory -Path $dbCutoverDir -Force | Out-Null",
                "            }",
                "            $safeDb = $dbName.Replace(']', ']]')",
                "            Write-Host \"[Cutover] Setting source SIMPLE database [$dbName] to READ_ONLY WITH ROLLBACK IMMEDIATE...\" -ForegroundColor Yellow",
                "            Invoke-DbaQuery @sourceConnParams `",
                "                -Database 'master' `",
                "                -Query ('ALTER DATABASE [' + $safeDb + '] SET READ_ONLY WITH ROLLBACK IMMEDIATE;') `",
                "                -QueryTimeout 0 `",
                "                -EnableException",
                "",
                "            Write-Host \"[Cutover] Taking final DIFFERENTIAL backup of SIMPLE recovery database [$dbName]...\" -ForegroundColor Yellow",
                "            $diffBackup = Backup-DbaDatabase @sourceConnParams `",
                "                -Database $dbName `",
                "                -Path $dbCutoverDir `",
                "                -Type Diff `",
                "                -CompressBackup `",
                "                -Checksum `",
                "                -Verify `",
                "                -EnableException",
                "",
                "            Write-Host \"[Cutover] Applying final DIFFERENTIAL for [$dbName] (-Continue -NoRecovery)...\" -ForegroundColor Yellow",
                "            $diffBackup | Restore-DbaDatabase @destConnParams `",
                "                -DatabaseName $dbName `",
                "                -Continue `",
                "                -NoRecovery `",
                "                -EnableException",
                "        }",
                "    }",
                "",
                "    # Step 3c: Bring all wave databases ONLINE together (-Recover) once all cutover backups have applied cleanly",
                "    foreach ($dbName in $waveDatabases) {",
                "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", 'Recover database ONLINE (Restore-DbaDatabase -Recover)')) {",
                "            Write-Host \"[Cutover] Recovering [$dbName] ONLINE on destination...\" -ForegroundColor Yellow",
                "            Restore-DbaDatabase @destConnParams `",
                "                -DatabaseName $dbName `",
                "                -Recover `",
                "                -EnableException",
                "            if (($dbName -in $simpleRecoveryDatabases) -and ($dbName -notin $sourceReadOnlyDatabases)) {",
                "                $safeDb = $dbName.Replace(']', ']]')",
                "                Write-Host \"[Cutover] Restoring READ_WRITE mode on destination database [$dbName]...\" -ForegroundColor Yellow",
                "                Invoke-DbaQuery @destConnParams `",
                "                    -Database 'master' `",
                "                    -Query ('ALTER DATABASE [' + $safeDb + '] SET READ_WRITE;') `",
                "                    -QueryTimeout 0 `",
                "                    -EnableException",
                "            }",
                "        }",
                "    }",
                "",
                "    # Step 3d: Post-cutover immediate ONLINE verification & orphan user repair",
                "    foreach ($dbName in $waveDatabases) {",
                "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", 'Verify ONLINE state and repair orphan users')) {",
                "            $destDb = Get-DbaDatabase @destConnParams -Database $dbName -EnableException",
                "            if ($null -eq $destDb -or ($destDb.Status -notmatch '\\bNormal\\b') -or (-not $destDb.IsAccessible)) {",
                "                $stateText = if ($null -eq $destDb) { 'MISSING' } else { \"Status='$($destDb.Status)', IsAccessible='$($destDb.IsAccessible)'\" }",
                "                throw \"Database [$dbName] on $DestinationInstance is not ONLINE/accessible ($stateText).\"",
                "            }",
                "            Repair-DbaDbOrphanUser @destConnParams -Database $dbName -EnableException",
                "        }",
                "    }",
                "}",
            ]
        )

    return build_ps_script(
        title=f"Step 03 (Wave {wave.wave_number}) - Database Migration: {wave.name}",
        description=(
            f"Executes phased database migration for Wave {wave.wave_number} ({wave.name}) using "
            f"strategy '{wave.strategy}'. Defaults to -Phase Seed for safety."
        ),
        script_filename=f"03_wave_{wave.wave_number}_databases",
        ctx=ctx,
        require_backup_share=True,
        extra_params=[
            "    [Parameter()]\n    [ValidateSet('Seed', 'LogSync', 'Cutover', 'All')]\n    [string]$Phase = 'Seed'"
        ],
        body_lines=body,
    )


def generate_wave_database_scripts(ctx: GeneratorContext, output_dir: str | Path) -> list[Path]:
    """Generate one 03_wave_<N>_databases.ps1 script per approved migration wave."""
    written: list[Path] = []
    out_path = Path(output_dir)
    for wave in sorted(ctx.plan.waves, key=lambda w: w.wave_number):
        script = _build_wave_script(ctx, wave)
        target_path = out_path / f"03_wave_{wave.wave_number}_databases.ps1"
        target_path.write_text(script, encoding="utf-8")
        written.append(target_path)
    return written
