"""Safety & static syntax verification tests for all generated dbatools PowerShell scripts."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import shutil
import subprocess
import pytest

from src.estimator import ThroughputProfile
from src.generators import generate_all_scripts
from src.generators.base import ps_comment_safe, ps_quote
from src.models import (
    AgentJobInfo,
    DatabaseInfo,
    InstanceMetadata,
    LoginInfo,
    MigrationPlan,
    ServerInventory,
    ValidationError,
    WaveDefinition,
)


FORBIDDEN_SECRET_PATTERNS = [
    re.compile(r"ConvertTo-SecureString\s+.*-AsPlainText", re.IGNORECASE),
    re.compile(r"(?:Password|Pwd)\s*=\s*['\"][^'\"]+['\"]", re.IGNORECASE),
    re.compile(r"-Password\s+['\"][^'\"]+['\"]", re.IGNORECASE),
    re.compile(r"SuperSecret|P@ssw0rd|Admin123", re.IGNORECASE),
]


def _check_ps_balanced_delimiters(script_text: str) -> tuple[bool, str]:
    """Verify balanced {}, (), and non-comment quotes across a PowerShell script."""
    in_block_comment = False
    brace_depth = 0
    paren_depth = 0

    for lineno, raw_line in enumerate(script_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if stripped.startswith("<#"):
            in_block_comment = True
            continue
        if in_block_comment:
            if stripped.endswith("#>"):
                in_block_comment = False
            continue
        if stripped.startswith("#"):
            continue

        in_single = False
        in_double = False
        i = 0
        n = len(raw_line)
        while i < n:
            ch = raw_line[i]
            if in_single:
                if ch == "'":
                    if i + 1 < n and raw_line[i + 1] == "'":
                        i += 2
                        continue
                    in_single = False
            elif in_double:
                if ch == "`" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    in_double = False
            else:
                if ch == "#":
                    break
                if ch == "'":
                    in_single = True
                elif ch == '"':
                    in_double = True
                elif ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    brace_depth -= 1
                    if brace_depth < 0:
                        return False, f"Unmatched '}}' at line {lineno}"
                elif ch == "(":
                    paren_depth += 1
                elif ch == ")":
                    paren_depth -= 1
                    if paren_depth < 0:
                        return False, f"Unmatched ')' at line {lineno}"
            i += 1

        if in_single:
            return False, f"Unclosed single quote on line {lineno}: {raw_line}"
        if in_double:
            return False, f"Unclosed double quote on line {lineno}: {raw_line}"

    if in_block_comment:
        return False, "Unclosed block comment <# ... #>"
    if brace_depth != 0:
        return False, f"Unbalanced curly braces: remaining depth={brace_depth}"
    if paren_depth != 0:
        return False, f"Unbalanced parentheses: remaining depth={paren_depth}"
    return True, "OK"


def test_all_generated_scripts_pass_safety_and_syntax_invariants(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan, tmp_path: Path
) -> None:
    scripts = generate_all_scripts(sample_inventory, approved_plan, tmp_path)
    assert len(scripts) >= 5

    for script_path in scripts:
        content = script_path.read_text(encoding="utf-8")

        # 1. Mandatory PowerShell strictness, logging, and -WhatIf support
        assert "#Requires -Version 5.1" in content, script_path.name
        assert "#Requires -Modules dbatools" in content, script_path.name
        assert "$ErrorActionPreference = 'Stop'" in content, script_path.name
        assert "Set-StrictMode -Version Latest" in content, script_path.name
        assert "SupportsShouldProcess = $true" in content, script_path.name
        assert "Start-Transcript" in content, script_path.name
        assert "Stop-Transcript" in content, script_path.name

        # 2. Zero hardcoded passwords or credentials
        for pattern in FORBIDDEN_SECRET_PATTERNS:
            assert not pattern.search(content), (
                f"Forbidden secret pattern matched in {script_path.name}: {pattern.pattern}"
            )

        # 3. Balanced braces, parentheses, and quotes
        ok, msg = _check_ps_balanced_delimiters(content)
        assert ok, f"Syntax balance check failed for {script_path.name}: {msg}"


def test_agent_jobs_script_enforces_disabled_by_default(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan, tmp_path: Path
) -> None:
    generate_all_scripts(sample_inventory, approved_plan, tmp_path)
    agent_script = (tmp_path / "04_agent_jobs.ps1").read_text(encoding="utf-8")

    assert "-DisableOnDestination" in agent_script
    assert "Set-DbaAgentJob @destConnParams `" in agent_script
    assert "-Disabled `" in agent_script
    assert "[switch]$EnableCopiedJobs" in agent_script
    assert "if ($EnableCopiedJobs)" in agent_script


def _find_powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _assert_powershell_ast_parses_cleanly(script_paths: list[Path]) -> None:
    """Parse generated .ps1 scripts with the real PowerShell AST parser when available."""
    ps_exe = _find_powershell()
    if ps_exe is None:
        pytest.skip("Neither 'pwsh' nor 'powershell' found on PATH for AST parsing.")

    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "$paths = @($input | Where-Object { $_.Trim() -ne '' }); "
        "if ($paths.Count -eq 0) { Write-Error 'No script paths provided to AST parser'; exit 1 }; "
        "$totalErrors = 0; "
        "foreach ($p in $paths) { "
        "  $tokens = $null; $errs = $null; "
        "  $ast = [System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$tokens, [ref]$errs); "
        "  if ($errs.Count -gt 0) { "
        "    foreach ($e in $errs) { Write-Error \"$($p): $($e.Extent.StartLineNumber):$($e.Extent.StartColumnNumber) $($e.Message)\" }; "
        "    $totalErrors += $errs.Count; "
        "  } "
        "} "
        "if ($totalErrors -gt 0) { exit 1 }"
    )
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
        input="\n".join(str(p) for p in script_paths) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"PowerShell AST parse failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def test_generated_scripts_pass_real_powershell_ast_parser(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan, tmp_path: Path
) -> None:
    phased_dir = tmp_path / "phased"
    phased_scripts = generate_all_scripts(sample_inventory, approved_plan, phased_dir)

    direct_plan = replace(
        approved_plan,
        waves=(
            replace(approved_plan.waves[0], strategy="backup_restore"),
            approved_plan.waves[1],
        ),
    )
    direct_dir = tmp_path / "direct"
    direct_scripts = generate_all_scripts(sample_inventory, direct_plan, direct_dir)

    _assert_powershell_ast_parses_cleanly(phased_scripts + direct_scripts)


def test_wave_scripts_embed_safe_cutover_eta_and_pass_ast_parser(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan, tmp_path: Path
) -> None:
    pass_dir = tmp_path / "sla_pass"
    pass_scripts = generate_all_scripts(sample_inventory, approved_plan, pass_dir)

    for wave_num in (1, 2):
        script_text = (pass_dir / f"03_wave_{wave_num}_databases.ps1").read_text(encoding="utf-8")
        eta_lines = [line.strip() for line in script_text.splitlines() if "# Cutover ETA" in line]
        assert len(eta_lines) == 1
        eta_line = eta_lines[0]
        assert eta_line.startswith("# Cutover ETA")
        assert "Pre-Stage (Online):" in eta_line
        assert "Cutover Downtime ETA:" in eta_line
        assert "SLA 60 min: PASS" in eta_line
        assert "Post-Cutover Validation:" in eta_line

    # Verify SLA BREACH ETA comment also stays strictly single-line and AST-valid
    breach_plan = replace(
        approved_plan,
        waves=(approved_plan.waves[0], replace(approved_plan.waves[1], strategy="backup_restore")),
    )
    breach_dir = tmp_path / "sla_breach"
    breach_scripts = generate_all_scripts(
        sample_inventory,
        breach_plan,
        breach_dir,
        throughput_profile=ThroughputProfile(maintenance_window_minutes=60.0),
    )
    w2_breach = (breach_dir / "03_wave_2_databases.ps1").read_text(encoding="utf-8")
    assert "SLA 60 min: BREACH" in w2_breach
    assert "Pre-Stage (Online): 0.0 min" in w2_breach

    for p in pass_scripts + breach_scripts:
        ok, msg = _check_ps_balanced_delimiters(p.read_text(encoding="utf-8"))
        assert ok, f"Delimiter balance failed for {p.name}: {msg}"

    _assert_powershell_ast_parses_cleanly(pass_scripts + breach_scripts)


def test_ps_quote_escapes_ascii_and_unicode_quotes_and_rejects_control_chars() -> None:
    assert ps_quote("retail_core") == "'retail_core'"
    assert ps_quote("O'Brien_DB") == "'O''Brien_DB'"
    # Unicode single-quote delimiters recognized by PowerShell's lexer must also be doubled
    assert ps_quote("evil\u2018db") == "'evil\u2018\u2018db'"
    assert ps_quote("evil\u2019; Write-Host PWNED") == "'evil\u2019\u2019; Write-Host PWNED'"
    assert ps_quote("evil\u201adb") == "'evil\u201a\u201adb'"
    assert ps_quote("evil\u201bdb") == "'evil\u201b\u201bdb'"

    for bad_value in [
        "line1\nWrite-Host PWNED",
        "line1\rWrite-Host PWNED",
        "null\x00byte",
        "bell\x07char",
        "del\x7fchar",
        "nel\u0085sep",
        "ls\u2028sep",
        "ps\u2029sep",
    ]:
        with pytest.raises(ValidationError, match="Unsafe control character"):
            ps_quote(bad_value)


def test_ps_comment_safe_neutralizes_block_comment_and_newline_breakouts() -> None:
    assert "#>" not in ps_comment_safe("ok #> Write-Host PWNED <#")
    assert "<#" not in ps_comment_safe("ok #> Write-Host PWNED <#")
    assert "\n" not in ps_comment_safe("line1\nWrite-Host PWNED")
    assert "\r" not in ps_comment_safe("line1\r\nWrite-Host PWNED")


def test_adversarial_identifiers_cannot_inject_powershell_commands(tmp_path: Path) -> None:
    nasty_db = "O'Brien_DB\u2019; Write-Host PWNED; ]$(calc)"
    nasty_job = "Job'One\u2019; Remove-Item C:\\ -Force"
    nasty_login = "CORP\\svc'user\u2019; calc.exe"
    nasty_disabled_login = "disabled#> Write-Host PWNED\nRemove-Item *"

    inv = ServerInventory(
        schema_version="1.0",
        collected_at="2026-11-18T00:00:00Z",
        collection_mode="READ_ONLY",
        instance=InstanceMetadata(server_name="sql-src-01.corp.example"),
        databases=(DatabaseInfo(name=nasty_db, recovery_model="FULL", size_gb=12.0),),
        logins=(
            LoginInfo(name=nasty_login, login_type="WINDOWS_LOGIN", is_disabled=False),
            LoginInfo(name=nasty_disabled_login, login_type="SQL_LOGIN", is_disabled=True),
        ),
        agent_jobs=(AgentJobInfo(name=nasty_job, target_databases=(nasty_db,)),),
    )
    plan = MigrationPlan(
        schema_version="1.0",
        source_instance="sql-src-01.corp.example",
        target_instance="sql-dst-01.corp.example",
        backup_share=r"\\nas-backup-01.corp.example\share",
        approved=True,
        approved_by="dba#> Write-Host PWNED",
        approved_at="2026-11-20T09:00:00Z",
        change_ticket="CHG-9999 #> calc",
        waves=(
            WaveDefinition(
                wave_number=1,
                name="wave-1-$(calc)'#>",
                strategy="log_shipping",
                databases=(nasty_db,),
            ),
        ),
    )

    scripts = generate_all_scripts(inv, plan, tmp_path)
    for script_path in scripts:
        content = script_path.read_text(encoding="utf-8")
        ok, msg = _check_ps_balanced_delimiters(content)
        assert ok, f"Delimiter balance failed for {script_path.name}: {msg}"

    # Verify with real PowerShell AST parser: 0 parse errors AND zero injected CommandAst commands
    _assert_powershell_ast_parses_cleanly(scripts)
    ps_exe = _find_powershell()
    if ps_exe is not None:
        ast_audit = (
            "$ErrorActionPreference = 'Stop'; "
            "$paths = @($input | Where-Object { $_.Trim() -ne '' }); "
            "if ($paths.Count -eq 0) { Write-Error 'No script paths provided to AST audit'; exit 1 }; "
            "$forbidden = @('calc', 'calc.exe', 'Remove-Item'); "
            "foreach ($p in $paths) { "
            "  $t = $null; $e = $null; "
            "  $ast = [System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$t, [ref]$e); "
            "  $cmds = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true); "
            "  foreach ($c in $cmds) { "
            "    $name = $c.GetCommandName(); "
            "    if ($name -in $forbidden -or ($name -eq 'Write-Host' -and $c.Extent.Text -match 'PWNED')) { "
            "      Write-Error \"Injected command detected in $($p): $($c.Extent.Text)\"; exit 1; "
            "    } "
            "  } "
            "}"
        )
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ast_audit],
            input="\n".join(str(p) for p in scripts) + "\n",
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (
            f"PowerShell AST injection check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
