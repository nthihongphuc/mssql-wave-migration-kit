"""Unit and CLI tests for deterministic wave cutover & maintenance-window estimation."""

from __future__ import annotations

from dataclasses import replace
import json
import math
from pathlib import Path
import pytest

from src.cli import main as cli_main
from src.estimator import (
    ThroughputProfile,
    estimate_migration,
    estimate_wave,
    format_estimate_markdown,
    schedule_lpt,
)
from src.models import (
    DatabaseInfo,
    InstanceMetadata,
    MigrationPlan,
    ServerInventory,
    ValidationError,
    WaveDefinition,
)
from tests.conftest import EXAMPLE_WAVES_PATH, FIXTURE_INVENTORY_PATH


def test_schedule_lpt_1_vs_2_vs_4_streams() -> None:
    tasks = [
        ("db_small", 10.0),
        ("db_large", 40.0),
        ("db_medium", 25.0),
        ("db_xlarge", 50.0),
    ]

    s1 = schedule_lpt(tasks, parallel_streams=1)
    assert math.isclose(s1.makespan_minutes, 125.0)
    assert s1.stream_databases == (("db_xlarge", "db_large", "db_medium", "db_small"),)

    # LPT order: 50 -> S0(50); 40 -> S1(40); 25 -> S1(65); 10 -> S0(60) => makespan 65.0
    s2 = schedule_lpt(tasks, parallel_streams=2)
    assert math.isclose(s2.makespan_minutes, 65.0)
    assert s2.stream_databases == (("db_xlarge", "db_small"), ("db_large", "db_medium"))

    # 4 streams => each DB runs on its own stream => makespan equals largest task (50.0)
    s4 = schedule_lpt(tasks, parallel_streams=4)
    assert math.isclose(s4.makespan_minutes, 50.0)
    assert len(s4.stream_databases) == 4
    assert s4.makespan_minutes < s2.makespan_minutes < s1.makespan_minutes

    # More streams than tasks caps active streams at task count
    s8 = schedule_lpt(tasks, parallel_streams=8)
    assert math.isclose(s8.makespan_minutes, 50.0)
    assert len(s8.stream_databases) == 4

    # Empty tasks returns 0 makespan
    empty = schedule_lpt([], parallel_streams=2)
    assert empty.makespan_minutes == 0.0
    assert empty.stream_databases == ()


