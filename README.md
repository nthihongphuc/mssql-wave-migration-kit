# mssql-wave-migration-kit

[![CI](https://github.com/nthihongphuc/mssql-wave-migration-kit/actions/workflows/ci.yml/badge.svg)](https://github.com/nthihongphuc/mssql-wave-migration-kit/actions/workflows/ci.yml)
![SQL Server](https://img.shields.io/badge/SQL%20Server-2019%20%E2%86%92%202022-CC2927?style=flat-square&logo=microsoftsqlserver&logoColor=white)
![dbatools 2.x](https://img.shields.io/badge/dbatools-2.x-5391FE?style=flat-square&logo=powershell&logoColor=white)
![PowerShell](https://img.shields.io/badge/PowerShell-AST%20Verified-012456?style=flat-square&logo=powershell&logoColor=white)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-2EA44F?style=flat-square)](./LICENSE)

[Architecture](#architecture--workflow) • [Safety Guarantees](#core-dba-safety-guarantees) • [Quickstart](#quickstart) • [Verification](#sample-cli--generated-output) • [License](#license)

> **Read-Only SQL Server Migration Wave Planner & Safety-Checked `dbatools` PowerShell Script Generator**

A clean-room DBA engineering toolkit for planning and executing zero-surprise, phased SQL Server instance migrations (e.g., SQL Server 2019 -> SQL Server 2022). Instead of running opaque all-in-one migration tools directly against production, `mssql-wave-migration-kit` enforces a strict **collect -> analyze -> human-approve -> generate -> dry-run -> cutover** workflow.

---

## Architecture & Workflow

```mermaid
flowchart LR
    A["1. Collect Metadata<br/>(Read-Only DMV Snapshot)"] --> B["2. Analyze Dependencies<br/>(Views, Procs, Synonyms, Jobs)"]
    B --> C["3. DBA Approval Gate<br/>(Review & Sign config/waves.yml)"]
    C --> D["4. Generate dbatools Scripts<br/>(01..05 Idempotent .ps1)"]
    D --> E["5. Verify Safety<br/>(pytest + -WhatIf Dry-Run)"]
    E --> F["6. Execute Runbook<br/>(Seed -> LogSync -> Cutover -> Finalize)"]
```

### Example Cross-Database Dependency Graph (`fixtures/sql-src-01/inventory.json`)

```mermaid
flowchart LR
    subgraph wave_1["Wave 1: wave-1-pilot-standalone-crm"]
        db_standalone_crm["standalone_crm (38.6 GB, FULL)"]
    end
    subgraph wave_2["Wave 2: wave-2-retail-core-cluster"]
        db_retail_audit["retail_audit (44.2 GB, FULL)"]
        db_retail_billing["retail_billing (92.8 GB, FULL)"]
        db_retail_core["retail_core (185.4 GB, FULL)"]
        db_retail_reporting["retail_reporting (240.0 GB, SIMPLE)"]
    end
    db_legacy_archive(["legacy_archive (EXTERNAL / NOT IN INVENTORY)"])
    style db_legacy_archive fill:#fff3cd,stroke:#d97706,stroke-dasharray: 5 5
    db_retail_billing -->|"SQL_STORED_PROCEDURE, VIEW"| db_retail_core
    db_retail_core -->|"SYNONYM"| db_retail_audit
    db_retail_reporting -.->|"VIEW"| db_legacy_archive
    db_retail_reporting -->|"SQL_STORED_PROCEDURE"| db_retail_billing
    db_retail_reporting -->|"VIEW"| db_retail_core
```

---

## Core DBA Safety Guarantees

| Guarantee | How It Is Enforced |
|---|---|
| **Strictly Read-Only Discovery** | `src/collector.py` opens connections with `ApplicationIntent=ReadOnly` and runs a static SQL guard rejecting multi-statement batches, `SELECT ... INTO`, and any DDL/DML/`EXEC`/`BACKUP`/`RESTORE` tokens before execution. The Python toolkit **never** mutates source or target instances. |
| **Cross-Database Dependency Integrity** | `src/deps.py` builds a case-insensitive directed graph across `sys.sql_expression_dependencies`, `sys.synonyms`, and multi-DB SQL Agent jobs. `src/planner.py` blocks script generation if a wave splits coupled databases unless an explicit `acknowledged_splits` entry includes both `reason` and `mitigation`. |
| **Human-Approval Gate** | `plan` outputs `approved: false` by default. `generate` enforces a strict YAML boolean `approved: true` (rejecting stringified `"false"`) and `approved_by` sign-off in `waves.yml`. |
| **Zero Hardcoded Credentials & Safe TLS** | Generated scripts default to Windows Integrated Authentication, accept runtime `[PSCredential]` parameters, and preserve `dbatools` 2.x strict TLS verification by default (with session-scoped opt-in `-TrustServerCertificate` for internal/self-signed certs). Verified automatically by `tests/test_output_safety.py`. |
| **Fail-Fast, Injection-Safe & AST-Verified PowerShell** | Every generated `.ps1` enforces `#Requires -Modules dbatools`, `Set-StrictMode -Version Latest`, `$ErrorActionPreference = 'Stop'`, `[CmdletBinding(SupportsShouldProcess = $true)]` (`-WhatIf`), full `Start-Transcript` logging, ASCII + Unicode single-quote escaping, and passes real PowerShell AST parsing with 0 errors. |
| **No Split-Brain Agent Jobs** | `04_agent_jobs.ps1` copies Agent prerequisites (`Copy-DbaAgentOperator`, `Copy-DbaAgentJobCategory`, `Copy-DbaAgentSchedule`) before `Copy-DbaAgentJob -DisableOnDestination`, forces `Set-DbaAgentJob -Disabled`, and verifies via `Get-DbaAgentJob` that 0 jobs remain enabled. Jobs are only enabled when `-EnableCopiedJobs` is passed after cutover sign-off. |
| **Recovery-Model & Sizing Awareness** | Dynamically resolves `sys.configurations` `DisplayName` to SMO `ConfigName` while excluding `MaxServerMemory` (`max server memory (MB)`) from `Copy-DbaSpConfigure`, warns on `SIMPLE` recovery databases in `log_shipping` waves, and routes `SIMPLE` DBs through `SET READ_ONLY` + final Differential cutover instead of failing on tail-log backups. |

---

## Quickstart

### 1. Install Dependencies

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Generate a Draft Migration Wave Plan (Offline Against Synthetic Fixture)

```bash
python -m src.cli plan \
  --inventory fixtures/sql-src-01/inventory.json \
  --target sql-dst-01.corp.example \
  --backup-share "\\nas-backup-01.corp.example\sql_migrations\sql-src-01" \
  --output output/waves.draft.yml
```

### 3. Export Cross-Database Dependency Graph (Mermaid)

```bash
python -m src.cli graph \
  --inventory fixtures/sql-src-01/inventory.json \
  --waves config/waves.example.yml \
  --output output/dependencies.mmd
```

### 4. Validate Approved `waves.yml` & Generate `dbatools` PowerShell Scripts

```bash
python -m src.cli validate \
  --inventory fixtures/sql-src-01/inventory.json \
  --waves config/waves.example.yml

python -m src.cli generate \
  --inventory fixtures/sql-src-01/inventory.json \
  --waves config/waves.example.yml \
  --output-dir output/scripts
```

### 5. Run the Verification & Safety Test Suite

```bash
pytest
```

---

## Sample CLI & Generated Output

### CLI Output (`generate`)

```text
[WARN] Database 'retail_reporting' in wave 2 is in SIMPLE recovery model; transaction log backups are unavailable and cutover will use full/differential backup.
[WARN] Database 'retail_reporting' (rpt.vw_LegacyComparison, VIEW) references external/missing database 'legacy_archive'.
[OK] Generated 6 dbatools PowerShell script(s) in: output/scripts
     - 01_security_logins.ps1
     - 02_server_objects.ps1
     - 03_wave_1_databases.ps1
     - 03_wave_2_databases.ps1
     - 04_agent_jobs.ps1
     - 05_finalize_verify.ps1
```

### Generated Script Sequence

| Script | Responsibility | Key `dbatools` 2.x / T-SQL Operations |
|---|---|---|
| `01_security_logins.ps1` | Security & SIDs | `Copy-DbaLogin -ExcludeSystemLogins`, `Copy-DbaServerRole`, optional `Repair-DbaDbOrphanUser` |
| `02_server_objects.ps1` | Instance Objects | `Get-DbaSpConfigure` -> `Copy-DbaSpConfigure` (excludes `MaxServerMemory`), `Copy-DbaCredential -Name`, `Copy-DbaLinkedServer`, optional `-ExcludeSecrets` / `-SourceHostCredential` |
| `03_wave_<N>_databases.ps1` | Phased Data Cutover | `-Phase Seed` (`Backup-DbaDatabase -Checksum -Verify` + `Restore-DbaDatabase -NoRecovery`), `-Phase LogSync` (`-Continue -NoRecovery`), `-Phase Cutover` (T-SQL `SET SINGLE_USER WITH ROLLBACK IMMEDIATE` + `BACKUP LOG ... WITH NORECOVERY` + `RESTORE VERIFYONLY` for `FULL` DBs; `SET READ_ONLY` + final `-Type Diff` for `SIMPLE` DBs; atomic wave `Restore-DbaDatabase -Recover`, online check, orphan repair; single-window waves use `Copy-DbaDatabase -BackupRestore`) |
| `04_agent_jobs.ps1` | Scheduled Jobs | `Copy-DbaAgentOperator`, `Copy-DbaAgentJobCategory`, `Copy-DbaAgentSchedule`, `Copy-DbaAgentJob -DisableOnDestination`, `Set-DbaAgentJob -Disabled`, `Get-DbaAgentJob` disabled verification, opt-in `-EnableCopiedJobs` |
| `05_finalize_verify.ps1` | Post-Cutover Sign-Off | `DBCC CHECKDB WITH DATA_PURITY`, `EXEC sp_updatestats`, `Get/Set-DbaDbCompatibility` (SMO `Version<N>` opt-in upgrade), `Get/Repair-DbaDbOrphanUser`, CSV verification report |

---

## Key Engineering & DBA Design Decisions

1. **Why Separate Discovery from Execution?**
   Running Python read-only against DMVs lets DBAs analyze coupling, cycles, and storage sizing offline in Git/PR reviews without needing elevated `sysadmin` write rights during planning.
2. **Why Default `03_wave_<N>_databases.ps1` to `-Phase Seed`?**
   Accidentally running a wave script without arguments will never freeze production or trigger a tail-log cutover; cutover requires explicit `-Phase Cutover` plus confirmation (or `-Confirm:$false` after `-WhatIf` validation).
3. **Why Opt-In Compatibility Level Upgrades (`-TargetCompatibilityLevel`)?**
   Keeping the source compatibility level (`150`) immediately after upgrading to SQL Server 2022 avoids Cardinality Estimator plan regressions during cutover night. DBAs baseline workloads with Query Store first, then upgrade compatibility level in a controlled follow-up window.
4. **Why Tarjan's SCC + Weakly Connected Components?**
   Weakly connected components guarantee tightly coupled databases move together; Tarjan's SCC flags circular references so DBAs know in advance when databases cannot be decoupled without refactoring.

---

## Repository Structure

```text
mssql-wave-migration-kit/
├── config/
│   ├── servers.example.yml         # Synthetic source/target topology template
│   └── waves.example.yml           # Sample DBA-approved wave plan
├── docs/
│   ├── RUNBOOK.md                  # Pre-flight, cutover, rollback, decommission runbook
│   └── GO_NOGO_CHECKLIST.md        # Formal cutover Go/No-Go sign-off checklist
├── fixtures/
│   └── sql-src-01/
│       └── inventory.json          # Synthetic read-only SQL Server 2019 snapshot
├── src/
│   ├── models.py                   # Typed dataclasses & validation exceptions
│   ├── collector.py                # Strictly read-only DMV query catalog & SQL guard
│   ├── deps.py                     # Dependency graph, SCC cycle detection, Mermaid export
│   ├── planner.py                  # Draft wave recommender & dependency/approval validator
│   ├── cli.py                      # CLI entrypoint (plan, validate, generate, graph)
│   └── generators/
│       ├── base.py                 # Safe PowerShell header, transcript, -WhatIf, escaping
│       ├── security.py             # 01_security_logins.ps1
│       ├── server_objects.py       # 02_server_objects.ps1
│       ├── databases.py            # 03_wave_<N>_databases.ps1
│       ├── agent.py                # 04_agent_jobs.ps1
│       └── finalize.py             # 05_finalize_verify.ps1
└── tests/
    ├── test_deps.py                # Graph, SCC cycles, job coupling, Mermaid tests
    ├── test_planner.py             # Approval gate, split violations, read-only SQL guard
    ├── test_generators.py          # Script generation & end-to-end CLI tests
    └── test_output_safety.py       # Zero secrets, PS AST parse, quote-injection & disabled-job tests
```

---

## Operational Docs

- [Production Cutover Runbook](docs/RUNBOOK.md)
- [Go / No-Go Checklist](docs/GO_NOGO_CHECKLIST.md)

---

## License

Licensed under the [MIT License](./LICENSE).

