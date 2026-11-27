"""Command-line interface for mssql-wave-migration-kit."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from src.deps import build_dependency_graph
from src.estimator import (
    ThroughputProfile,
    estimate_migration,
    format_estimate_markdown,
)
from src.generators import generate_all_scripts
from src.models import MigrationKitError, ServerInventory
from src.planner import generate_draft_plan, load_plan, save_plan, validate_plan


def _cmd_plan(args: argparse.Namespace) -> int:
    inventory = ServerInventory.from_json_file(args.inventory)
    source = args.source or inventory.instance.server_name
    draft = generate_draft_plan(
        inventory=inventory,
        source_instance=source,
        target_instance=args.target,
        backup_share=args.backup_share,
    )
    out_path = save_plan(draft, args.output)
    graph = build_dependency_graph(inventory)

    print(f"[OK] Draft wave plan written to: {out_path}")
    print(f"     Source      : {draft.source_instance}")
    print(f"     Target      : {draft.target_instance}")
    print(f"     Waves       : {len(draft.waves)}")
    for wave in draft.waves:
        print(f"       - Wave {wave.wave_number} ({wave.name}): {', '.join(wave.databases)} [{wave.strategy}]")

    ext_warnings = graph.find_external_dependencies()
    if ext_warnings:
        print("[WARN] External/unresolved dependencies detected:")
        for warn in ext_warnings:
            print(f"       - {warn.message}")

    cycles = graph.find_cycles()
    if cycles:
        print("[WARN] Circular dependencies detected:")
        for cycle in cycles:
            print(f"       - {' <-> '.join(cycle)}")

    print("[NEXT] DBA must review waves.yml and set `approved: true` + `approved_by` before running `generate`.")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    inventory = ServerInventory.from_json_file(args.inventory)
    plan = load_plan(args.waves)
    report = validate_plan(
        plan,
        inventory,
        require_approval=not args.allow_unapproved,
        raise_on_error=False,
    )

    for warn in report.warnings:
        print(f"[WARN] {warn}")
    for err in report.errors:
        print(f"[ERROR] {err}", file=sys.stderr)
    for dep_err in report.dependency_violations:
        print(f"[DEP-VIOLATION] {dep_err}", file=sys.stderr)

    if report.is_valid:
        print(f"[OK] Wave plan '{args.waves}' passed validation ({len(plan.waves)} wave(s)).")
        return 0
    return 2


def _cmd_generate(args: argparse.Namespace) -> int:
    inventory = ServerInventory.from_json_file(args.inventory)
    plan = load_plan(args.waves)
    report = validate_plan(
        plan,
        inventory,
        require_approval=not args.allow_unapproved,
        raise_on_error=True,
    )

    for warn in report.warnings:
        print(f"[WARN] {warn}")

    written = generate_all_scripts(
        inventory=inventory,
        plan=plan,
        output_dir=args.output_dir,
        require_approval=not args.allow_unapproved,
    )
    print(f"[OK] Generated {len(written)} dbatools PowerShell script(s) in: {Path(args.output_dir)}")
    for path in written:
        print(f"     - {path.name}")
    return 0


def _cmd_graph(args: argparse.Namespace) -> int:
    inventory = ServerInventory.from_json_file(args.inventory)
    plan = load_plan(args.waves) if args.waves else None
    graph = build_dependency_graph(inventory)
    mermaid = graph.to_mermaid(plan=plan)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(mermaid, encoding="utf-8")
        print(f"[OK] Mermaid dependency graph written to: {out_path}")
    else:
        print(mermaid, end="")
    return 0


def _cmd_estimate(args: argparse.Namespace) -> int:
    inventory = ServerInventory.from_json_file(args.inventory)
    plan = load_plan(args.waves)
    profile = ThroughputProfile(
        backup_mb_per_sec=args.backup_mbps,
        network_mb_per_sec=args.network_mbps,
        restore_mb_per_sec=args.restore_mbps,
        checkdb_mb_per_sec=args.checkdb_mbps,
        compression_ratio=args.compression_ratio,
        log_churn_pct=args.log_churn_pct,
        parallel_streams=args.parallel,
        per_db_overhead_minutes=args.overhead_minutes,
        maintenance_window_minutes=args.window_minutes,
    )
    report = estimate_migration(inventory=inventory, plan=plan, profile=profile)

    if args.format == "json":
        rendered = json.dumps(report.to_dict(), indent=2) + "\n"
    else:
        rendered = format_estimate_markdown(report)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8", newline="\n")
        print(f"[OK] Cutover estimate ({args.format}) written to: {out_path}")
    else:
        print(rendered, end="")

    if args.strict_sla and not report.all_waves_fit_window:
        waves_list = ", ".join(str(w) for w in report.breaching_waves)
        print(
            f"[SLA-BREACH] Wave(s) {waves_list} exceed maintenance window SLA "
            f"of {profile.maintenance_window_minutes:.1f} min.",
            file=sys.stderr,
        )
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mssql-wave-kit",
        description="Read-only SQL Server wave migration planner and dbatools PowerShell generator.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Analyze inventory.json and emit a draft waves.yml")
    p_plan.add_argument("--inventory", required=True, help="Path to read-only inventory.json")
    p_plan.add_argument("--source", default="", help="Override source instance name")
    p_plan.add_argument("--target", required=True, help="Destination SQL Server instance name")
    p_plan.add_argument("--backup-share", required=True, help="Shared UNC backup staging path")
    p_plan.add_argument("--output", required=True, help="Output path for draft waves.yml")
    p_plan.set_defaults(func=_cmd_plan)

    p_val = sub.add_parser("validate", help="Validate waves.yml against inventory and dependencies")
    p_val.add_argument("--inventory", required=True, help="Path to read-only inventory.json")
    p_val.add_argument("--waves", required=True, help="Path to waves.yml")
    p_val.add_argument(
        "--allow-unapproved",
        action="store_true",
        help="Validate structure/dependencies without enforcing approved: true",
    )
    p_val.set_defaults(func=_cmd_validate)

    p_gen = sub.add_parser("generate", help="Generate safety-checked dbatools PowerShell scripts")
    p_gen.add_argument("--inventory", required=True, help="Path to read-only inventory.json")
    p_gen.add_argument("--waves", required=True, help="Path to DBA-approved waves.yml")
    p_gen.add_argument("--output-dir", required=True, help="Directory for generated .ps1 scripts")
    p_gen.add_argument(
        "--allow-unapproved",
        action="store_true",
        help="Bypass approval gate for dry-run rehearsals only",
    )
    p_gen.set_defaults(func=_cmd_generate)

    p_graph = sub.add_parser("graph", help="Export cross-database dependency graph in Mermaid format")
    p_graph.add_argument("--inventory", required=True, help="Path to read-only inventory.json")
    p_graph.add_argument("--waves", default="", help="Optional waves.yml to overlay wave subgraphs")
    p_graph.add_argument("--output", default="", help="Optional output file path (.mmd)")
    p_graph.set_defaults(func=_cmd_graph)

    p_est = sub.add_parser(
        "estimate",
        help="Estimate wave pre-stage, cutover downtime, post-cutover validation, and SLA compliance",
    )
    p_est.add_argument("--inventory", required=True, help="Path to read-only inventory.json")
    p_est.add_argument("--waves", required=True, help="Path to waves.yml")
    p_est.add_argument(
        "--window-minutes",
        type=float,
        default=60.0,
        help="Maintenance window cutover downtime SLA in minutes (default: 60.0)",
    )
    p_est.add_argument(
        "--parallel",
        type=int,
        default=2,
        help="Concurrent database streams per wave (default: 2)",
    )
    p_est.add_argument(
        "--backup-mbps",
        type=float,
        default=250.0,
        help="Source backup read throughput in MB/s (default: 250.0)",
    )
    p_est.add_argument(
        "--network-mbps",
        type=float,
        default=125.0,
        help="Network transfer throughput in MB/s (default: 125.0)",
    )
    p_est.add_argument(
        "--restore-mbps",
        type=float,
        default=200.0,
        help="Destination restore write throughput in MB/s (default: 200.0)",
    )
    p_est.add_argument(
        "--checkdb-mbps",
        type=float,
        default=300.0,
        help="Post-cutover DBCC CHECKDB throughput in MB/s (default: 300.0)",
    )
    p_est.add_argument(
        "--compression-ratio",
        type=float,
        default=0.35,
        help="Backup compression ratio in (0.0, 1.0] (default: 0.35)",
    )
    p_est.add_argument(
        "--log-churn-pct",
        type=float,
        default=2.0,
        help="Tail-log / final diff churn percentage of DB size (default: 2.0)",
    )
    p_est.add_argument(
        "--overhead-minutes",
        type=float,
        default=2.0,
        help="Per-database cutover overhead in minutes (default: 2.0)",
    )
    p_est.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown)",
    )
    p_est.add_argument("--output", default="", help="Optional output file path (.md or .json)")
    p_est.add_argument(
        "--strict-sla",
        action="store_true",
        help="Exit with code 1 if any wave's estimated cutover downtime exceeds --window-minutes",
    )
    p_est.set_defaults(func=_cmd_estimate)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except MigrationKitError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
