"""Migration wave draft planner and human-approval / dependency validator."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import yaml

from src.deps import DependencyGraph, build_dependency_graph
from src.models import (
    DependencyViolationError,
    MigrationPlan,
    ServerInventory,
    VALID_STRATEGIES,
    ValidationError,
    WaveDefinition,
)


@dataclass
class ValidationReport:
    is_valid: bool
    errors: list[str] = field(default_factory=list)
    dependency_violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def generate_draft_plan(
    inventory: ServerInventory,
    source_instance: str,
    target_instance: str,
    backup_share: str,
) -> MigrationPlan:
    """Generate an unapproved draft MigrationPlan from inventory dependency analysis."""
    graph = build_dependency_graph(inventory)
    recommendations = graph.recommend_wave_groups(include_job_coupling=True)
    db_map = inventory.database_map

    waves: list[WaveDefinition] = []
    for rec in recommendations:
        if len(rec.databases) == 1:
            wave_name = f"wave-{rec.group_index}-pilot-{_slugify(rec.databases[0])}"
            strategy = "backup_restore_norecovery" if rec.total_size_gb < 100.0 else "log_shipping"
            note = "Independent database with zero internal cross-DB dependencies."
        else:
            prefix = _slugify(rec.databases[0].split("_")[0])
            wave_name = f"wave-{rec.group_index}-{prefix}-cluster"
            strategy = "log_shipping"
            note = (
                f"Coupled dependency cluster ({len(rec.databases)} DBs, {rec.total_size_gb:.1f} GB) "
                "grouped together to preserve cross-database references."
            )

        simple_dbs = [db for db in rec.databases if db_map[db].recovery_model == "SIMPLE"]
        if simple_dbs and strategy == "log_shipping":
            note += (
                f" Advisory: {', '.join(simple_dbs)} use(s) SIMPLE recovery and will cut over "
                "via full+differential backup rather than tail-log backup."
            )

        if rec.has_cycle:
            note += " Advisory: circular cross-DB reference detected inside this cluster."

        waves.append(
            WaveDefinition(
                wave_number=rec.group_index,
                name=wave_name,
                strategy=strategy,
                databases=rec.databases,
                maintenance_window_utc="TBD - DBA must schedule before approval",
                notes=note,
            )
        )

    return MigrationPlan(
        schema_version="1.0",
        source_instance=source_instance,
        target_instance=target_instance,
        backup_share=backup_share,
        approved=False,
        approved_by="",
        approved_at="",
        change_ticket="CHG-PENDING",
        excluded_databases=(),
        acknowledged_splits=(),
        waves=tuple(waves),
    )


def save_plan(plan: MigrationPlan, path: str | Path) -> Path:
    """Write a MigrationPlan to YAML with a human-review banner."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# SQL Server Wave Migration Plan (Human-Approval Gate)\n"
        "# Review wave grouping, maintenance windows, and dependency advisories.\n"
        "# Set `approved: true`, `approved_by`, and `approved_at` before running `generate`.\n\n"
    )
    body = yaml.safe_dump(plan.to_dict(), sort_keys=False, default_flow_style=False)
    target.write_text(header + body, encoding="utf-8")
    return target