def test_wave_parallel_scaling_1_vs_2_vs_4_streams(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    wave2 = approved_plan.waves[1]  # 4 DBs: 240, 185.4, 92.8, 44.2 GB

    est_1 = estimate_wave(sample_inventory, wave2, ThroughputProfile(parallel_streams=1))
    est_2 = estimate_wave(sample_inventory, wave2, ThroughputProfile(parallel_streams=2))
    est_4 = estimate_wave(sample_inventory, wave2, ThroughputProfile(parallel_streams=4))

    assert est_1.parallel_streams_used == 1
    assert est_2.parallel_streams_used == 2
    assert est_4.parallel_streams_used == 4

    assert est_4.prestage_minutes < est_2.prestage_minutes < est_1.prestage_minutes
    assert est_4.cutover_downtime_minutes < est_2.cutover_downtime_minutes < est_1.cutover_downtime_minutes
    assert (
        est_4.post_cutover_validation_minutes
        < est_2.post_cutover_validation_minutes
        < est_1.post_cutover_validation_minutes
    )

    # At 4 streams for 4 DBs, makespan must match the single largest DB (retail_reporting, 240 GB)
    largest_db = max(est_4.databases, key=lambda d: d.size_gb)
    assert largest_db.name == "retail_reporting"
    assert math.isclose(est_4.prestage_minutes, largest_db.prestage_minutes)
    assert math.isclose(est_4.cutover_downtime_minutes, largest_db.cutover_downtime_minutes)


def test_log_shipping_vs_backup_restore_downtime_delta(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    wave2_ls = approved_plan.waves[1]
    wave2_br = replace(wave2_ls, strategy="backup_restore")
    wave2_nr = replace(wave2_ls, strategy="backup_restore_norecovery")

    profile = ThroughputProfile()
    est_ls = estimate_wave(sample_inventory, wave2_ls, profile)
    est_br = estimate_wave(sample_inventory, wave2_br, profile)
    est_nr = estimate_wave(sample_inventory, wave2_nr, profile)

    # log_shipping moves full seeding out of the cutover window
    assert est_ls.prestage_minutes > 50.0
    assert est_ls.cutover_downtime_minutes < 10.0
    assert est_ls.fits_window is True
    assert est_ls.headroom_minutes > 50.0
    assert est_ls.recommendations == ()

    # backup_restore_norecovery shares the pre-staged seeding path
    assert math.isclose(est_nr.prestage_minutes, est_ls.prestage_minutes)
    assert math.isclose(est_nr.cutover_downtime_minutes, est_ls.cutover_downtime_minutes)

    # backup_restore absorbs the entire full seed inside the cutover downtime window -> SLA breach
    assert est_br.prestage_minutes == 0.0
    assert est_br.cutover_downtime_minutes > est_ls.cutover_downtime_minutes * 10
    assert est_br.cutover_downtime_minutes > profile.maintenance_window_minutes
    assert est_br.fits_window is False
    assert est_br.headroom_minutes < 0.0
    assert any("log_shipping" in rec for rec in est_br.recommendations)

    # Mechanism checks: SIMPLE recovery uses final-diff + emits advisory; FULL uses tail-log
    db_by_name = {d.name: d for d in est_ls.databases}
    assert db_by_name["retail_core"].cutover_mechanism == "tail-log"
    assert db_by_name["retail_reporting"].cutover_mechanism == "final-diff"
    assert any("SIMPLE recovery" in adv for adv in est_ls.advisories)


def test_readonly_database_has_zero_cutover_transfer_in_log_shipping() -> None:
    inv = ServerInventory(
        schema_version="1.0",
        collected_at="2026-11-18T00:00:00Z",
        collection_mode="READ_ONLY",
        instance=InstanceMetadata(server_name="sql-src-01.corp.example"),
        databases=(
            DatabaseInfo(name="archive_ro", recovery_model="FULL", size_gb=120.0, is_read_only=True),
        ),
    )
    wave = WaveDefinition(
        wave_number=1,
        name="wave-1-archive",
        strategy="log_shipping",
        databases=("ARCHIVE_RO",),  # case-insensitive resolution check
    )
    est = estimate_wave(inv, wave, ThroughputProfile(per_db_overhead_minutes=2.0))
    db_est = est.databases[0]
    assert db_est.name == "archive_ro"
    assert db_est.cutover_mechanism == "recovery-only"
    assert db_est.cutover_transfer_minutes == 0.0
    assert math.isclose(db_est.cutover_downtime_minutes, 2.0)
    assert db_est.prestage_minutes > 20.0


def test_sla_breach_detection_and_actionable_recommendations(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    # Scenario 1: backup_restore on Wave 2 breaches default 60m SLA
    br_plan = replace(
        approved_plan,
        waves=(approved_plan.waves[0], replace(approved_plan.waves[1], strategy="backup_restore")),
    )
    report_br = estimate_migration(sample_inventory, br_plan)
    assert report_br.all_waves_fit_window is False
    assert report_br.breaching_waves == (2,)
    w2_br = report_br.waves[1]
    assert w2_br.fits_window is False
    assert w2_br.headroom_minutes < 0.0
    assert any("log_shipping" in rec for rec in w2_br.recommendations)
    assert any("parallel_streams" in rec for rec in w2_br.recommendations)

    # Scenario 2: tight window with 1 stream on log_shipping triggers parallel_streams + LogSync advice
    tight_profile = ThroughputProfile(parallel_streams=1, maintenance_window_minutes=6.0)
    report_tight = estimate_migration(sample_inventory, approved_plan, profile=tight_profile)
    assert report_tight.all_waves_fit_window is False
    assert report_tight.breaching_waves == (2,)
    w2_tight = report_tight.waves[1]
    assert any("parallel_streams" in rec for rec in w2_tight.recommendations)
    assert any("LogSync" in rec for rec in w2_tight.recommendations)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"backup_mb_per_sec": 0.0},
        {"backup_mb_per_sec": -250.0},
        {"network_mb_per_sec": -10.0},
        {"restore_mb_per_sec": 0.0},
        {"checkdb_mb_per_sec": -1.0},
        {"maintenance_window_minutes": 0.0},
        {"maintenance_window_minutes": -30.0},
        {"compression_ratio": 0.0},
        {"compression_ratio": -0.2},
        {"compression_ratio": 1.05},
        {"log_churn_pct": -0.5},
        {"log_churn_pct": 105.0},
        {"per_db_overhead_minutes": -1.0},
        {"parallel_streams": 0},
        {"parallel_streams": -2},
        {"parallel_streams": True},  # bool is a subclass of int and must be rejected
        {"backup_mb_per_sec": float("nan")},
        {"network_mb_per_sec": float("inf")},
    ],
)
def test_throughput_profile_rejects_invalid_values(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ThroughputProfile(**kwargs)  # type: ignore[arg-type]


def test_estimator_rejects_unknown_db_or_invalid_strategy(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    bad_db_wave = WaveDefinition(
        wave_number=1,
        name="bad-db",
        strategy="log_shipping",
        databases=("does_not_exist",),
    )
    with pytest.raises(ValidationError, match="unknown database"):
        estimate_wave(sample_inventory, bad_db_wave)

    bad_strat_wave = WaveDefinition(
        wave_number=1,
        name="bad-strategy",
        strategy="magic_teleport",
        databases=("standalone_crm",),
    )
    with pytest.raises(ValidationError, match="invalid strategy"):
        estimate_wave(sample_inventory, bad_strat_wave)

    empty_plan = replace(approved_plan, waves=())
    with pytest.raises(ValidationError, match="at least one wave"):
        estimate_migration(sample_inventory, empty_plan)


def test_markdown_and_json_report_rendering(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    report = estimate_migration(sample_inventory, approved_plan)

    md = format_estimate_markdown(report)
    assert "# SQL Server Wave Migration Cutover Estimate" in md
    assert "PASS (all waves within SLA)" in md
    assert "`wave-1-pilot-standalone-crm`" in md
    assert "`wave-2-retail-core-cluster`" in md
    assert "`retail_reporting`" in md
    assert "`final-diff`" in md
    assert "Minimum Staging Share Free Space" in md

    payload = json.loads(json.dumps(report.to_dict()))
    assert payload["source_instance"] == "sql-src-01.corp.example"
    assert payload["summary"]["all_waves_fit_window"] is True
    assert payload["summary"]["total_databases"] == 5
    assert payload["summary"]["wave_count"] == 2
    assert len(payload["waves"]) == 2
    assert payload["waves"][0]["status"] == "PASS"
    assert payload["waves"][1]["status"] == "PASS"

    # Breach markdown includes SLA Remediation Recommendations section
    breach_report = estimate_migration(
        sample_inventory,
        approved_plan,
        profile=ThroughputProfile(maintenance_window_minutes=3.0),
    )
    breach_md = format_estimate_markdown(breach_report)
    assert "BREACH" in breach_md
    assert "**SLA Remediation Recommendations:**" in breach_md


def test_cli_estimate_strict_sla_exit_codes_and_formats(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Default 60m SLA passes with --strict-sla -> exit 0
    rc_pass = cli_main(
        [
            "estimate",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(EXAMPLE_WAVES_PATH),
            "--window-minutes",
            "60",
            "--parallel",
            "2",
            "--backup-mbps",
            "250",
            "--network-mbps",
            "125",
            "--restore-mbps",
            "200",
            "--strict-sla",
        ]
    )
    out_pass = capsys.readouterr()
    assert rc_pass == 0
    assert "PASS (all waves within SLA)" in out_pass.out
    assert out_pass.err == ""

    # 2. Tight 3m SLA fails with --strict-sla -> exit 1
    rc_breach = cli_main(
        [
            "estimate",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(EXAMPLE_WAVES_PATH),
            "--window-minutes",
            "3",
            "--strict-sla",
        ]
    )
    out_breach = capsys.readouterr()
    assert rc_breach == 1
    assert "BREACH" in out_breach.out
    assert "[SLA-BREACH]" in out_breach.err

    # 3. Without --strict-sla, tight 3m SLA is advisory -> exit 0
    rc_advisory = cli_main(
        [
            "estimate",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(EXAMPLE_WAVES_PATH),
            "--window-minutes",
            "3",
        ]
    )
    capsys.readouterr()
    assert rc_advisory == 0

    # 4. JSON format + --output file
    json_out = tmp_path / "estimate.json"
    rc_json = cli_main(
        [
            "estimate",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(EXAMPLE_WAVES_PATH),
            "--format",
            "json",
            "--output",
            str(json_out),
        ]
    )
    capsys.readouterr()
    assert rc_json == 0
    parsed = json.loads(json_out.read_text(encoding="utf-8"))
    assert parsed["summary"]["all_waves_fit_window"] is True
    assert parsed["profile"]["parallel_streams"] == 2

    # 5. Invalid negative throughput rejected cleanly -> exit 1
    rc_invalid = cli_main(
        [
            "estimate",
            "--inventory",
            str(FIXTURE_INVENTORY_PATH),
            "--waves",
            str(EXAMPLE_WAVES_PATH),
            "--backup-mbps",
            "-100",
        ]
    )
    out_invalid = capsys.readouterr()
    assert rc_invalid == 1
    assert "[ERROR]" in out_invalid.err
