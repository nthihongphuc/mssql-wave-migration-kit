"""Generator for 01_security_logins.ps1 (logins, custom server roles, orphan user check)."""

from __future__ import annotations

from pathlib import Path

from src.generators.base import GeneratorContext, build_ps_script, ps_comment_safe, ps_string_array


def generate_security_script(ctx: GeneratorContext, output_dir: str | Path) -> Path:
    """Generate 01_security_logins.ps1 using Copy-DbaLogin and Repair-DbaDbOrphanUser."""
    active_logins = [l.name for l in ctx.inventory.logins if not l.is_disabled]
    disabled_logins = [l.name for l in ctx.inventory.logins if l.is_disabled]
    custom_roles = list(ctx.inventory.custom_server_roles)

    body: list[str] = [
        "# Active user logins inventoried from source (system logins excluded by design)",
        f"$targetLogins = {ps_string_array(active_logins)}",
        "",
    ]

    if disabled_logins:
        body.append(
            f"# Disabled source logins skipped by default ({len(disabled_logins)}): "
            + ps_comment_safe(", ".join(disabled_logins))
        )
        body.append("# Review with security before copying legacy disabled accounts.")
        body.append("")

    body.extend(
        [
            "if ($targetLogins.Count -gt 0) {",
            "    if ($PSCmdlet.ShouldProcess($DestinationInstance, \"Copy $($targetLogins.Count) SQL/Windows logins preserving SIDs and hashes\")) {",
            "        Write-Host \"[Step 1/3] Copying $($targetLogins.Count) logins via Copy-DbaLogin (idempotent; omits -Force to avoid dropping active logins)...\" -ForegroundColor Yellow",
            "        Copy-DbaLogin @copyConnParams `",
            "            -Login $targetLogins `",
            "            -ExcludeSystemLogins `",
            "            -EnableException",
            "        Write-Host '[Step 1/3] Logins copied successfully.' -ForegroundColor Green",
            "    }",
            "} else {",
            "    Write-Host '[Step 1/3] No active user logins listed in inventory; skipping Copy-DbaLogin.' -ForegroundColor Yellow",
            "}",
            "",
        ]
    )

    if custom_roles:
        body.extend(
            [
                f"$customServerRoles = {ps_string_array(custom_roles)}",
                "if ($PSCmdlet.ShouldProcess($DestinationInstance, \"Copy custom server roles and server-level permissions\")) {",
                "    Write-Host \"[Step 2/3] Copying $($customServerRoles.Count) custom server roles via Copy-DbaServerRole...\" -ForegroundColor Yellow",
                "    Copy-DbaServerRole @copyConnParams `",
                "        -ServerRole $customServerRoles `",
                "        -EnableException",
                "    Write-Host '[Step 2/3] Custom server roles copied successfully.' -ForegroundColor Green",
                "}",
                "",
            ]
        )
    else:
        body.extend(
            [
                "Write-Host '[Step 2/3] No custom server roles in inventory; skipping Copy-DbaServerRole.' -ForegroundColor Yellow",
                "",
            ]
        )

    migrated_dbs = [
        ctx.inventory.canonical_database_name(db) or db
        for wave in sorted(ctx.plan.waves, key=lambda w: w.wave_number)
        for db in wave.databases
    ]
    body.extend(
        [
            "# Optional post-restore orphan user repair (safe no-op if DBs are not yet online)",
            f"$migratedDatabases = {ps_string_array(migrated_dbs)}",
            "if ($RepairOrphanUsers) {",
            "    foreach ($dbName in $migratedDatabases) {",
            "        $existing = Get-DbaDatabase @destConnParams -Database $dbName -ErrorAction SilentlyContinue",
            "        if ($null -ne $existing -and ($existing.Status -match '\\bNormal\\b') -and $existing.IsAccessible) {",
            "            if ($PSCmdlet.ShouldProcess(\"$DestinationInstance/$dbName\", 'Repair orphaned database users')) {",
            "                Write-Host \"[Step 3/3] Checking/repairing orphan users in [$dbName]...\" -ForegroundColor Yellow",
            "                Repair-DbaDbOrphanUser @destConnParams -Database $dbName -EnableException",
            "            }",
            "        }",
            "    }",
            "} else {",
            "    Write-Host '[Step 3/3] Orphan user repair deferred (pass -RepairOrphanUsers or run 05_finalize_verify.ps1 after restore).' -ForegroundColor Cyan",
            "}",
        ]
    )

    script = build_ps_script(
        title="Step 01 - Migrate SQL Server Logins & Server Roles",
        description=(
            "Copies inventoried user logins (preserving SIDs and password hashes without exposing plaintext) "
            "and custom server roles from source to destination using dbatools."
        ),
        script_filename="01_security_logins",
        ctx=ctx,
        extra_params=[
            "    [Parameter()]\n    [switch]$RepairOrphanUsers"
        ],
        body_lines=body,
    )

    target_path = Path(output_dir) / "01_security_logins.ps1"
    target_path.write_text(script, encoding="utf-8")
    return target_path
