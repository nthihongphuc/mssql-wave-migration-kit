"""Generator for 05_finalize_verify.ps1 (DBCC CHECKDB, UPDATE STATISTICS, compat & orphan checks)."""

from __future__ import annotations

from pathlib import Path

from src.generators.base import GeneratorContext, build_ps_script, ps_string_array


def generate_finalize_script(ctx: GeneratorContext, output_dir: str | Path) -> Path:
    """Generate 05_finalize_verify.ps1 for post-cutover integrity, stats, compat, and orphan verification."""
    migrated_dbs = [
        ctx.inventory.canonical_database_name(db) or db
        for wave in sorted(ctx.plan.waves, key=lambda w: w.wave_number)
        for db in wave.databases
    ]

    body: list[str] = [
        f"$migratedDatabases = {ps_string_array(migrated_dbs)}",
        "$verificationResults = [System.Collections.Generic.List[object]]::new()",
        "",
        "foreach ($dbName in $migratedDatabases) {",
        "    Write-Host \"--- Verifying [$dbName] on $DestinationInstance ---\" -ForegroundColor Cyan",
        "    $dbObj = Get-DbaDatabase @destConnParams -Database $dbName -EnableException",
        "    if ($null -eq $dbObj -or ($dbObj.Status -notmatch '\\bNormal\\b') -or (-not $dbObj.IsAccessible)) {",
        "        $stateText = if ($null -eq $dbObj) { 'MISSING' } else { \"Status=$($dbObj.Status), IsAccessible=$($dbObj.IsAccessible)\" }",
        "        throw \"Database [$dbName] is not ONLINE/accessible ($stateText).\"",
        "    }",
        "",
        "    # 1. Integrity verification: DBCC CHECKDB WITH DATA_PURITY",
        "    if (-not $SkipCheckDb) {",
        "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", 'Execute DBCC CHECKDB WITH DATA_PURITY')) {",
        "            Write-Host \"[Verify 1/4] Running DBCC CHECKDB on [$dbName]...\" -ForegroundColor Yellow",
        "            $safeDb = $dbName.Replace(']', ']]')",
        "            $checkDbSql = 'DBCC CHECKDB ([' + $safeDb + ']) WITH NO_INFOMSGS, ALL_ERRORMSGS, DATA_PURITY;'",
        "            Invoke-DbaQuery @destConnParams `",
        "                -Database 'master' `",
        "                -Query $checkDbSql `",
        "                -QueryTimeout 0 `",
        "                -EnableException",
        "        }",
        "    }",
        "",
        "    # 2. Refresh statistics after engine/version migration",
        "    if (-not $SkipUpdateStats) {",
        "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", 'Execute UPDATE STATISTICS (sp_updatestats)')) {",
        "            Write-Host \"[Verify 2/4] Updating statistics on [$dbName]...\" -ForegroundColor Yellow",
        "            Invoke-DbaQuery @destConnParams `",
        "                -Database $dbName `",
        "                -Query 'EXEC sp_updatestats;' `",
        "                -QueryTimeout 0 `",
        "                -EnableException",
        "        }",
        "    }",
        "",
        "    # 3. Compatibility level audit (upgrade only when explicitly requested to control plan regressions)",
        "    $compat = Get-DbaDbCompatibility @destConnParams -Database $dbName -EnableException",
        "    $currentCompatInt = [int](([string]$compat.Compatibility) -replace '^Version', '')",
        "    if ($TargetCompatibilityLevel -gt 0 -and $currentCompatInt -lt $TargetCompatibilityLevel) {",
        "        $targetCompatEnum = \"Version$TargetCompatibilityLevel\"",
        "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", \"Upgrade compatibility level to $targetCompatEnum\")) {",
        "            Write-Host \"[Verify 3/4] Upgrading [$dbName] compatibility level from $currentCompatInt to $targetCompatEnum...\" -ForegroundColor Yellow",
        "            Set-DbaDbCompatibility @destConnParams `",
        "                -Database $dbName `",
        "                -Compatibility $targetCompatEnum `",
        "                -EnableException | Out-Null",
        "            $compat = Get-DbaDbCompatibility @destConnParams -Database $dbName -EnableException",
        "        }",
        "    }",
        "",
        "    # 4. Orphaned user audit & optional repair",
        "    $orphans = @(Get-DbaDbOrphanUser @destConnParams -Database $dbName -EnableException)",
        "    if ($orphans.Count -gt 0 -and $RepairOrphanUsers) {",
        "        if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", \"Repair $($orphans.Count) orphaned users\")) {",
        "            Repair-DbaDbOrphanUser @destConnParams -Database $dbName -EnableException",
        "            $orphans = @(Get-DbaDbOrphanUser @destConnParams -Database $dbName -EnableException)",
        "        }",
        "    }",
        "",
        "    $verificationResults.Add([PSCustomObject]@{",
        "        Database           = $dbName",
        "        Status             = $dbObj.Status",
        "        RecoveryModel      = $dbObj.RecoveryModel",
        "        PageVerify         = $dbObj.PageVerify",
        "        CompatibilityLevel = [string]$compat.Compatibility",
        "        OrphanUserCount    = $orphans.Count",
        "        VerifiedAtUtc      = (Get-Date).ToUniversalTime().ToString('o')",
        "    })",
        "}",
        "",
        "$reportPath = Join-Path -Path $LogDirectory -ChildPath \"post_cutover_verification_$timestamp.csv\"",
        "$verificationResults | Export-Csv -Path $reportPath -NoTypeInformation -Encoding UTF8",
        "$verificationResults | Format-Table -AutoSize",
        "Write-Host \"[Summary] Verification report saved to $reportPath\" -ForegroundColor Green",
        "",
        "$remainingOrphans = @($verificationResults | Where-Object { $_.OrphanUserCount -gt 0 })",
        "if ($remainingOrphans.Count -gt 0) {",
        "    Write-Warning \"Orphaned users remain in $($remainingOrphans.Count) database(s). Re-run with -RepairOrphanUsers or inspect manually.\"",
        "}",
    ]

    script = build_ps_script(
        title="Step 05 - Post-Cutover Finalization & Integrity Verification",
        description=(
            "Runs DBCC CHECKDB WITH DATA_PURITY, refreshes statistics (UPDATE STATISTICS / sp_updatestats), "
            "audits compatibility levels and orphan users, and exports a CSV verification report for Go/No-Go sign-off."
        ),
        script_filename="05_finalize_verify",
        ctx=ctx,
        extra_params=[
            "    [Parameter()]\n    [ValidateSet(0, 100, 110, 120, 130, 140, 150, 160, 170)]\n    [int]$TargetCompatibilityLevel = 0",
            "    [Parameter()]\n    [switch]$RepairOrphanUsers",
            "    [Parameter()]\n    [switch]$SkipCheckDb",
            "    [Parameter()]\n    [switch]$SkipUpdateStats",
        ],
        body_lines=body,
    )

    target_path = Path(output_dir) / "05_finalize_verify.ps1"
    target_path.write_text(script, encoding="utf-8")
    return target_path
