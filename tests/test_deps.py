"""Unit tests for cross-database dependency graph analysis and Mermaid export."""

from __future__ import annotations

from dataclasses import replace
import pytest

from src.deps import build_dependency_graph
from src.models import (
    AgentJobInfo,
    CrossDbDependency,
    DatabaseInfo,
    InstanceMetadata,
    MigrationPlan,
    ServerInventory,
    ValidationError,
    WaveDefinition,
)


def test_connected_components_group_coupled_databases(sample_inventory: ServerInventory) -> None:
    graph = build_dependency_graph(sample_inventory)
    recommendations = graph.recommend_wave_groups()

    assert len(recommendations) == 2
    # Wave 1 should be the isolated low-risk pilot database
    assert recommendations[0].databases == ("standalone_crm",)
    assert recommendations[0].is_coupled_cluster is False
    assert recommendations[0].has_cycle is False

    # Wave 2 should group all 4 coupled retail databases together
    assert recommendations[1].databases == (
        "retail_audit",
        "retail_billing",
        "retail_core",
        "retail_reporting",
    )
    assert recommendations[1].is_coupled_cluster is True
    assert recommendations[1].has_cycle is False


def test_external_dependency_warning_detected(sample_inventory: ServerInventory) -> None:
    graph = build_dependency_graph(sample_inventory)
    warnings = graph.find_external_dependencies()

    assert len(warnings) == 1
    assert warnings[0].source_db == "retail_reporting"
    assert warnings[0].target_db == "legacy_archive"
    assert "external/missing database" in warnings[0].message


def test_cycle_detection_identifies_circular_dependencies() -> None:
    inv = ServerInventory(
        schema_version="1.0",
        collected_at="2026-11-18T00:00:00Z",
        collection_mode="READ_ONLY",
        instance=InstanceMetadata(server_name="sql-src-cycle"),
        databases=(
            DatabaseInfo(name="db_alpha", size_gb=10.0),
            DatabaseInfo(name="db_beta", size_gb=20.0),
            DatabaseInfo(name="db_gamma", size_gb=15.0),
            DatabaseInfo(name="db_solo", size_gb=5.0),
        ),
        cross_db_dependencies=(
            CrossDbDependency("db_alpha", "dbo.p1", "SQL_STORED_PROCEDURE", "db_beta", "dbo.t2"),
            CrossDbDependency("db_beta", "dbo.v2", "VIEW", "db_gamma", "dbo.t3"),
            CrossDbDependency("db_gamma", "dbo.syn1", "SYNONYM", "db_alpha", "dbo.t1"),
        ),
    )
    graph = build_dependency_graph(inv)
    cycles = graph.find_cycles()
    assert cycles == [("db_alpha", "db_beta", "db_gamma")]

    recs = graph.recommend_wave_groups()
    assert recs[0].databases == ("db_solo",)
    assert recs[0].has_cycle is False
    assert recs[1].databases == ("db_alpha", "db_beta", "db_gamma")
    assert recs[1].has_cycle is True


def test_agent_job_coupling_merges_wave_group() -> None:
    inv = ServerInventory(
        schema_version="1.0",
        collected_at="2026-11-18T00:00:00Z",
        collection_mode="READ_ONLY",
        instance=InstanceMetadata(server_name="sql-src-jobs"),
        databases=(
            DatabaseInfo(name="orders_db", size_gb=20.0),
            DatabaseInfo(name="shipping_db", size_gb=10.0),
        ),
        agent_jobs=(
            AgentJobInfo(
                name="Sync_Orders_To_Shipping",
                target_databases=("orders_db", "shipping_db"),
            ),
        ),
    )
    graph = build_dependency_graph(inv)
    assert graph.connected_components(include_job_coupling=True) == [("orders_db", "shipping_db")]
    assert graph.connected_components(include_job_coupling=False) == [("shipping_db",), ("orders_db",)]


def test_mermaid_export_with_and_without_plan(
    sample_inventory: ServerInventory, approved_plan: MigrationPlan
) -> None:
    graph = build_dependency_graph(sample_inventory)

    plain = graph.to_mermaid()
    assert plain.startswith("flowchart LR\n")
    assert "db_retail_billing" in plain
    assert "db_legacy_archive" in plain
    assert "EXTERNAL / NOT IN INVENTORY" in plain
    assert "-.->" in plain

    with_waves = graph.to_mermaid(plan=approved_plan)
    assert 'subgraph wave_1["Wave 1: wave-1-pilot-standalone-crm"]' in with_waves
    assert 'subgraph wave_2["Wave 2: wave-2-retail-core-cluster"]' in with_waves


def test_case_insensitive_sql_server_db_references_resolve_canonically() -> None:
    inv = ServerInventory(
        schema_version="1.0",
        collected_at="2026-11-18T00:00:00Z",
        collection_mode="READ_ONLY",
        instance=InstanceMetadata(server_name="sql-src-ci"),
        databases=(
            DatabaseInfo(name="retail_core", size_gb=100.0),
            DatabaseInfo(name="retail_billing", size_gb=50.0),
        ),
        cross_db_dependencies=(
            # Mixed-case T-SQL reference to existing DB must NOT be treated as external
            CrossDbDependency("Retail_Billing", "dbo.vw_Orders", "VIEW", "RETAIL_CORE", "dbo.Orders"),
            # Self-reference differing only in case must be ignored
            CrossDbDependency("Retail_Core", "dbo.vw_Self", "VIEW", "retail_core", "dbo.Orders"),
        ),
        agent_jobs=(
            AgentJobInfo(
                name="Job_MixedCase",
                target_databases=("RETAIL_BILLING", "Retail_Core"),
            ),
        ),
    )
    graph = build_dependency_graph(inv)
    assert graph.find_external_dependencies() == []
    assert len(graph.internal_edges()) == 1
    edge = graph.internal_edges()[0]
    assert edge.source_db == "retail_billing"
    assert edge.target_db == "retail_core"
    assert graph.connected_components() == [("retail_billing", "retail_core")]

    mixed_plan = MigrationPlan(
        schema_version="1.0",
        source_instance="sql-src-ci",
        target_instance="sql-dst-ci",
        backup_share=r"\\nas\share",
        approved=True,
        approved_by="dba@corp.example",
        waves=(
            WaveDefinition(
                wave_number=1,
                name="wave-1",
                strategy="log_shipping",
                databases=("Retail_Core", "RETAIL_BILLING"),
            ),
        ),
    )
    mermaid = graph.to_mermaid(plan=mixed_plan)
    assert mermaid.count("db_retail_core[") == 1
    assert mermaid.count("db_retail_billing[") == 1


def test_case_colliding_inventory_databases_rejected() -> None:
    inv = ServerInventory(
        schema_version="1.0",
        collected_at="2026-11-18T00:00:00Z",
        collection_mode="READ_ONLY",
        instance=InstanceMetadata(server_name="sql-src-dup"),
        databases=(
            DatabaseInfo(name="retail_core", size_gb=10.0),
            DatabaseInfo(name="Retail_Core", size_gb=10.0),
        ),
    )
    with pytest.raises(ValidationError, match="case-insensitive collision"):
        build_dependency_graph(inv)
