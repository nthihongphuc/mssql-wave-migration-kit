"""Shared pytest fixtures for mssql-wave-migration-kit."""

from __future__ import annotations

from pathlib import Path
import pytest

from src.models import MigrationPlan, ServerInventory
from src.planner import load_plan


REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_INVENTORY_PATH = REPO_ROOT / "fixtures" / "sql-src-01" / "inventory.json"
EXAMPLE_WAVES_PATH = REPO_ROOT / "config" / "waves.example.yml"


@pytest.fixture()
def sample_inventory() -> ServerInventory:
    return ServerInventory.from_json_file(FIXTURE_INVENTORY_PATH)


@pytest.fixture()
def approved_plan() -> MigrationPlan:
    return load_plan(EXAMPLE_WAVES_PATH)
