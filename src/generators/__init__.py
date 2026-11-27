"""Idempotent, safety-checked dbatools PowerShell script generators."""

from __future__ import annotations

from pathlib import Path

from src.estimator import ThroughputProfile
from src.generators.agent import generate_agent_jobs_script
from src.generators.base import GeneratorContext
from src.generators.databases import generate_wave_database_scripts
from src.generators.finalize import generate_finalize_script
from src.generators.security import generate_security_script
from src.generators.server_objects import generate_server_objects_script
from src.models import MigrationPlan, ServerInventory
from src.planner import validate_plan


def generate_all_scripts(
    inventory: ServerInventory,
    plan: MigrationPlan,
    output_dir: str | Path,
    require_approval: bool = True,
    throughput_profile: ThroughputProfile | None = None,
) -> list[Path]:
    """Validate plan against inventory and emit all dbatools PowerShell migration scripts."""
    validate_plan(plan, inventory, require_approval=require_approval, raise_on_error=True)

    ctx = GeneratorContext(
        inventory=inventory,
        plan=plan,
        throughput_profile=throughput_profile,
    )
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    written.append(generate_security_script(ctx, out_path))
    written.append(generate_server_objects_script(ctx, out_path))
    written.extend(generate_wave_database_scripts(ctx, out_path))
    written.append(generate_agent_jobs_script(ctx, out_path))
    written.append(generate_finalize_script(ctx, out_path))
    return written


__all__ = [
    "GeneratorContext",
    "generate_all_scripts",
    "generate_security_script",
    "generate_server_objects_script",
    "generate_wave_database_scripts",
    "generate_agent_jobs_script",
    "generate_finalize_script",
]
