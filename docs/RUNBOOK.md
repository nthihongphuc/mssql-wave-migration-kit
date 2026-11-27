# SQL Server Wave Migration Runbook

**Scope:** Phased instance migration from `sql-src-01.corp.example` (SQL Server 2019) to `sql-dst-01.corp.example` (SQL Server 2022) using `mssql-wave-migration-kit` and `dbatools`.

---

## 1. Safety Principles

1. **Read-Only Discovery:** Metadata collection runs strictly with `ApplicationIntent=ReadOnly` and `SELECT`-only DMV queries.
2. **Human-Approval Gate:** Execution scripts are generated only after a DBA reviews cross-database dependencies and sets `approved: true` in `waves.yml`.
3. **Dry-Run First:** Every generated script supports `-WhatIf` and writes a full PowerShell transcript (`Start-Transcript`).
4. **Zero Split-Brain Jobs:** Destination SQL Agent jobs are forced `-Disabled` during copy and enabled only after source jobs are disabled and cutover sign-off is granted.
5. **No Hardcoded Secrets & Strict TLS:** All scripts use Windows Integrated Authentication or runtime `[PSCredential]` prompts and keep `dbatools` 2.x TLS certificate validation enabled by default (pass `-TrustServerCertificate` only for approved internal/self-signed certificates; session-scoped, never persisted with `-Register`).

---

## 2. Pre-Flight Phase (T-7 Days to T-24 Hours)

### 2.1 Target Instance Readiness
- [ ] Verify target OS & SQL Server patch level (`SELECT @@VERSION`) and server collation match source (`SQL_Latin1_General_CP1_CI_AS`).
- [ ] Confirm **Instant File Initialization (IFI)** (`Perform Volume Maintenance Tasks`) is granted to the target SQL Server service account.
- [ ] Confirm **Lock Pages in Memory (LPIM)** and target `max server memory (MB)` are configured according to target host RAM (never blindly copied from source).
- [ ] Confirm Dedicated Administrator Connection (**DAC**) is enabled (`remote admin connections = 1`) on both source and destination.
- [ ] Confirm target `tempdb` has equal-sized data files matching CPU count (up to 8 files initially) with trace-flag-free modern SQL 2022 defaults.
- [ ] Install and test matching 64-bit ODBC System DSNs on the target host for any `MSDASQL` linked servers (e.g., `LS_WAREHOUSE_PG`).

### 2.2 Staging Backup Share Verification & Cutover Window Estimation
- [ ] Confirm both source and destination SQL Server service accounts have **Modify** NTFS + SMB permissions on `\\nas-backup-01.corp.example\sql_migrations\sql-src-01`.
- [ ] Confirm free space on the backup share is at least **1.5x** the compressed backup size of the largest wave.
- [ ] Run a throughput smoke test from source and destination to the share, then run `cli estimate` with measured MB/s values to verify every wave fits its approved maintenance window SLA (`--strict-sla` exits `1` on SLA breach):

```bash
python -m src.cli estimate \
  --inventory fixtures/sql-src-01/inventory.json \
  --waves config/waves.example.yml \
  --window-minutes 60 \
  --parallel 2 \
  --backup-mbps 250 \
  --network-mbps 125 \
  --restore-mbps 200 \
  --strict-sla
```

- [ ] Review the generated `# Cutover ETA` header at the top of each `03_wave_<N>_databases.ps1` script to confirm Pre-Stage (Online), Cutover Downtime ETA, and Post-Cutover Validation timelines align with the change ticket.

### 2.3 Pre-Stage Server Objects & Seeding
Run dry-runs first with `-WhatIf`, inspect transcripts, then execute:

```powershell
# 1. Pre-stage logins and custom server roles (idempotent)
.\output\01_security_logins.ps1 -WhatIf
.\output\01_security_logins.ps1 -Confirm:$false

# 2. Pre-stage sp_configure (excludes MaxServerMemory), credentials, and linked servers
#    Note: Decrypting credential/linked-server secrets uses DAC + Windows host admin access.
#    Pass -ExcludeSecrets if DAC/WinRM is unavailable and re-enter secrets manually on target.
.\output\02_server_objects.ps1 -WhatIf
.\output\02_server_objects.ps1 -Confirm:$false

# 3. Pre-stage SQL Agent prerequisites (operators, categories, schedules) & jobs (DISABLED by design)
.\output\04_agent_jobs.ps1 -WhatIf
.\output\04_agent_jobs.ps1 -Confirm:$false

# 4. Seed Wave 1 (Full backup with CHECKSUM/VERIFY -> Restore WITH NORECOVERY)
.\output\03_wave_1_databases.ps1 -Phase Seed -Confirm:$false
```

### 2.4 Periodic Log Shipping Catch-Up (T-24h to T-15m)
Pause or coordinate with existing scheduled source transaction log backups so the LSN chain remains unbroken, then run:

