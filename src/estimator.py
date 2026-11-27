"""Deterministic SQL Server wave cutover duration and maintenance-window estimator.

Models physical SQL Server migration phases per database and per wave:
1. Pre-Stage / Online Seeding (zero application downtime for ``log_shipping`` and
   ``backup_restore_norecovery``; 0 minutes for single-window ``backup_restore``):
   - Full backup read on source (``raw_mb / backup_mb_per_sec``)
   - Compressed backup transfer over network (``compressed_mb / network_mb_per_sec``)
   - Full restore write on destination (``raw_mb / restore_mb_per_sec``)
   Scheduled across ``parallel_streams`` using Longest-Processing-Time-First (LPT).
2. Cutover Downtime Window (actual application outage):
   - ``log_shipping`` / ``backup_restore_norecovery``: tail-log (FULL/BULK_LOGGED)
     or final differential (SIMPLE) transfer for ``log_churn_pct`` of DB size
     (0% transfer for source ``is_read_only`` DBs) + ``per_db_overhead_minutes``
     (session quiesce, ``SINGLE_USER``, ``RECOVERY``, orphan-user repair),
     scheduled across ``parallel_streams`` via LPT.
   - ``backup_restore``: full backup + compressed network transfer + restore +
     ``per_db_overhead_minutes`` across ``parallel_streams`` via LPT.
3. Post-Cutover Validation:
   - ``DBCC CHECKDB`` (``raw_mb / checkdb_mb_per_sec``) + sampled ``sp_updatestats``
     (20% of CHECKDB duration), scheduled across ``parallel_streams`` via LPT.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Any, Sequence

from src.models import (
    MigrationPlan,
    ServerInventory,
    VALID_STRATEGIES,
    ValidationError,
    WaveDefinition,
)


MB_PER_GB = 1024.0
UPDATESTATS_RATIO_OF_CHECKDB = 0.20
STAGING_SPACE_SAFETY_MULTIPLIER = 1.5
PRESTAGED_STRATEGIES = frozenset({"log_shipping", "backup_restore_norecovery"})


def _validate_positive_float(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"ThroughputProfile.{name} must be a number, got {type(value).__name__}.")
    if not math.isfinite(value) or value <= 0.0:
        raise ValidationError(f"ThroughputProfile.{name} must be a finite value > 0, got {value!r}.")


def _validate_non_negative_float(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"ThroughputProfile.{name} must be a number, got {type(value).__name__}.")
    if not math.isfinite(value) or value < 0.0:
        raise ValidationError(f"ThroughputProfile.{name} must be a finite value >= 0, got {value!r}.")


@dataclass(frozen=True)
class ThroughputProfile:
    """Configurable throughput and SLA parameters for wave cutover estimation."""

    backup_mb_per_sec: float = 250.0
    network_mb_per_sec: float = 125.0
    restore_mb_per_sec: float = 200.0
    checkdb_mb_per_sec: float = 300.0
    compression_ratio: float = 0.35
    log_churn_pct: float = 2.0
    parallel_streams: int = 2
    per_db_overhead_minutes: float = 2.0
    maintenance_window_minutes: float = 60.0

    def __post_init__(self) -> None:
        _validate_positive_float("backup_mb_per_sec", self.backup_mb_per_sec)
        _validate_positive_float("network_mb_per_sec", self.network_mb_per_sec)
        _validate_positive_float("restore_mb_per_sec", self.restore_mb_per_sec)
        _validate_positive_float("checkdb_mb_per_sec", self.checkdb_mb_per_sec)
        _validate_positive_float("maintenance_window_minutes", self.maintenance_window_minutes)
        _validate_non_negative_float("per_db_overhead_minutes", self.per_db_overhead_minutes)

        if isinstance(self.compression_ratio, bool) or not isinstance(self.compression_ratio, (int, float)):
            raise ValidationError(
                f"ThroughputProfile.compression_ratio must be a number, got {type(self.compression_ratio).__name__}."
            )
        if not math.isfinite(self.compression_ratio) or not (0.0 < self.compression_ratio <= 1.0):
            raise ValidationError(
                f"ThroughputProfile.compression_ratio must be in (0.0, 1.0], got {self.compression_ratio!r}."
            )

        if isinstance(self.log_churn_pct, bool) or not isinstance(self.log_churn_pct, (int, float)):
            raise ValidationError(
                f"ThroughputProfile.log_churn_pct must be a number, got {type(self.log_churn_pct).__name__}."
            )
        if not math.isfinite(self.log_churn_pct) or not (0.0 <= self.log_churn_pct <= 100.0):
            raise ValidationError(
                f"ThroughputProfile.log_churn_pct must be in [0.0, 100.0], got {self.log_churn_pct!r}."
            )

        if isinstance(self.parallel_streams, bool) or not isinstance(self.parallel_streams, int):
            raise ValidationError(
                f"ThroughputProfile.parallel_streams must be an integer >= 1, got {self.parallel_streams!r}."
            )
        if self.parallel_streams < 1:
            raise ValidationError(
                f"ThroughputProfile.parallel_streams must be >= 1, got {self.parallel_streams!r}."
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_mb_per_sec": float(self.backup_mb_per_sec),
            "network_mb_per_sec": float(self.network_mb_per_sec),
            "restore_mb_per_sec": float(self.restore_mb_per_sec),
            "checkdb_mb_per_sec": float(self.checkdb_mb_per_sec),
            "compression_ratio": float(self.compression_ratio),
            "log_churn_pct": float(self.log_churn_pct),
            "parallel_streams": int(self.parallel_streams),
            "per_db_overhead_minutes": float(self.per_db_overhead_minutes),
            "maintenance_window_minutes": float(self.maintenance_window_minutes),
        }


@dataclass(frozen=True)
class StreamSchedule:
    """Result of Longest-Processing-Time-First (LPT) parallel stream scheduling."""

    makespan_minutes: float
    stream_loads_minutes: tuple[float, ...]
    stream_databases: tuple[tuple[str, ...], ...]


def schedule_lpt(tasks: Sequence[tuple[str, float]], parallel_streams: int) -> StreamSchedule:
    """Schedule named task durations across parallel streams using LPT makespan scheduling.

    Tasks are sorted by descending duration with deterministic alphabetical tie-breaking,
    then greedily assigned to the stream with the lowest cumulative load.
    """
    if isinstance(parallel_streams, bool) or not isinstance(parallel_streams, int) or parallel_streams < 1:
        raise ValidationError(f"parallel_streams must be an integer >= 1, got {parallel_streams!r}.")
    if not tasks:
        return StreamSchedule(makespan_minutes=0.0, stream_loads_minutes=(), stream_databases=())

    for name, duration in tasks:
        if not math.isfinite(duration) or duration < 0.0:
            raise ValidationError(f"Task '{name}' duration must be finite and >= 0, got {duration!r}.")

    worker_count = min(parallel_streams, len(tasks))
    loads = [0.0] * worker_count
    buckets: list[list[str]] = [[] for _ in range(worker_count)]

    ordered = sorted(tasks, key=lambda item: (-item[1], item[0].lower(), item[0]))
    for name, duration in ordered:
        min_idx = min(range(worker_count), key=lambda idx: (loads[idx], idx))
        loads[min_idx] += duration
        buckets[min_idx].append(name)

    return StreamSchedule(
        makespan_minutes=max(loads),
        stream_loads_minutes=tuple(loads),
        stream_databases=tuple(tuple(b) for b in buckets),
    )


@dataclass(frozen=True)
class DatabaseEstimate:
    """Detailed per-database timing estimate for pre-stage, cutover, and post-cutover validation."""

    name: str
    size_gb: float
    recovery_model: str
    is_read_only: bool
    cutover_mechanism: str
    compressed_backup_gb: float
    full_backup_minutes: float
    full_network_minutes: float
    full_restore_minutes: float
    prestage_minutes: float
    cutover_transfer_minutes: float
    overhead_minutes: float
    cutover_downtime_minutes: float
    checkdb_minutes: float
    updatestats_minutes: float
    post_cutover_validation_minutes: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "size_gb": round(self.size_gb, 2),
            "recovery_model": self.recovery_model,
            "is_read_only": self.is_read_only,
            "cutover_mechanism": self.cutover_mechanism,
            "compressed_backup_gb": round(self.compressed_backup_gb, 2),
            "full_backup_minutes": round(self.full_backup_minutes, 2),
            "full_network_minutes": round(self.full_network_minutes, 2),
            "full_restore_minutes": round(self.full_restore_minutes, 2),
            "prestage_minutes": round(self.prestage_minutes, 2),
            "cutover_transfer_minutes": round(self.cutover_transfer_minutes, 2),
            "overhead_minutes": round(self.overhead_minutes, 2),
            "cutover_downtime_minutes": round(self.cutover_downtime_minutes, 2),
            "checkdb_minutes": round(self.checkdb_minutes, 2),
            "updatestats_minutes": round(self.updatestats_minutes, 2),
            "post_cutover_validation_minutes": round(self.post_cutover_validation_minutes, 2),
        }


@dataclass(frozen=True)
class WaveEstimate:
    """Aggregated timing and maintenance-window SLA evaluation for a single migration wave."""

    wave_number: int
    wave_name: str
    strategy: str
    maintenance_window_utc: str
    database_count: int
    total_size_gb: float
    compressed_backup_gb: float
    recommended_staging_gb: float
    parallel_streams_used: int
    prestage_minutes: float
    cutover_downtime_minutes: float
    post_cutover_validation_minutes: float
    total_elapsed_minutes: float
    maintenance_window_minutes: float
    fits_window: bool
    headroom_minutes: float
    databases: tuple[DatabaseEstimate, ...]
    recommendations: tuple[str, ...] = ()
    advisories: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "wave_number": self.wave_number,
            "wave_name": self.wave_name,
            "strategy": self.strategy,
            "maintenance_window_utc": self.maintenance_window_utc,
            "database_count": self.database_count,
            "total_size_gb": round(self.total_size_gb, 2),
            "compressed_backup_gb": round(self.compressed_backup_gb, 2),
            "recommended_staging_gb": round(self.recommended_staging_gb, 2),
            "parallel_streams_used": self.parallel_streams_used,
            "prestage_minutes": round(self.prestage_minutes, 2),
            "cutover_downtime_minutes": round(self.cutover_downtime_minutes, 2),
            "post_cutover_validation_minutes": round(self.post_cutover_validation_minutes, 2),
            "total_elapsed_minutes": round(self.total_elapsed_minutes, 2),
            "maintenance_window_minutes": round(self.maintenance_window_minutes, 2),
            "fits_window": self.fits_window,
            "headroom_minutes": round(self.headroom_minutes, 2),
            "status": "PASS" if self.fits_window else "BREACH",
            "databases": [db.to_dict() for db in self.databases],
            "recommendations": list(self.recommendations),
            "advisories": list(self.advisories),
        }


@dataclass(frozen=True)
class MigrationEstimateReport:
    """Full cutover duration and SLA compliance report across all migration waves."""

    source_instance: str
    target_instance: str
    profile: ThroughputProfile
    waves: tuple[WaveEstimate, ...]
    total_databases: int
    total_size_gb: float
    total_compressed_backup_gb: float
    max_wave_staging_gb: float
    total_prestage_minutes: float
    total_cutover_downtime_minutes: float
    max_wave_cutover_minutes: float
    total_post_cutover_validation_minutes: float
    all_waves_fit_window: bool
    breaching_waves: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_instance": self.source_instance,
            "target_instance": self.target_instance,
            "profile": self.profile.to_dict(),
            "summary": {
                "wave_count": len(self.waves),
                "total_databases": self.total_databases,
                "total_size_gb": round(self.total_size_gb, 2),
                "total_compressed_backup_gb": round(self.total_compressed_backup_gb, 2),
                "max_wave_staging_gb": round(self.max_wave_staging_gb, 2),
                "total_prestage_minutes": round(self.total_prestage_minutes, 2),
                "total_cutover_downtime_minutes": round(self.total_cutover_downtime_minutes, 2),
                "max_wave_cutover_minutes": round(self.max_wave_cutover_minutes, 2),
                "total_post_cutover_validation_minutes": round(
                    self.total_post_cutover_validation_minutes, 2
                ),
                "all_waves_fit_window": self.all_waves_fit_window,
                "breaching_waves": list(self.breaching_waves),
            },
            "waves": [w.to_dict() for w in self.waves],
        }


def _transfer_pipeline_minutes(raw_mb: float, profile: ThroughputProfile) -> tuple[float, float, float]:
    """Compute (backup_min, network_min, restore_min) for a given raw payload in MB."""
    compressed_mb = raw_mb * profile.compression_ratio
    backup_min = (raw_mb / profile.backup_mb_per_sec) / 60.0
    network_min = (compressed_mb / profile.network_mb_per_sec) / 60.0
    restore_min = (raw_mb / profile.restore_mb_per_sec) / 60.0
    return backup_min, network_min, restore_min


def _estimate_database(
    inventory: ServerInventory,
    raw_db_name: str,
    strategy: str,
    wave_number: int,
    profile: ThroughputProfile,
) -> DatabaseEstimate:
    db_info = inventory.resolve_database(raw_db_name)
    if db_info is None:
        raise ValidationError(
            f"Wave {wave_number} references unknown database '{raw_db_name}' not in inventory."
        )
    if not math.isfinite(db_info.size_gb) or db_info.size_gb < 0.0:
        raise ValidationError(
            f"Database '{db_info.name}' has invalid size_gb={db_info.size_gb!r}; must be >= 0."
        )

    raw_mb = db_info.size_gb * MB_PER_GB
    compressed_gb = db_info.size_gb * profile.compression_ratio
    full_backup_min, full_network_min, full_restore_min = _transfer_pipeline_minutes(raw_mb, profile)
    full_total_min = full_backup_min + full_network_min + full_restore_min

    if strategy in PRESTAGED_STRATEGIES:
        prestage_min = full_total_min
        if db_info.is_read_only:
            cutover_mechanism = "recovery-only"
            cutover_transfer_min = 0.0
        else:
            cutover_mechanism = "final-diff" if db_info.recovery_model == "SIMPLE" else "tail-log"
            delta_mb = raw_mb * (profile.log_churn_pct / 100.0)
            d_bkp, d_net, d_res = _transfer_pipeline_minutes(delta_mb, profile)
            cutover_transfer_min = d_bkp + d_net + d_res
    else:
        prestage_min = 0.0
        cutover_mechanism = "full-backup-restore"
        cutover_transfer_min = full_total_min

    overhead_min = float(profile.per_db_overhead_minutes)
    cutover_downtime_min = cutover_transfer_min + overhead_min

    checkdb_min = (raw_mb / profile.checkdb_mb_per_sec) / 60.0
    updatestats_min = checkdb_min * UPDATESTATS_RATIO_OF_CHECKDB
    post_validation_min = checkdb_min + updatestats_min

    return DatabaseEstimate(
        name=db_info.name,
        size_gb=db_info.size_gb,
        recovery_model=db_info.recovery_model,
        is_read_only=db_info.is_read_only,
        cutover_mechanism=cutover_mechanism,
        compressed_backup_gb=compressed_gb,
        full_backup_minutes=full_backup_min,
        full_network_minutes=full_network_min,
        full_restore_minutes=full_restore_min,
        prestage_minutes=prestage_min,
        cutover_transfer_minutes=cutover_transfer_min,
        overhead_minutes=overhead_min,
        cutover_downtime_minutes=cutover_downtime_min,
        checkdb_minutes=checkdb_min,
        updatestats_minutes=updatestats_min,
        post_cutover_validation_minutes=post_validation_min,
    )


def _compute_wave_cutover_makespan(
    inventory: ServerInventory,
    wave: WaveDefinition,
    profile: ThroughputProfile,
) -> float:
    db_estimates = [
        _estimate_database(inventory, db_name, wave.strategy, wave.wave_number, profile)
        for db_name in wave.databases
    ]
    return schedule_lpt(
        [(d.name, d.cutover_downtime_minutes) for d in db_estimates],
        profile.parallel_streams,
    ).makespan_minutes


def _build_sla_recommendations(
    inventory: ServerInventory,
    wave: WaveDefinition,
    db_estimates: Sequence[DatabaseEstimate],
    cutover_minutes: float,
    profile: ThroughputProfile,
) -> tuple[str, ...]:
    recs: list[str] = []
    window_min = profile.maintenance_window_minutes
    largest_db = max(db_estimates, key=lambda d: (d.cutover_downtime_minutes, d.size_gb))

    if wave.strategy == "backup_restore":
        alt_wave = replace(wave, strategy="log_shipping")
        alt_cutover = _compute_wave_cutover_makespan(inventory, alt_wave, profile)
        recs.append(
            f"Switch Wave {wave.wave_number} strategy from 'backup_restore' to 'log_shipping' "
            f"to move full seeding out of the cutover window (reduces cutover downtime from "
            f"{cutover_minutes:.1f} min to {alt_cutover:.1f} min)."
        )

    if len(db_estimates) > profile.parallel_streams:
        target_streams = min(len(db_estimates), max(profile.parallel_streams * 2, profile.parallel_streams + 1))
        alt_profile = replace(profile, parallel_streams=target_streams)
        alt_cutover = _compute_wave_cutover_makespan(inventory, wave, alt_profile)
        if alt_cutover < cutover_minutes - 0.05:
            recs.append(
                f"Increase parallel_streams from {profile.parallel_streams} to {target_streams} "
                f"(reduces cutover downtime from {cutover_minutes:.1f} min to {alt_cutover:.1f} min; "
                "confirm storage and network bandwidth sustain concurrency)."
            )

    if wave.strategy in PRESTAGED_STRATEGIES:
        if profile.log_churn_pct > 0.5:
            recs.append(
                f"Execute an extra LogSync pass immediately before T-0 to cut final log/diff churn "
                f"below {profile.log_churn_pct:.1f}% (largest bottleneck DB: '{largest_db.name}' at "
                f"{largest_db.size_gb:.1f} GB / {largest_db.cutover_downtime_minutes:.1f} min)."
            )
    elif len(db_estimates) > 1:
        recs.append(
            f"Pre-stage or split largest database '{largest_db.name}' ({largest_db.size_gb:.1f} GB, "
            f"{largest_db.cutover_downtime_minutes:.1f} min) into a dedicated wave if dependencies allow."
        )

    recommended_window = math.ceil(cutover_minutes * 1.25)
    if largest_db.cutover_downtime_minutes > window_min or not recs:
        recs.append(
            f"Extend the Wave {wave.wave_number} maintenance window to at least {recommended_window} min "
            "(includes 25% contingency buffer) or increase backup/network throughput."
        )
    else:
        recs.append(
            f"Alternatively, negotiate a {recommended_window}-minute maintenance window "
            "(estimated cutover + 25% contingency buffer)."
        )

    return tuple(recs)


def estimate_wave(
    inventory: ServerInventory,
    wave: WaveDefinition,
    profile: ThroughputProfile | None = None,
) -> WaveEstimate:
    """Estimate Pre-Stage, Cutover Downtime, and Post-Cutover Validation durations for a single wave."""
    active_profile = profile if profile is not None else ThroughputProfile()

    if wave.strategy not in VALID_STRATEGIES:
        raise ValidationError(
            f"Wave {wave.wave_number} ('{wave.name}') uses invalid strategy '{wave.strategy}'. "
            f"Valid strategies: {sorted(VALID_STRATEGIES)}."
        )
    if not wave.databases:
        raise ValidationError(f"Wave {wave.wave_number} ('{wave.name}') contains no databases.")

    db_estimates = tuple(
        _estimate_database(inventory, db_name, wave.strategy, wave.wave_number, active_profile)
        for db_name in wave.databases
    )

    streams_used = min(active_profile.parallel_streams, len(db_estimates))
    prestage_sched = schedule_lpt(
        [(d.name, d.prestage_minutes) for d in db_estimates],
        active_profile.parallel_streams,
    )
    cutover_sched = schedule_lpt(
        [(d.name, d.cutover_downtime_minutes) for d in db_estimates],
        active_profile.parallel_streams,
    )
    validation_sched = schedule_lpt(
        [(d.name, d.post_cutover_validation_minutes) for d in db_estimates],
        active_profile.parallel_streams,
    )

    total_size_gb = sum(d.size_gb for d in db_estimates)
    compressed_gb = sum(d.compressed_backup_gb for d in db_estimates)
    staging_gb = compressed_gb * STAGING_SPACE_SAFETY_MULTIPLIER

    prestage_min = prestage_sched.makespan_minutes
    cutover_min = cutover_sched.makespan_minutes
    validation_min = validation_sched.makespan_minutes
    total_elapsed_min = prestage_min + cutover_min + validation_min

    headroom_min = active_profile.maintenance_window_minutes - cutover_min
    fits_window = cutover_min <= active_profile.maintenance_window_minutes

    recommendations: tuple[str, ...] = ()
    if not fits_window:
        recommendations = _build_sla_recommendations(
            inventory=inventory,
            wave=wave,
            db_estimates=db_estimates,
            cutover_minutes=cutover_min,
            profile=active_profile,
        )

    advisories: list[str] = []
    if wave.strategy in PRESTAGED_STRATEGIES:
        simple_dbs = [d.name for d in db_estimates if d.recovery_model == "SIMPLE" and not d.is_read_only]
        if simple_dbs:
            advisories.append(
                f"SIMPLE recovery database(s) ({', '.join(simple_dbs)}) cut over via final DIFF backup; "
                "minimize elapsed time between Seed and Cutover (or take a pre-cutover DIFF) to keep churn bounded."
            )

    return WaveEstimate(
        wave_number=wave.wave_number,
        wave_name=wave.name,
        strategy=wave.strategy,
        maintenance_window_utc=wave.maintenance_window_utc,
        database_count=len(db_estimates),
        total_size_gb=total_size_gb,
        compressed_backup_gb=compressed_gb,
        recommended_staging_gb=staging_gb,
        parallel_streams_used=streams_used,
        prestage_minutes=prestage_min,
        cutover_downtime_minutes=cutover_min,
        post_cutover_validation_minutes=validation_min,
        total_elapsed_minutes=total_elapsed_min,
        maintenance_window_minutes=active_profile.maintenance_window_minutes,
        fits_window=fits_window,
        headroom_minutes=headroom_min,
        databases=db_estimates,
        recommendations=recommendations,
        advisories=tuple(advisories),
    )


def estimate_migration(
    inventory: ServerInventory,
    plan: MigrationPlan,
    profile: ThroughputProfile | None = None,
) -> MigrationEstimateReport:
    """Estimate cutover timings and maintenance-window SLA compliance for every wave in a plan."""
    active_profile = profile if profile is not None else ThroughputProfile()
    if not plan.waves:
        raise ValidationError("Migration plan must define at least one wave to estimate.")

    ordered_waves = sorted(plan.waves, key=lambda w: w.wave_number)
    wave_estimates = tuple(
        estimate_wave(inventory, wave, profile=active_profile) for wave in ordered_waves
    )

    breaching = tuple(w.wave_number for w in wave_estimates if not w.fits_window)

    return MigrationEstimateReport(
        source_instance=plan.source_instance,
        target_instance=plan.target_instance,
        profile=active_profile,
        waves=wave_estimates,
        total_databases=sum(w.database_count for w in wave_estimates),
        total_size_gb=sum(w.total_size_gb for w in wave_estimates),
        total_compressed_backup_gb=sum(w.compressed_backup_gb for w in wave_estimates),
        max_wave_staging_gb=max((w.recommended_staging_gb for w in wave_estimates), default=0.0),
        total_prestage_minutes=sum(w.prestage_minutes for w in wave_estimates),
        total_cutover_downtime_minutes=sum(w.cutover_downtime_minutes for w in wave_estimates),
        max_wave_cutover_minutes=max((w.cutover_downtime_minutes for w in wave_estimates), default=0.0),
        total_post_cutover_validation_minutes=sum(
            w.post_cutover_validation_minutes for w in wave_estimates
        ),
        all_waves_fit_window=(len(breaching) == 0),
        breaching_waves=breaching,
    )


def format_estimate_markdown(report: MigrationEstimateReport) -> str:
    """Render a MigrationEstimateReport as a DBA-ready Markdown summary."""
    p = report.profile
    overall_status = (
        "PASS (all waves within SLA)"
        if report.all_waves_fit_window
        else f"BREACH (Wave(s) {', '.join(str(w) for w in report.breaching_waves)} exceed SLA)"
    )

    lines: list[str] = [
        "# SQL Server Wave Migration Cutover Estimate",
        "",
        f"- **Source -> Target:** `{report.source_instance}` -> `{report.target_instance}`",
        f"- **Maintenance Window SLA:** `{p.maintenance_window_minutes:.1f} min` | **Overall Status:** **{overall_status}**",
        (
            f"- **Throughput Profile:** Backup `{p.backup_mb_per_sec:.0f} MB/s`, "
            f"Network `{p.network_mb_per_sec:.0f} MB/s`, Restore `{p.restore_mb_per_sec:.0f} MB/s`, "
            f"CHECKDB `{p.checkdb_mb_per_sec:.0f} MB/s`, Compression `{p.compression_ratio:.2f}`, "
            f"Log Churn `{p.log_churn_pct:.1f}%`, Streams `{p.parallel_streams}`, "
            f"Overhead `{p.per_db_overhead_minutes:.1f} min/DB`"
        ),
        "",
        "## Wave Summary",
        "",
        "| Wave | Name | Strategy | DBs | Size (GB) | Compressed (GB) | Pre-Stage (Online) | Cutover Downtime | Post-Cutover Validation | Headroom | SLA |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]

    for w in report.waves:
        status = "PASS" if w.fits_window else "BREACH"
        headroom_str = f"{w.headroom_minutes:+.1f} min"
        lines.append(
            f"| {w.wave_number} | `{w.wave_name}` | `{w.strategy}` | {w.database_count} | "
            f"{w.total_size_gb:.1f} | {w.compressed_backup_gb:.1f} | "
            f"{w.prestage_minutes:.1f} min | **{w.cutover_downtime_minutes:.1f} min** | "
            f"{w.post_cutover_validation_minutes:.1f} min | {headroom_str} | {status} |"
        )

    lines.extend(
        [
            "",
            "## Totals & Staging Capacity",
            "",
            f"- **Total Databases / Raw Size:** {report.total_databases} DB(s), {report.total_size_gb:.1f} GB",
            f"- **Total Compressed Backup Footprint:** {report.total_compressed_backup_gb:.1f} GB",
            f"- **Minimum Staging Share Free Space (1.5x largest wave):** {report.max_wave_staging_gb:.1f} GB",
            f"- **Cumulative Pre-Stage (Online, Zero Downtime):** {report.total_prestage_minutes:.1f} min",
            f"- **Peak Single-Wave Cutover Downtime:** {report.max_wave_cutover_minutes:.1f} min (cumulative: {report.total_cutover_downtime_minutes:.1f} min)",
            f"- **Cumulative Post-Cutover Validation (CHECKDB + stats):** {report.total_post_cutover_validation_minutes:.1f} min",
            "",
            "## Per-Wave Database Breakdown",
        ]
    )

    for w in report.waves:
        lines.extend(
            [
                "",
                f"### Wave {w.wave_number}: `{w.wave_name}` (`{w.strategy}`, streams={w.parallel_streams_used})",
                "",
                "| Database | Size (GB) | Recovery | Cutover Mechanism | Pre-Stage | Cutover (Transfer + Overhead) | Validation |",
                "|---|---:|---|---|---:|---:|---:|",
            ]
        )
        for d in w.databases:
            lines.append(
                f"| `{d.name}` | {d.size_gb:.1f} | {d.recovery_model} | `{d.cutover_mechanism}` | "
                f"{d.prestage_minutes:.1f} min | {d.cutover_downtime_minutes:.1f} min "
                f"({d.cutover_transfer_minutes:.1f} + {d.overhead_minutes:.1f}) | "
                f"{d.post_cutover_validation_minutes:.1f} min |"
            )

        if w.recommendations:
            lines.append("")
            lines.append("**SLA Remediation Recommendations:**")
            for rec in w.recommendations:
                lines.append(f"- {rec}")

        if w.advisories:
            lines.append("")
            lines.append("**DBA Advisories:**")
            for adv in w.advisories:
                lines.append(f"- {adv}")

    return "\n".join(lines) + "\n"