def load_plan(path: str | Path) -> MigrationPlan:
    """Load and parse a MigrationPlan from YAML."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValidationError(f"Wave plan '{path}' must be a YAML mapping.")
    return MigrationPlan.from_dict(raw)


def validate_plan(
    plan: MigrationPlan,
    inventory: ServerInventory,
    require_approval: bool = True,
    raise_on_error: bool = True,
) -> ValidationReport:
    """Validate a MigrationPlan against approval gate, inventory coverage, and cross-DB dependencies."""
    errors: list[str] = []
    dep_violations: list[str] = []
    warnings: list[str] = []

    graph: DependencyGraph = build_dependency_graph(inventory)
    inventory_dbs = set(graph.known_databases)
    canonical = {db.lower(): db for db in inventory_dbs}
    db_map = inventory.database_map

    # 1. Human-Approval Gate
    if require_approval:
        if not plan.approved:
            errors.append(
                "Human-Approval Gate blocked execution: 'approved' is false in waves.yml. "
                "A DBA must review and set approved: true before generating scripts."
            )
        if not plan.approved_by:
            errors.append(
                "Human-Approval Gate blocked execution: 'approved_by' is empty in waves.yml."
            )
        if plan.approved and not plan.approved_at:
            warnings.append(
                "Human-Approval Gate advisory: 'approved_at' timestamp is empty in waves.yml."
            )
        if plan.approved and (
            not plan.change_ticket or plan.change_ticket.upper() == "CHG-PENDING"
        ):
            warnings.append(
                "Human-Approval Gate advisory: 'change_ticket' is empty or still 'CHG-PENDING'."
            )

    # 2. Server & staging path sanity
    if not plan.source_instance.strip() or not plan.target_instance.strip():
        errors.append("Both 'source_instance' and 'target_instance' must be non-empty.")
    if plan.source_instance.strip().lower() == plan.target_instance.strip().lower():
        errors.append("Source and target instances must not be identical.")
    if not plan.backup_share.strip():
        errors.append("'backup_share' must be configured.")
    elif not plan.backup_share.startswith("\\\\"):
        warnings.append(
            f"Backup share '{plan.backup_share}' is not a UNC path (\\\\server\\share); "
            "ensure both source and target SQL Server service accounts have read/write access."
        )

    # 3. Wave structure & DB coverage (case-insensitive SQL Server identifier matching)
    if not plan.waves:
        errors.append("Plan must define at least one migration wave.")

    seen_wave_numbers: set[int] = set()
    db_to_wave: dict[str, int] = {}
    excluded_set: set[str] = set()

    for raw_excl in plan.excluded_databases:
        canon_excl = canonical.get(raw_excl.lower())
        if canon_excl is None:
            errors.append(f"Excluded database '{raw_excl}' does not exist in inventory.")
            continue
        if canon_excl in excluded_set:
            errors.append(f"Duplicate database '{canon_excl}' in excluded_databases.")
            continue
        excluded_set.add(canon_excl)

    for wave in plan.waves:
        if wave.wave_number <= 0:
            errors.append(f"Wave '{wave.name}' has invalid wave_number {wave.wave_number}; must be >= 1.")
        if wave.wave_number in seen_wave_numbers:
            errors.append(f"Duplicate wave_number {wave.wave_number} found.")
        seen_wave_numbers.add(wave.wave_number)

        if wave.strategy not in VALID_STRATEGIES:
            errors.append(
                f"Wave {wave.wave_number} ('{wave.name}') uses invalid strategy '{wave.strategy}'. "
                f"Valid strategies: {sorted(VALID_STRATEGIES)}."
            )

        if not wave.databases:
            errors.append(f"Wave {wave.wave_number} ('{wave.name}') contains no databases.")

        for raw_db_name in wave.databases:
            canon_db = canonical.get(raw_db_name.lower())
            if canon_db is None:
                errors.append(
                    f"Wave {wave.wave_number} references unknown database '{raw_db_name}' not in inventory."
                )
                continue
            if canon_db in excluded_set:
                errors.append(
                    f"Database '{canon_db}' is listed in both wave {wave.wave_number} and excluded_databases."
                )
            if canon_db in db_to_wave:
                if db_to_wave[canon_db] == wave.wave_number:
                    errors.append(
                        f"Database '{canon_db}' is listed multiple times in wave {wave.wave_number}."
                    )
                else:
                    errors.append(
                        f"Database '{canon_db}' is assigned to multiple waves "
                        f"(wave {db_to_wave[canon_db]} and wave {wave.wave_number})."
                    )
                continue

            db_to_wave[canon_db] = wave.wave_number
            db_info = db_map[canon_db]
            if db_info.state.upper() != "ONLINE":
                warnings.append(
                    f"Database '{canon_db}' in wave {wave.wave_number} has source state '{db_info.state}' "
                    "(expected ONLINE); confirm backup eligibility before cutover."
                )
            if db_info.recovery_model == "SIMPLE" and wave.strategy == "log_shipping":
                warnings.append(
                    f"Database '{canon_db}' in wave {wave.wave_number} is in SIMPLE recovery model; "
                    "transaction log backups are unavailable and cutover will use full/differential backup."
                )
            if db_info.page_verify_option.upper() != "CHECKSUM":
                warnings.append(
                    f"Database '{canon_db}' has PAGE_VERIFY={db_info.page_verify_option}; "
                    "consider enabling CHECKSUM post-migration."
                )
            if db_info.has_tde:
                warnings.append(
                    f"Database '{canon_db}' has TDE enabled; migrate the Database Master Key and TDE "
                    "certificate to the target instance before restoring."
                )
            if db_info.is_cdc_enabled:
                warnings.append(
                    f"Database '{canon_db}' has CDC enabled; preserve CDC metadata (KEEP_CDC) and "
                    "verify SQL Agent CDC capture/cleanup jobs on the destination."
                )

    unassigned = sorted(inventory_dbs - set(db_to_wave.keys()) - excluded_set)
    if unassigned:
        errors.append(
            "Inventory user database(s) not assigned to any wave or excluded_databases: "
            + ", ".join(unassigned)
        )

    # 4. Cross-database dependency validation
    ack_map: dict[tuple[str, str], tuple[str, str]] = {}
    for ack in plan.acknowledged_splits:
        raw_src = ack.source_db.strip()
        raw_dst = ack.target_db.strip()
        canon_src = canonical.get(raw_src.lower()) if raw_src else None
        canon_dst = canonical.get(raw_dst.lower()) if raw_dst else None

        ack_valid = True
        if canon_src is None:
            errors.append(
                f"Acknowledged split references unknown source_db '{ack.source_db}' not in inventory."
            )
            ack_valid = False
        if canon_dst is None:
            errors.append(
                f"Acknowledged split references unknown target_db '{ack.target_db}' not in inventory."
            )
            ack_valid = False
        if canon_src is not None and canon_dst is not None and canon_src == canon_dst:
            errors.append(
                f"Acknowledged split ({canon_src} -> {canon_dst}) cannot reference the same database."
            )
            ack_valid = False
        if not ack.reason or not ack.mitigation:
            errors.append(
                f"Acknowledged split ({ack.source_db} -> {ack.target_db}) must include both "
                "non-empty 'reason' and 'mitigation'."
            )
            ack_valid = False

        if ack_valid and canon_src is not None and canon_dst is not None:
            pair = (canon_src, canon_dst)
            if pair in ack_map:
                errors.append(
                    f"Duplicate acknowledged_splits entry for ({canon_src} -> {canon_dst})."
                )
            else:
                ack_map[pair] = (ack.reason, ack.mitigation)

    used_acks: set[tuple[str, str]] = set()
    for edge in graph.internal_edges():
        src_wave = db_to_wave.get(edge.source_db)
        dst_wave = db_to_wave.get(edge.target_db)

        if src_wave is None and dst_wave is None:
            continue

        if src_wave != dst_wave:
            pair = (edge.source_db, edge.target_db)
            if pair in ack_map:
                used_acks.add(pair)
                warnings.append(
                    f"Acknowledged cross-wave split: {edge.source_db} (wave {src_wave}) -> "
                    f"{edge.target_db} (wave {dst_wave}). Mitigation: {ack_map[pair][1]}"
                )
            else:
                src_desc = f"wave {src_wave}" if src_wave is not None else "excluded"
                dst_desc = f"wave {dst_wave}" if dst_wave is not None else "excluded"
                dep_violations.append(
                    f"Cross-DB dependency split without acknowledgment: "
                    f"'{edge.source_db}' ({src_desc}) depends on '{edge.target_db}' ({dst_desc}) "
                    f"via {', '.join(edge.object_types)} ({'; '.join(edge.references)})."
                )

    for stale_pair in sorted(set(ack_map.keys()) - used_acks):
        warnings.append(
            f"Stale acknowledged_splits entry ({stale_pair[0]} -> {stale_pair[1]}): "
            "no cross-wave dependency exists between these databases."
        )

    # 5. Multi-DB Agent job coupling advisories
    for (db_a, db_b), jobs in sorted(graph.agent_job_couplings.items()):
        wa = db_to_wave.get(db_a)
        wb = db_to_wave.get(db_b)
        if wa is not None and wb is not None and wa != wb:
            warnings.append(
                f"SQL Agent job(s) {', '.join(sorted(set(jobs)))} touch both '{db_a}' (wave {wa}) "
                f"and '{db_b}' (wave {wb}); coordinate job cutover timing."
            )

    # 6. External dependencies & cycles advisories
    for ext in graph.find_external_dependencies():
        warnings.append(ext.message)

    for cycle in graph.find_cycles():
        warnings.append(
            f"Circular cross-DB dependency detected among: {', '.join(cycle)}. "
            "Keep these databases in the same migration wave."
        )

    report = ValidationReport(
        is_valid=(not errors and not dep_violations),
        errors=errors,
        dependency_violations=dep_violations,
        warnings=warnings,
    )

    if raise_on_error and not report.is_valid:
        if dep_violations and not errors:
            raise DependencyViolationError("\n".join(dep_violations))
        combined = errors + dep_violations
        if dep_violations:
            raise DependencyViolationError("\n".join(combined))
        raise ValidationError("\n".join(combined))

    return report
