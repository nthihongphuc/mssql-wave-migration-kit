"""Cross-database dependency graph analysis and Mermaid diagram exporter."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING

from src.models import CrossDbDependency, SYSTEM_DATABASES, ServerInventory, ValidationError

if TYPE_CHECKING:
    from src.models import MigrationPlan


@dataclass(frozen=True)
class DependencyEdge:
    source_db: str
    target_db: str
    object_types: tuple[str, ...]
    references: tuple[str, ...]
    via_agent_jobs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExternalDependencyWarning:
    source_db: str
    target_db: str
    source_object: str
    object_type: str
    message: str


@dataclass(frozen=True)
class WaveRecommendation:
    group_index: int
    databases: tuple[str, ...]
    total_size_gb: float
    is_coupled_cluster: bool
    has_cycle: bool
    internal_edges: tuple[DependencyEdge, ...]


@dataclass
class DependencyGraph:
    """Directed and undirected cross-database dependency representation."""

    known_databases: set[str]
    database_sizes_gb: dict[str, float]
    database_recovery_models: dict[str, str]
    directed_edges: dict[tuple[str, str], DependencyEdge] = field(default_factory=dict)
    external_dependencies: list[ExternalDependencyWarning] = field(default_factory=list)
    agent_job_couplings: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    def internal_edges(self) -> list[DependencyEdge]:
        """Return directed edges where both endpoints exist in the source inventory."""
        return sorted(
            [
                edge
                for (src, dst), edge in self.directed_edges.items()
                if src in self.known_databases and dst in self.known_databases
            ],
            key=lambda e: (e.source_db, e.target_db),
        )

    def find_external_dependencies(self) -> list[ExternalDependencyWarning]:
        """Return warnings for references targeting databases outside the source inventory."""
        return sorted(
            self.external_dependencies,
            key=lambda w: (w.source_db, w.target_db, w.source_object),
        )

    def find_cycles(self) -> list[tuple[str, ...]]:
        """Detect circular cross-database dependencies using Tarjan's SCC algorithm."""
        adjacency: dict[str, list[str]] = defaultdict(list)
        for edge in self.internal_edges():
            adjacency[edge.source_db].append(edge.target_db)

        index_counter = 0
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        stack: list[str] = []
        on_stack: set[str] = set()
        cycles: list[tuple[str, ...]] = []

        def strongconnect(node: str) -> None:
            nonlocal index_counter
            indices[node] = index_counter
            lowlink[node] = index_counter
            index_counter += 1
            stack.append(node)
            on_stack.add(node)

            for neighbor in sorted(adjacency.get(node, [])):
                if neighbor not in indices:
                    strongconnect(neighbor)
                    lowlink[node] = min(lowlink[node], lowlink[neighbor])
                elif neighbor in on_stack:
                    lowlink[node] = min(lowlink[node], indices[neighbor])

            if lowlink[node] == indices[node]:
                scc: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    scc.append(w)
                    if w == node:
                        break
                if len(scc) > 1:
                    cycles.append(tuple(sorted(scc)))

        for db in sorted(self.known_databases):
            if db not in indices:
                strongconnect(db)

        return sorted(cycles)

    def connected_components(self, include_job_coupling: bool = True) -> list[tuple[str, ...]]:
        """Compute weakly connected components of internal user databases."""
        undirected: dict[str, set[str]] = {db: set() for db in self.known_databases}

        for edge in self.internal_edges():
            undirected[edge.source_db].add(edge.target_db)
            undirected[edge.target_db].add(edge.source_db)

        if include_job_coupling:
            for (db_a, db_b) in self.agent_job_couplings:
                if db_a in undirected and db_b in undirected:
                    undirected[db_a].add(db_b)
                    undirected[db_b].add(db_a)

        visited: set[str] = set()
        components: list[tuple[str, ...]] = []

        for db in sorted(self.known_databases):
            if db in visited:
                continue
            queue: deque[str] = deque([db])
            visited.add(db)
            comp: list[str] = []
            while queue:
                curr = queue.popleft()
                comp.append(curr)
                for nxt in sorted(undirected[curr]):
                    if nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)
            components.append(tuple(sorted(comp)))

        # Sort smallest/independent pilot groups first, then by total size ascending
        components.sort(
            key=lambda c: (
                len(c),
                round(sum(self.database_sizes_gb.get(d, 0.0) for d in c), 2),
                c,
            )
        )
        return components

    def recommend_wave_groups(self, include_job_coupling: bool = True) -> list[WaveRecommendation]:
        """Recommend migration waves based on weakly connected dependency components."""
        cycles = self.find_cycles()
        cycle_nodes = {db for cycle in cycles for db in cycle}
        components = self.connected_components(include_job_coupling=include_job_coupling)
        internal = self.internal_edges()

        recommendations: list[WaveRecommendation] = []
        for idx, comp in enumerate(components, start=1):
            comp_set = set(comp)
            comp_edges = tuple(
                e for e in internal if e.source_db in comp_set and e.target_db in comp_set
            )
            total_gb = round(sum(self.database_sizes_gb.get(db, 0.0) for db in comp), 2)
            recommendations.append(
                WaveRecommendation(
                    group_index=idx,
                    databases=comp,
                    total_size_gb=total_gb,
                    is_coupled_cluster=len(comp) > 1,
                    has_cycle=any(db in cycle_nodes for db in comp),
                    internal_edges=comp_edges,
                )
            )
        return recommendations

    def to_mermaid(self, plan: MigrationPlan | None = None) -> str:
        """Render the dependency graph as a Mermaid flowchart."""
        lines: list[str] = ["flowchart LR"]
        canonical = {db.lower(): db for db in self.known_databases}

        def _mermaid_escape(text: str) -> str:
            return text.replace('"', "'").replace("\r", " ").replace("\n", " ")

        def node_id(db_name: str) -> str:
            sanitized = re.sub(r"[^A-Za-z0-9_]", "_", db_name)
            return f"db_{sanitized}"

        def db_label(db_name: str) -> str:
            size = self.database_sizes_gb.get(db_name, 0.0)
            rec = self.database_recovery_models.get(db_name, "UNKNOWN")
            return f'"{_mermaid_escape(db_name)} ({size:.1f} GB, {rec})"'

        if plan is not None:
            assigned: set[str] = set()
            for wave in sorted(plan.waves, key=lambda w: w.wave_number):
                wave_title = _mermaid_escape(f"Wave {wave.wave_number}: {wave.name}")
                lines.append(f'    subgraph wave_{wave.wave_number}["{wave_title}"]')
                for raw_db in wave.databases:
                    db = canonical.get(raw_db.lower(), raw_db)
                    assigned.add(db)
                    lines.append(f"        {node_id(db)}[{db_label(db)}]")
                lines.append("    end")
            unassigned = sorted(self.known_databases - assigned)
            for db in unassigned:
                lines.append(f"    {node_id(db)}[{db_label(db)}]")
        else:
            for db in sorted(self.known_databases):
                lines.append(f"    {node_id(db)}[{db_label(db)}]")

        external_targets = sorted({w.target_db for w in self.external_dependencies})
        for ext in external_targets:
            ext_id = node_id(ext)
            lines.append(f'    {ext_id}(["{_mermaid_escape(ext)} (EXTERNAL / NOT IN INVENTORY)"])')
            lines.append(f"    style {ext_id} fill:#fff3cd,stroke:#d97706,stroke-dasharray: 5 5")

        for (src, dst), edge in sorted(self.directed_edges.items()):
            edge_label = _mermaid_escape(", ".join(edge.object_types))
            arrow = "-->" if dst in self.known_databases else "-.->"
            lines.append(f'    {node_id(src)} {arrow}|"{edge_label}"| {node_id(dst)}')

        return "\n".join(lines) + "\n"


