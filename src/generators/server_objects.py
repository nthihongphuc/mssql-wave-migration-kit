"""Generator for 02_server_objects.ps1 (sp_configure, credentials, linked servers)."""

from __future__ import annotations

from pathlib import Path

from src.generators.base import GeneratorContext, build_ps_script, ps_comment_safe, ps_string_array


def generate_server_objects_script(ctx: GeneratorContext, output_dir: str | Path) -> Path:
    """Generate 02_server_objects.ps1 using Copy-DbaSpConfigure, Copy-DbaCredential, Copy-DbaLinkedServer."""
    sp_configs = [
        opt.name
        for opt in ctx.inventory.sp_configure
        if opt.name.lower() not in {"max server memory (mb)", "maxservermemory"}
    ]
    has_max_mem = any(
        opt.name.lower() in {"max server memory (mb)", "maxservermemory"}
        for opt in ctx.inventory.sp_configure
    )
    credentials = [c.name for c in ctx.inventory.credentials]
    linked_servers = list(ctx.inventory.linked_servers)

    body: list[str] = []

    if has_max_mem:
        body.extend(
            [
                "# SAFETY NOTE: 'max server memory (MB)' (MaxServerMemory) is intentionally excluded from automatic copy.",
                "# Target host RAM often differs from source; set target max server memory explicitly per capacity sizing.",
                "",
            ]
        )

    body.extend(
        [
            "# Resolve inventoried sys.configurations DisplayNames to exact SMO ConfigName values for Copy-DbaSpConfigure",
            f"$spConfigOptions = {ps_string_array(sp_configs)}",
            "if ($spConfigOptions.Count -gt 0) {",
            "    $resolvedConfigNames = @(",
            "        Get-DbaSpConfigure @sourceConnParams -EnableException |",
            "            Where-Object {",
            "                ($_.DisplayName -in $spConfigOptions -or $_.ConfigName -in $spConfigOptions) -and",
            "                $_.ConfigName -ne 'MaxServerMemory' -and",
            "                $_.DisplayName -ne 'max server memory (MB)'",
            "            } |",
            "            Select-Object -ExpandProperty ConfigName -Unique",
            "    )",
            "    if ($resolvedConfigNames.Count -gt 0) {",
            "        if ($PSCmdlet.ShouldProcess($DestinationInstance, \"Copy $($resolvedConfigNames.Count) sp_configure settings\")) {",
            "            Write-Host \"[Step 1/3] Applying $($resolvedConfigNames.Count) sp_configure options via Copy-DbaSpConfigure...\" -ForegroundColor Yellow",
            "            Copy-DbaSpConfigure @copyConnParams `",
            "                -ConfigName $resolvedConfigNames `",
            "                -EnableException",
            "            Write-Host '[Step 1/3] sp_configure options copied.' -ForegroundColor Green",
            "        }",
            "    } else {",
            "        Write-Host '[Step 1/3] No matching sp_configure options resolved on source instance.' -ForegroundColor Yellow",
            "    }",
            "} else {",
            "    Write-Host '[Step 1/3] No sp_configure options selected for copy.' -ForegroundColor Yellow",
            "}",
            "",
        ]
    )

    if credentials or linked_servers:
        body.extend(
            [
                "# Secret decryption on Copy-DbaCredential / Copy-DbaLinkedServer uses DAC + Windows host admin access.",
                "# Pass -ExcludeSecrets to migrate definitions without DAC decryption, or -SourceHostCredential for OS auth.",
                "$secretCopyParams = @{}",
                "if ($ExcludeSecrets) {",
                "    $secretCopyParams['ExcludePassword'] = $true",
                "}",
                "if ($null -ne $SourceHostCredential) {",
                "    $secretCopyParams['Credential'] = $SourceHostCredential",
                "}",
                "",
            ]
        )

    if credentials:
        body.extend(
            [
                f"$credentialsToCopy = {ps_string_array(credentials)}",
                "if ($PSCmdlet.ShouldProcess($DestinationInstance, \"Copy $($credentialsToCopy.Count) server credentials\")) {",
                "    Write-Host '[Step 2/3] Copying server credentials via Copy-DbaCredential...' -ForegroundColor Yellow",
                "    Copy-DbaCredential @copyConnParams @secretCopyParams `",
                "        -Name $credentialsToCopy `",
                "        -EnableException",
                "    Write-Host '[Step 2/3] Server credentials processed.' -ForegroundColor Green",
                "}",
                "",
            ]
        )
    else:
        body.extend(
            [
                "Write-Host '[Step 2/3] No server credentials in inventory; skipping Copy-DbaCredential.' -ForegroundColor Yellow",
                "",
            ]
        )

    if linked_servers:
        ls_names = [ls.name for ls in linked_servers]
        odbc_servers = [ls.name for ls in linked_servers if ls.provider.upper() == "MSDASQL"]
        if odbc_servers:
            body.append(
                "# PREREQUISITE: Linked server(s) using MSDASQL require matching 64-bit ODBC System DSNs on target: "
                + ps_comment_safe(", ".join(odbc_servers))
            )
        body.extend(
            [
                f"$linkedServersToCopy = {ps_string_array(ls_names)}",
                "if ($PSCmdlet.ShouldProcess($DestinationInstance, \"Copy $($linkedServersToCopy.Count) linked servers\")) {",
                "    Write-Host '[Step 3/3] Copying linked servers via Copy-DbaLinkedServer...' -ForegroundColor Yellow",
                "    Copy-DbaLinkedServer @copyConnParams @secretCopyParams `",
                "        -LinkedServer $linkedServersToCopy `",
                "        -EnableException",
                "    Write-Host '[Step 3/3] Linked servers copied. Run Test-DbaLinkedServerConnection after verifying remote auth.' -ForegroundColor Green",
                "}",
            ]
        )
    else:
        body.append(
            "Write-Host '[Step 3/3] No linked servers in inventory; skipping Copy-DbaLinkedServer.' -ForegroundColor Yellow"
        )

    script = build_ps_script(
        title="Step 02 - Migrate Server-Level Configuration, Credentials & Linked Servers",
        description=(
            "Copies non-default sp_configure settings (resolving DisplayName to SMO ConfigName and excluding "
            "max server memory for host-sizing safety), server credentials, and linked servers from source to destination."
        ),
        script_filename="02_server_objects",
        ctx=ctx,
        extra_params=[
            "    [Parameter()]\n    [switch]$ExcludeSecrets",
            "    [Parameter()]\n    [PSCredential]$SourceHostCredential",
        ],
        body_lines=body,
    )

    target_path = Path(output_dir) / "02_server_objects.ps1"
    target_path.write_text(script, encoding="utf-8")
    return target_path