```powershell
.\output\03_wave_1_databases.ps1 -Phase LogSync -Confirm:$false
```

---

## 3. Cutover Window Procedure (T-0)

> **Prerequisite:** Confirm all items on `docs/GO_NOGO_CHECKLIST.md` are signed off before proceeding.

1. **Freeze Application Traffic (T+00m):**
   - Stop application services / drain load balancers targeting the wave's databases.
   - Disable source SQL Agent jobs targeting the wave's databases.
   - Run a final `LogSync` pass to shrink tail-log size to seconds.
2. **Verify Zero Active Application Sessions (T+05m):**
   - Check `sys.dm_exec_sessions` for remaining non-DBA connections to wave databases.
3. **Execute Wave Cutover (T+10m):**
   ```powershell
   # FULL/BULK_LOGGED DBs: sets SINGLE_USER WITH ROLLBACK IMMEDIATE on source, takes verified T-SQL
   #   tail-log BACKUP LOG ... WITH NORECOVERY, applies via Restore-DbaDatabase -Continue -NoRecovery.
   # SIMPLE DBs: sets READ_ONLY WITH ROLLBACK IMMEDIATE on source, takes final verified DIFF backup,
   #   applies via Restore-DbaDatabase -Continue -NoRecovery.
   # Atomically recovers all wave DBs ONLINE (Restore-DbaDatabase -Recover), restores READ_WRITE
   #   on non-read-only SIMPLE DBs, verifies ONLINE/IsAccessible state, and repairs orphan users.
   .\output\03_wave_1_databases.ps1 -Phase Cutover -Confirm:$false
   ```
4. **Post-Cutover Verification (T+20m):**
   ```powershell
   # Runs DBCC CHECKDB WITH DATA_PURITY, updates statistics, audits compat level & orphan users.
   # Keep source compatibility level (150) initially to avoid plan regressions; upgrade after Query Store baseline.
   .\output\05_finalize_verify.ps1 -RepairOrphanUsers -Confirm:$false
   ```
5. **Cut Over Connection Strings / DNS Alias (T+35m):**
   - Update application connection strings or CNAME/DNS alias to `sql-dst-01.corp.example`.
   - Start application services and execute smoke tests with application owners.
6. **Enable Destination SQL Agent Jobs (T+45m):**
   - Confirm source jobs remain **disabled**, then enable destination jobs:
   ```powershell
   .\output\04_agent_jobs.ps1 -EnableCopiedJobs -Confirm:$false
   ```
7. **Post-Cutover Backups & Monitoring (T+50m):**
   - Trigger an immediate FULL backup on `sql-dst-01.corp.example` to establish a fresh target recovery chain.
   - Enable Query Store monitoring and watch wait stats (`sys.dm_os_wait_stats`), blocking, and SQL Error Log for 2 hours.

---

## 4. Rollback Plan

### Scenario A: Failure Before Application Traffic Switches to Target
- **Data loss:** Zero.
- **Action:**
  1. Bring source databases back online and restore normal multi-user / read-write access:
     ```sql
     -- For FULL / BULK_LOGGED databases placed in SINGLE_USER + RESTORING during tail-log cutover:
     RESTORE DATABASE [standalone_crm] WITH RECOVERY;
     ALTER DATABASE [standalone_crm] SET MULTI_USER;

     -- For SIMPLE recovery databases placed in READ_ONLY during final DIFF cutover (if originally READ_WRITE):
     ALTER DATABASE [retail_reporting] SET READ_WRITE;
     ```
  2. Re-enable source SQL Agent jobs and resume normal log backup schedule.
  3. Restart application services pointing to `sql-src-01.corp.example`.

### Scenario B: Critical Application Regression After Traffic Switches to Target
- **Decision Point:** If writes have occurred on `sql-dst-01.corp.example`, **do not** blindly re-enable source without application owner approval (risk of losing post-cutover transactions).
- **Action:**
  1. Capture diagnostic evidence (blocking tree, top wait stats, Query Store regressed plans).
  2. First attempt **in-place mitigation** (force previous plan via Query Store, verify compatibility level remains at source version `150`, verify missing login/linked server permissions).
  3. Only if in-place mitigation fails and the Incident Commander authorizes rollback: stop target writes, export/reconcile delta data or restore source `WITH RECOVERY`, revert DNS/connection strings, and document the data-loss window in the incident ticket.

---

## 5. Post-Cutover Sign-Off & Decommission (T+7 to T+14 Days)

- [ ] Verify 7 days of clean target backups (FULL + DIFF + LOG) and test restore on a non-production server.
- [ ] Review Query Store performance baseline, then schedule a controlled compatibility level upgrade (`-TargetCompatibilityLevel 160`).
- [ ] Keep source databases offline (`ALTER DATABASE ... SET OFFLINE`) for a 14-day cool-down window before decommissioning `sql-src-01.corp.example`.