def build_dependency_graph(inventory: ServerInventory) -> DependencyGraph:
    """Build a DependencyGraph from a read-only ServerInventory snapshot.

    SQL Server identifiers are resolved case-insensitively to canonical inventory names
    so mixed-case T-SQL references (e.g., ``Retail_Core`` vs ``retail_core``) map cleanly.
    """
    canonical: dict[str, str] = {}
    for db in inventory.databases:
        key = db.name.lower()
        if key in SYSTEM_DATABASES:
            continue
        if key in canonical:
            raise ValidationError(
                f"Duplicate database name in inventory (case-insensitive collision): "
                f"'{canonical[key]}' and '{db.name}'."
            )
        canonical[key] = db.name

    known_dbs = set(canonical.values())
    sizes = {db.name: db.size_gb for db in inventory.databases if db.name in known_dbs}
    recovery = {db.name: db.recovery_model for db in inventory.databases if db.name in known_dbs}

    grouped_types: dict[tuple[str, str], set[str]] = defaultdict(set)
    grouped_refs: dict[tuple[str, str], list[str]] = defaultdict(list)
    external_warnings: list[ExternalDependencyWarning] = []
    external_canonical: dict[str, str] = {}

    for dep in inventory.cross_db_dependencies:
        src_key = dep.source_db.lower()
        dst_key = dep.target_db.lower()
        if src_key == dst_key:
            continue
        if src_key in SYSTEM_DATABASES or dst_key in SYSTEM_DATABASES:
            continue

        src = canonical.get(src_key, dep.source_db)
        if dst_key in canonical:
            dst = canonical[dst_key]
        else:
            dst = external_canonical.setdefault(dst_key, dep.target_db)

        pair = (src, dst)
        grouped_types[pair].add(dep.object_type)
        ref_desc = f"{dep.source_object} -> {dst}.{dep.target_object}"
        grouped_refs[pair].append(ref_desc)

        if dst not in known_dbs:
            external_warnings.append(
                ExternalDependencyWarning(
                    source_db=src,
                    target_db=dst,
                    source_object=dep.source_object,
                    object_type=dep.object_type,
                    message=(
                        f"Database '{src}' ({dep.source_object}, {dep.object_type}) "
                        f"references external/missing database '{dst}'."
                    ),
                )
            )

    job_couplings: dict[tuple[str, str], list[str]] = defaultdict(list)
    for job in inventory.agent_jobs:
        user_targets = sorted(
            {
                canonical[db.lower()]
                for db in job.target_databases
                if db.lower() in canonical
            }
        )
        if len(user_targets) >= 2:
            for i in range(len(user_targets)):
                for j in range(i + 1, len(user_targets)):
                    pair = (user_targets[i], user_targets[j])
                    job_couplings[pair].append(job.name)

    directed_edges: dict[tuple[str, str], DependencyEdge] = {}
    for pair, obj_types in grouped_types.items():
        rev_pair = (pair[1], pair[0])
        related_jobs = sorted(
            set(job_couplings.get(pair, [])) | set(job_couplings.get(rev_pair, []))
        )
        directed_edges[pair] = DependencyEdge(
            source_db=pair[0],
            target_db=pair[1],
            object_types=tuple(sorted(obj_types)),
            references=tuple(sorted(set(grouped_refs[pair]))),
            via_agent_jobs=tuple(related_jobs),
        )

    return DependencyGraph(
        known_databases=known_dbs,
        database_sizes_gb=sizes,
        database_recovery_models=recovery,
        directed_edges=directed_edges,
        external_dependencies=external_warnings,
        agent_job_couplings=dict(job_couplings),
    )
