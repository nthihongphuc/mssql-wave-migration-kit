"""Typed data models for SQL Server inventory metadata and wave migration plans."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import json


VALID_STRATEGIES = frozenset({"backup_restore", "backup_restore_norecovery", "log_shipping"})
SYSTEM_DATABASES = frozenset({"master", "model", "msdb", "tempdb", "resource"})


class MigrationKitError(Exception):
    """Base exception for migration planner and generator errors."""


class ValidationError(MigrationKitError):
    """Raised when inventory or wave plan configuration fails validation."""


class DependencyViolationError(ValidationError):
    """Raised when a wave plan splits a cross-database dependency without acknowledgment."""


@dataclass(frozen=True)
class InstanceMetadata:
    server_name: str
    product_version: str = ""
    product_level: str = ""
    edition: str = ""
    collation: str = ""
    max_memory_mb: int = 0
    cpu_count: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstanceMetadata:
        return cls(
            server_name=str(data["server_name"]),
            product_version=str(data.get("product_version", "")),
            product_level=str(data.get("product_level", "")),
            edition=str(data.get("edition", "")),
            collation=str(data.get("collation", "")),
            max_memory_mb=int(data.get("max_memory_mb", 0)),
            cpu_count=int(data.get("cpu_count", 0)),
        )


@dataclass(frozen=True)
class DatabaseInfo:
    name: str
    state: str = "ONLINE"
    recovery_model: str = "FULL"
    compatibility_level: int = 150
    size_gb: float = 0.0
    owner: str = "sa"
    collation: str = "SQL_Latin1_General_CP1_CI_AS"
    page_verify_option: str = "CHECKSUM"
    is_read_only: bool = False
    is_cdc_enabled: bool = False
    has_tde: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DatabaseInfo:
        return cls(
            name=str(data["name"]),
            state=str(data.get("state", "ONLINE")),
            recovery_model=str(data.get("recovery_model", "FULL")).upper(),
            compatibility_level=int(data.get("compatibility_level", 150)),
            size_gb=float(data.get("size_gb", 0.0)),
            owner=str(data.get("owner", "sa")),
            collation=str(data.get("collation", "SQL_Latin1_General_CP1_CI_AS")),
            page_verify_option=str(data.get("page_verify_option", "CHECKSUM")),
            is_read_only=bool(data.get("is_read_only", False)),
            is_cdc_enabled=bool(data.get("is_cdc_enabled", False)),
            has_tde=bool(data.get("has_tde", False)),
        )


@dataclass(frozen=True)
class LoginInfo:
    name: str
    login_type: str
    default_database: str = "master"
    is_disabled: bool = False
    server_roles: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LoginInfo:
        return cls(
            name=str(data["name"]),
            login_type=str(data.get("login_type", "SQL_LOGIN")),
            default_database=str(data.get("default_database", "master")),
            is_disabled=bool(data.get("is_disabled", False)),
            server_roles=tuple(str(r) for r in (data.get("server_roles") or [])),
        )


@dataclass(frozen=True)
class CrossDbDependency:
    source_db: str
    source_object: str
    object_type: str
    target_db: str
    target_object: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CrossDbDependency:
        return cls(
            source_db=str(data["source_db"]),
            source_object=str(data.get("source_object", "")),
            object_type=str(data.get("object_type", "UNKNOWN")),
            target_db=str(data["target_db"]),
            target_object=str(data.get("target_object", "")),
        )


@dataclass(frozen=True)
class AgentJobInfo:
    name: str
    enabled: bool = True
    owner: str = "sa"
    category: str = "[Uncategorized (Local)]"
    target_databases: tuple[str, ...] = ()
    schedule_summary: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentJobInfo:
        return cls(
            name=str(data["name"]),
            enabled=bool(data.get("enabled", True)),
            owner=str(data.get("owner", "sa")),
            category=str(data.get("category", "[Uncategorized (Local)]")),
            target_databases=tuple(str(db) for db in (data.get("target_databases") or [])),
            schedule_summary=str(data.get("schedule_summary", "")),
        )


@dataclass(frozen=True)
class LinkedServerInfo:
    name: str
    provider: str
    data_source: str
    uses_self_mapping: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LinkedServerInfo:
        return cls(
            name=str(data["name"]),
            provider=str(data.get("provider", "MSOLEDBSQL")),
            data_source=str(data.get("data_source", "")),
            uses_self_mapping=bool(data.get("uses_self_mapping", False)),
        )


@dataclass(frozen=True)
class CredentialInfo:
    name: str
    identity: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CredentialInfo:
        return cls(
            name=str(data["name"]),
            identity=str(data.get("identity", "")),
        )


@dataclass(frozen=True)
class SpConfigureOption:
    name: str
    configured_value: int
    run_value: int
    is_dynamic: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SpConfigureOption:
        return cls(
            name=str(data["name"]),
            configured_value=int(data["configured_value"]),
            run_value=int(data["run_value"]),
            is_dynamic=bool(data.get("is_dynamic", True)),
        )


@dataclass(frozen=True)
class ServerInventory:
    schema_version: str
    collected_at: str
    collection_mode: str
    instance: InstanceMetadata
    databases: tuple[DatabaseInfo, ...] = ()
    logins: tuple[LoginInfo, ...] = ()
    custom_server_roles: tuple[str, ...] = ()
    cross_db_dependencies: tuple[CrossDbDependency, ...] = ()
    agent_jobs: tuple[AgentJobInfo, ...] = ()
    linked_servers: tuple[LinkedServerInfo, ...] = ()
    credentials: tuple[CredentialInfo, ...] = ()
    sp_configure: tuple[SpConfigureOption, ...] = ()

    @property
    def database_map(self) -> dict[str, DatabaseInfo]:
        return {db.name: db for db in self.databases}

    @property
    def user_database_names(self) -> list[str]:
        return [db.name for db in self.databases if db.name.lower() not in SYSTEM_DATABASES]

    @property
    def canonical_user_db_map(self) -> dict[str, str]:
        """Case-insensitive mapping from lowercase database name to canonical inventory casing."""
        return {
            db.name.lower(): db.name
            for db in self.databases
            if db.name.lower() not in SYSTEM_DATABASES
        }

    def canonical_database_name(self, name: str) -> str | None:
        """Resolve a user database name case-insensitively to its canonical inventory name."""
        return self.canonical_user_db_map.get(name.lower())

    def resolve_database(self, name: str) -> DatabaseInfo | None:
        """Look up a DatabaseInfo case-insensitively by name."""
        target = name.lower()
        for db in self.databases:
            if db.name.lower() == target:
                return db
        return None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ServerInventory:
        mode = str(data.get("collection_mode", "READ_ONLY")).upper()
        if mode != "READ_ONLY":
            raise ValidationError(
                f"Inventory collection_mode must be 'READ_ONLY', got '{mode}'."
            )
        databases = tuple(DatabaseInfo.from_dict(d) for d in (data.get("databases") or []))
        seen_lower: dict[str, str] = {}
        for db in databases:
            key = db.name.lower()
            if key in seen_lower:
                raise ValidationError(
                    f"Duplicate database name in inventory (case-insensitive collision): "
                    f"'{seen_lower[key]}' and '{db.name}'."
                )
            seen_lower[key] = db.name
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            collected_at=str(data.get("collected_at", "")),
            collection_mode=mode,
            instance=InstanceMetadata.from_dict(data["instance"]),
            databases=databases,
            logins=tuple(LoginInfo.from_dict(l) for l in (data.get("logins") or [])),
            custom_server_roles=tuple(str(r) for r in (data.get("custom_server_roles") or [])),
            cross_db_dependencies=tuple(
                CrossDbDependency.from_dict(dep)
                for dep in (data.get("cross_db_dependencies") or [])
            ),
            agent_jobs=tuple(AgentJobInfo.from_dict(j) for j in (data.get("agent_jobs") or [])),
            linked_servers=tuple(
                LinkedServerInfo.from_dict(ls) for ls in (data.get("linked_servers") or [])
            ),
            credentials=tuple(CredentialInfo.from_dict(c) for c in (data.get("credentials") or [])),
            sp_configure=tuple(
                SpConfigureOption.from_dict(opt) for opt in (data.get("sp_configure") or [])
            ),
        )

    @classmethod
    def from_json_file(cls, path: str | Path) -> ServerInventory:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)


@dataclass(frozen=True)
class WaveSplitAcknowledgment:
    source_db: str
    target_db: str
    reason: str
    mitigation: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WaveSplitAcknowledgment:
        return cls(
            source_db=str(data["source_db"]),
            target_db=str(data["target_db"]),
            reason=str(data.get("reason", "")).strip(),
            mitigation=str(data.get("mitigation", "")).strip(),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "source_db": self.source_db,
            "target_db": self.target_db,
            "reason": self.reason,
            "mitigation": self.mitigation,
        }


@dataclass(frozen=True)
class WaveDefinition:
    wave_number: int
    name: str
    strategy: str
    databases: tuple[str, ...]
    maintenance_window_utc: str = "TBD"
    notes: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WaveDefinition:
        return cls(
            wave_number=int(data["wave_number"]),
            name=str(data["name"]),
            strategy=str(data.get("strategy", "backup_restore_norecovery")),
            databases=tuple(str(db) for db in (data.get("databases") or [])),
            maintenance_window_utc=str(data.get("maintenance_window_utc", "TBD")),
            notes=str(data.get("notes", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "wave_number": self.wave_number,
            "name": self.name,
            "strategy": self.strategy,
            "maintenance_window_utc": self.maintenance_window_utc,
            "databases": list(self.databases),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class MigrationPlan:
    schema_version: str
    source_instance: str
    target_instance: str
    backup_share: str
    approved: bool = False
    approved_by: str = ""
    approved_at: str = ""
    change_ticket: str = ""
    excluded_databases: tuple[str, ...] = ()
    acknowledged_splits: tuple[WaveSplitAcknowledgment, ...] = ()
    waves: tuple[WaveDefinition, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MigrationPlan:
        raw_approved = data.get("approved", False)
        if not isinstance(raw_approved, bool):
            raise ValidationError(
                f"Field 'approved' in wave plan must be a YAML boolean (true/false), "
                f"got {type(raw_approved).__name__}: {raw_approved!r}."
            )
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            source_instance=str(data["source_instance"]),
            target_instance=str(data["target_instance"]),
            backup_share=str(data["backup_share"]),
            approved=raw_approved,
            approved_by=str(data.get("approved_by") or "").strip(),
            approved_at=str(data.get("approved_at") or "").strip(),
            change_ticket=str(data.get("change_ticket") or "").strip(),
            excluded_databases=tuple(str(db) for db in (data.get("excluded_databases") or [])),
            acknowledged_splits=tuple(
                WaveSplitAcknowledgment.from_dict(item)
                for item in (data.get("acknowledged_splits") or [])
            ),
            waves=tuple(WaveDefinition.from_dict(w) for w in (data.get("waves") or [])),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_instance": self.source_instance,
            "target_instance": self.target_instance,
            "backup_share": self.backup_share,
            "approved": self.approved,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "change_ticket": self.change_ticket,
            "excluded_databases": list(self.excluded_databases),
            "acknowledged_splits": [ack.to_dict() for ack in self.acknowledged_splits],
            "waves": [wave.to_dict() for wave in self.waves],
        }
