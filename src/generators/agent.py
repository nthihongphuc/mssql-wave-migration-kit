"""Generator for 04_agent_jobs.ps1 (SQL Agent jobs copied DISABLED by default)."""

from __future__ import annotations

from pathlib import Path

from src.generators.base import GeneratorContext, build_ps_script, ps_string_array


def generate_agent_jobs_script(ctx: GeneratorContext, output_dir: str | Path) -> Path:
    """Generate 04_agent_jobs.ps1 copying Agent prerequisites and forcing copied jobs DISABLED."""
    migrated_dbs_lower = {
        (ctx.inventory.canonical_database_name(db) or db).lower()
        for wave in ctx.plan.waves
        for db in wave.databases
    }
    relevant_jobs = [
        job
        for job in ctx.inventory.agent_jobs
        if not job.target_databases
        or any(tdb.lower() in migrated_dbs_lower or tdb.lower() == "master" for tdb in job.target_databases)
    ]
    job_names = [job.name for job in relevant_jobs]

    body: list[str] = [
        "# SAFETY GUARANTEE: All SQL Agent jobs are copied and forced DISABLED on destination by default.",
        "# Prerequisites (operators, custom job categories, shared schedules) are copied before jobs.",
        "# Never enable destination jobs until source jobs are disabled and cutover sign-off is complete.",
        f"$agentJobs = {ps_string_array(job_names)}",
        "",
        "if ($agentJobs.Count -eq 0) {",
        "    Write-Host '[Info] No SQL Agent jobs matched migrated databases; nothing to copy.' -ForegroundColor Yellow",
        "} else {",
        "    if ($PSCmdlet.ShouldProcess($DestinationInstance, 'Copy SQL Agent prerequisites (operators, custom job categories, shared schedules)')) {",
        "        Write-Host '[Step 1/3] Copying SQL Agent operators via Copy-DbaAgentOperator...' -ForegroundColor Yellow",
        "        Copy-DbaAgentOperator @copyConnParams -EnableException",
        "",
        "        Write-Host '[Step 1/3] Copying custom SQL Agent job categories via Copy-DbaAgentJobCategory...' -ForegroundColor Yellow",
        "        Copy-DbaAgentJobCategory @copyConnParams -EnableException",
        "",
        "        Write-Host '[Step 1/3] Copying shared SQL Agent schedules via Copy-DbaAgentSchedule...' -ForegroundColor Yellow",
        "        Copy-DbaAgentSchedule @copyConnParams -EnableException",
        "        Write-Host '[Step 1/3] SQL Agent prerequisites copied.' -ForegroundColor Green",
        "    }",
        "",
        "    if ($PSCmdlet.ShouldProcess($DestinationInstance, \"Copy $($agentJobs.Count) SQL Agent jobs in DISABLED state\")) {",
        "        Write-Host \"[Step 2/3] Copying $($agentJobs.Count) SQL Agent jobs via Copy-DbaAgentJob -DisableOnDestination...\" -ForegroundColor Yellow",
        "        Copy-DbaAgentJob @copyConnParams `",
        "            -Job $agentJobs `",
        "            -DisableOnDestination `",
        "            -EnableException",
        "",
        "        Write-Host '[Step 2/3] Enforcing -Disabled state on all copied destination jobs...' -ForegroundColor Yellow",
        "        Set-DbaAgentJob @destConnParams `",
        "            -Job $agentJobs `",
        "            -Disabled `",
        "            -EnableException | Out-Null",
        "",
        "        $unexpectedEnabled = @(",
        "            Get-DbaAgentJob @destConnParams -Job $agentJobs -EnableException |",
        "                Where-Object { $_.IsEnabled }",
        "        )",
        "        if ($unexpectedEnabled.Count -gt 0) {",
        "            $enabledNames = @($unexpectedEnabled | Select-Object -ExpandProperty Name) -join ', '",
        "            throw \"Safety abort: destination SQL Agent job(s) remained enabled: $enabledNames\"",
        "        }",
        "        Write-Host '[Step 2/3] All copied SQL Agent jobs verified DISABLED on destination.' -ForegroundColor Green",
        "    }",
        "",
        "    if ($EnableCopiedJobs) {",
        "        if ($PSCmdlet.ShouldProcess($DestinationInstance, \"ENABLE $($agentJobs.Count) SQL Agent jobs after cutover\")) {",
        "            Write-Host '[Step 3/3] Enabling destination SQL Agent jobs (explicit -EnableCopiedJobs requested)...' -ForegroundColor Yellow",
        "            Set-DbaAgentJob @destConnParams `",
        "                -Job $agentJobs `",
        "                -Enabled `",
        "                -EnableException | Out-Null",
        "            Write-Host '[Step 3/3] Destination SQL Agent jobs enabled.' -ForegroundColor Green",
        "        }",
        "    } else {",
        "        Write-Host '[Step 3/3] Destination SQL Agent jobs remain DISABLED (pass -EnableCopiedJobs only after cutover sign-off).' -ForegroundColor Cyan",
        "    }",
        "}",
    ]

    script = build_ps_script(
        title="Step 04 - Migrate SQL Agent Prerequisites & Jobs (Disabled by Default)",
        description=(
            "Copies SQL Agent operators, custom job categories, shared schedules, and inventoried SQL Agent jobs "
            "to the destination instance while enforcing a DISABLED state to prevent split-brain execution prior to cutover."
        ),
        script_filename="04_agent_jobs",
        ctx=ctx,
        extra_params=[
            "    [Parameter()]\n    [switch]$EnableCopiedJobs"
        ],
        body_lines=body,
    )

    target_path = Path(output_dir) / "04_agent_jobs.ps1"
    target_path.write_text(script, encoding="utf-8")
    return target_path
