# SQL Server Migration Go / No-Go Checklist

**Change Ticket:** `CHG-2026-0412`  
**Source Instance:** `sql-src-01.corp.example`  
**Target Instance:** `sql-dst-01.corp.example`

Every **Mandatory (M)** item must be **PASS** before authorizing the cutover window. Any failed Mandatory item triggers an automatic **NO-GO**.

---

## 1. Planning & Governance

| # | Gate | Priority | Check Criteria | Status | Owner |
|---|------|----------|----------------|--------|-------|
| 1.1 | Inventory Snapshot | M | Read-only `inventory.json` collected within 48 hours of cutover. | [ ] PASS / [ ] FAIL | DBA |
| 1.2 | Dependency Graph | M | `python -m src.cli validate` passes with zero unacknowledged cross-DB splits. | [ ] PASS / [ ] FAIL | DBA |
| 1.3 | Human Approval Gate | M | `waves.yml` has `approved: true`, `approved_by`, and approved change ticket. | [ ] PASS / [ ] FAIL | Lead DBA |
| 1.4 | External Dependencies | Advisory | External references (e.g., `retail_reporting -> legacy_archive`) reviewed with app owner. | [ ] PASS / [ ] N/A | App Owner |
| 1.5 | Communication Plan | M | Maintenance notice sent; DBA, Infra, and App on-call contacts confirmed. | [ ] PASS / [ ] FAIL | Release Mgr |

---

## 2. Infrastructure & Staging Readiness

| # | Gate | Priority | Check Criteria | Status | Owner |
|---|------|----------|----------------|--------|-------|
| 2.1 | Target Sizing & Patching | M | Target CPU, RAM, `max server memory`, `tempdb`, and CU patch level validated. | [ ] PASS / [ ] FAIL | DBA |
| 2.2 | Collation & DAC | M | Target server collation matches source; DAC (`remote admin connections = 1`) verified. | [ ] PASS / [ ] FAIL | DBA |
| 2.3 | Backup Share Access | M | Source & target SQL service accounts verified read/write on UNC backup share; >=1.5x free space. | [ ] PASS / [ ] FAIL | Infra / DBA |
| 2.4 | Firewall, Ports & TLS | M | App servers, monitoring, and backup agents reach `sql-dst-01.corp.example` TCP 1433; TLS cert validated (or `-TrustServerCertificate` approved for internal CA). | [ ] PASS / [ ] FAIL | Network / DBA |
| 2.5 | Linked Server Prereqs | M | 64-bit ODBC DSNs (e.g., `LS_WAREHOUSE_PG`) installed and tested on target host; DAC/WinRM verified if migrating secrets without `-ExcludeSecrets`. | [ ] PASS / [ ] FAIL | DBA |

---

## 3. Pre-Staging & Dry-Run Validation

| # | Gate | Priority | Check Criteria | Status | Owner |
|---|---|---|---|---|---|
| 3.1 | `-WhatIf` & AST Check | M | All generated `.ps1` scripts pass PowerShell AST parsing (`pytest`) and clean `-WhatIf` dry-runs with reviewed transcripts. | [ ] PASS / [ ] FAIL | DBA |
| 3.2 | Logins & Roles Staged | M | `01_security_logins.ps1` completed; SIDs verified to match source logins. | [ ] PASS / [ ] FAIL | DBA |
| 3.3 | Server Objects Staged | M | `02_server_objects.ps1` completed; resolved `sp_configure` (excluding `MaxServerMemory`), credentials (`-Name`), and linked servers verified. | [ ] PASS / [ ] FAIL | DBA |
| 3.4 | Agent Prereqs & Jobs Disabled | M | `04_agent_jobs.ps1` completed; operators/categories/schedules staged and 100% of copied destination jobs verified `IsEnabled = False`. | [ ] PASS / [ ] FAIL | DBA |
| 3.5 | Seed & LogSync Fresh | M | Wave FULL seed completed with `CHECKSUM/VERIFY` (`-NoRecovery`); latest `LogSync` (`-Continue -NoRecovery`) lag < 15 minutes. | [ ] PASS / [ ] FAIL | DBA |

---

## 4. Cutover & Post-Cutover Verification Sign-Off

| # | Gate | Priority | Check Criteria | Status | Owner |
|---|------|----------|----------------|--------|-------|
| 4.1 | Databases ONLINE | M | All wave databases report `ONLINE` (`Normal`) on `sql-dst-01.corp.example`. | [ ] PASS / [ ] FAIL | DBA |
| 4.2 | Integrity Check | M | `DBCC CHECKDB WITH DATA_PURITY` completed with 0 allocation/consistency errors. | [ ] PASS / [ ] FAIL | DBA |
| 4.3 | Statistics & Orphans | M | `sp_updatestats` completed; `OrphanUserCount = 0` in verification CSV report. | [ ] PASS / [ ] FAIL | DBA |
| 4.4 | App Smoke Tests | M | Application login, read/write transactions, and cross-DB views/procs verified healthy. | [ ] PASS / [ ] FAIL | App Owner |
| 4.5 | Target Backups Active | M | Post-cutover FULL backup succeeded on target; monitoring alerts green. | [ ] PASS / [ ] FAIL | DBA |

---

## 5. Final Authorization

- **Decision:** `[ ] GO` / `[ ] NO-GO`
- **Lead DBA Sign-Off:** _______________________ **UTC Time:** _______________
- **Application Owner Sign-Off:** ______________ **UTC Time:** _______________
- **Change Manager Sign-Off:** _________________ **UTC Time:** _______________
