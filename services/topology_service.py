"""Topology workflow orchestration."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from json import JSONDecodeError
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol, cast

from pydantic import BaseModel, Field

from config import settings
from models.database import SessionLocal
from services.project_service import (
    authorized_session,
    guard_project,
    has_authorized_session,
    project_requires_authorization,
)
from models.repositories.settings import get_setting, upsert_setting
from models.tables import TopologyVersion
from services.content_security import (
    REDACTED,
    redact_reference,
    redact_text,
    redact_value,
    sensitive_artifact_values,
)
from services.project_service import (
    build_project_payload,
    build_workspace_payload,
    list_projects,
    resolve_project_reference,
    resolve_workspace_reference,
)
from services.settings_service import get_topology_drift_check_interval_hours

if TYPE_CHECKING:
    from cloud.base import LiveContextSnapshot
    from parsers.base import UnifiedChange
    from services.cloud_context_service import CloudProjectConfiguration


STALE_AFTER_DAYS = 30
TOPOLOGY_DRIFT_ALERT_THRESHOLD_PERCENT = 10.0
KUBERNETES_LIVE_STATE_TIMEOUT_SECONDS = 10
KUBERNETES_LIVE_STATE_RESOURCES = (
    ("namespaces", False),
    ("services", True),
    ("deployments", True),
    ("statefulsets", True),
    ("daemonsets", True),
)
KUBERNETES_WORKLOAD_KINDS = {"Deployment", "StatefulSet", "DaemonSet"}
KUBERNETES_NAMESPACED_KINDS = {"Service", *KUBERNETES_WORKLOAD_KINDS}


class TopologyImportError(ValueError):
    """Raised when a topology import cannot proceed."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        message = redact_text(message)
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = redact_value(details or {})
        for key in ("path", "source_ref", "resource_ref"):
            if isinstance(self.details.get(key), str):
                self.details[key] = redact_reference(self.details[key])


class TopologyDriftStatus(BaseModel):
    """Summary of the latest topology drift check for one project."""

    status: Literal["up_to_date", "drifted", "unsupported", "unavailable"] = Field(
        default="unavailable"
    )
    checked_at: str | None = Field(
        default=None, description="ISO timestamp for the latest drift check"
    )
    next_check_at: str | None = Field(
        default=None, description="ISO timestamp for the next scheduled drift check"
    )
    interval_hours: int = Field(
        default=24, description="Configured drift check cadence in hours"
    )
    source_type: str | None = Field(
        default=None, description="Imported topology source identifier when available"
    )
    source_ref: str | None = Field(
        default=None, description="Imported topology source reference when available"
    )
    total_resource_count: int = Field(
        default=0, description="Total resources considered during the drift check"
    )
    changed_resource_count: int = Field(
        default=0, description="Number of changed resources in the latest drift check"
    )
    change_percent: float = Field(
        default=0.0, description="Percentage of changed resources"
    )
    alert: bool = Field(
        default=False,
        description="Whether the drift report exceeds the alert threshold",
    )
    added_resources: list[str] = Field(default_factory=list)
    removed_resources: list[str] = Field(default_factory=list)
    modified_resources: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class TopologyDriftData(BaseModel):
    """API/UI-facing drift payload nested under topology status."""

    status: str = Field(..., description="Current drift state label")
    checked_at: str | None = Field(
        default=None, description="ISO timestamp for the latest drift check"
    )
    next_check_at: str | None = Field(
        default=None, description="ISO timestamp for the next scheduled drift check"
    )
    interval_hours: int = Field(
        default=24, description="Configured drift check cadence in hours"
    )
    source_type: str | None = Field(
        default=None, description="Imported topology source identifier when available"
    )
    source_ref: str | None = Field(
        default=None, description="Imported topology source reference when available"
    )
    total_resource_count: int = Field(
        default=0, description="Total resources considered during the drift check"
    )
    changed_resource_count: int = Field(
        default=0, description="Number of changed resources in the latest drift check"
    )
    change_percent: float = Field(
        default=0.0, description="Percentage of changed resources"
    )
    alert: bool = Field(
        default=False,
        description="Whether the drift report exceeds the alert threshold",
    )
    added_resources: list[str] = Field(default_factory=list)
    removed_resources: list[str] = Field(default_factory=list)
    modified_resources: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class TopologyStatus(BaseModel):
    """Summary of the active topology context."""

    payload: dict | None = Field(
        default=None, description="Active topology payload when available"
    )
    path: str = Field(..., description="Configured topology file path")
    exists: bool = Field(
        default=False, description="Whether the configured file exists"
    )
    updated_at: str | None = Field(
        default=None, description="ISO timestamp describing the active topology recency"
    )
    service_count: int = Field(
        default=0, description="Number of services in the active topology"
    )
    dependency_count: int = Field(
        default=0, description="Number of downstream edges in the topology"
    )
    resource_key_count: int = Field(
        default=0, description="Number of mapped resource keys across services"
    )
    preview_services: list[str] = Field(
        default_factory=list, description="Short label preview for admin confirmation"
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Warnings describing stale or incomplete topology context",
    )
    blocking_errors: list[str] = Field(
        default_factory=list,
        description="Validation errors that make the topology unsafe to activate",
    )
    drift: TopologyDriftStatus | None = Field(
        default=None, description="Latest topology drift check summary when available"
    )


class TopologyImportResource(BaseModel):
    """One normalized resource outcome produced during topology import."""

    resource_ref: str = Field(..., description="Stable resource or service reference")
    service_id: str | None = Field(
        default=None, description="Owning service id when available"
    )
    message: str = Field(..., description="Operator-facing import note")


class TopologyImportDiff(BaseModel):
    """Normalized topology diff for one import run."""

    added_services: list[str] = Field(default_factory=list)
    removed_services: list[str] = Field(default_factory=list)
    changed_services: list[str] = Field(default_factory=list)


class TopologyImportResult(BaseModel):
    """Typed import result returned to CLI and future integrations."""

    source_type: str = Field(..., description="Selected topology source identifier")
    source_ref: str = Field(..., description="Source path or URI reference")
    applied: bool = Field(
        default=False,
        description="Whether the import updated the active topology graph",
    )
    warnings: list[str] = Field(default_factory=list)
    accepted_resources: list[TopologyImportResource] = Field(default_factory=list)
    skipped_resources: list[TopologyImportResource] = Field(default_factory=list)
    partially_parsed_resources: list[TopologyImportResource] = Field(
        default_factory=list
    )
    unsupported_resources: list[TopologyImportResource] = Field(default_factory=list)
    diff: TopologyImportDiff = Field(default_factory=TopologyImportDiff)


class TopologyChangeSet(BaseModel):
    """Normalized topology update contract shared across source handlers."""

    operation: Literal["noop", "replace"] = Field(default="replace")
    services: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    accepted_resources: list[TopologyImportResource] = Field(default_factory=list)
    skipped_resources: list[TopologyImportResource] = Field(default_factory=list)
    partially_parsed_resources: list[TopologyImportResource] = Field(
        default_factory=list
    )
    unsupported_resources: list[TopologyImportResource] = Field(default_factory=list)


TopologySourceHandler = Callable[[str], TopologyChangeSet]


class AwsSnapshotSourceHandler(Protocol):
    """The AWS registry entry also accepts an observation in the import transaction."""

    def __call__(
        self,
        observation: str | LiveContextSnapshot,
        *,
        configuration: CloudProjectConfiguration | None = None,
    ) -> TopologyChangeSet: ...


def _topology_path() -> Path:
    return Path(settings.topology_path)


def _topology_scope_path(project: dict, workspace: dict | None = None) -> Path:
    if workspace is None:
        return Path(f"project://{project['project_key']}/topology/latest")
    return Path(
        f"project://{project['project_key']}/{workspace['workspace_key']}/topology/latest"
    )


def _invalid_stored_topology_status(path: Path, message: str) -> TopologyStatus:
    return TopologyStatus(
        path=str(redact_reference(str(path))),
        exists=True,
        blocking_errors=[message],
    )


def _unique_messages(messages: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for message in messages:
        normalized = redact_text(str(message or "").strip())
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique.append(normalized)
    return unique


def _require_safe_topology_reference(
    value: str, *, sensitive_values: tuple[str, ...] = ()
) -> None:
    if (
        redact_reference(value, sensitive_values=sensitive_values) != value
        or REDACTED in value
    ):
        raise TopologyImportError(
            "sensitive_topology_reference",
            "Topology references must not contain credentials or sensitive values.",
        )


def _screen_topology_payload(
    payload: dict[str, Any], *, sensitive_values: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Screen retained context without changing the graph's stable identities."""
    sensitive_values = tuple(
        set(sensitive_values) | set(_sensitive_topology_values(payload))
    )
    services = payload.get("services", [])
    if isinstance(services, list):
        for service in services:
            if not isinstance(service, dict):
                continue
            _require_safe_topology_reference(
                str(service.get("id", "")).strip(), sensitive_values=sensitive_values
            )
            downstream = service.get("downstream", [])
            if isinstance(downstream, list):
                for target in downstream:
                    _require_safe_topology_reference(
                        str(target).strip(), sensitive_values=sensitive_values
                    )
    screened = redact_value(payload, sensitive_values=sensitive_values)
    import_metadata = _import_metadata(screened)
    for field in ("source_ref", "requested_source_ref"):
        if isinstance(import_metadata.get(field), str):
            import_metadata[field] = redact_reference(
                import_metadata[field], sensitive_values=sensitive_values
            )
    if isinstance(services, list) and isinstance(screened.get("services"), list):
        for original, safe in zip(services, screened["services"]):
            if not isinstance(original, dict) or not isinstance(safe, dict):
                continue
            if safe.get("id") != original.get("id") or safe.get(
                "downstream"
            ) != original.get("downstream"):
                raise TopologyImportError(
                    "sensitive_topology_reference",
                    "Topology graph identities must not contain sensitive values.",
                )
            for field in ("label", "owner"):
                if isinstance(safe.get(field), str):
                    safe[field] = redact_reference(
                        safe[field], sensitive_values=sensitive_values
                    )
            if isinstance(safe.get("owners"), list):
                safe["owners"] = [
                    redact_reference(owner, sensitive_values=sensitive_values)
                    if isinstance(owner, str)
                    else owner
                    for owner in safe["owners"]
                ]
            keys = original.get("resource_keys")
            if isinstance(keys, list):
                safe["resource_keys"] = [
                    str(key).strip()
                    for key in safe.get("resource_keys", [])
                    if redact_reference(
                        str(key).strip(), sensitive_values=sensitive_values
                    )
                    == str(key).strip()
                    and REDACTED not in str(key)
                ]
    return screened


def _sensitive_topology_values(payload: dict[str, Any]) -> tuple[str, ...]:
    """Collect raw credentials and Terraform sensitivity declarations before projection."""
    declarations: list[dict[str, Any]] = []

    def visit(item: Any) -> None:
        if isinstance(item, list):
            for nested in item:
                visit(nested)
        elif isinstance(item, dict):
            if "index_key" in item and _terraform_identity_is_sensitive(
                item, "index_key"
            ):
                declarations.append({"value": item["index_key"], "sensitive": True})
            attributes = item.get("attributes", item.get("values"))
            if isinstance(attributes, (dict, list)):
                for mask_key in ("sensitive_values", "sensitive_attributes"):
                    mask = item.get(mask_key)
                    if isinstance(mask, dict) or mask is True:
                        masked_value = (
                            item
                            if isinstance(mask, dict)
                            and any(key in mask for key in ("attributes", "values"))
                            else attributes
                        )
                        declarations.append(
                            {"values": masked_value, "sensitive_values": mask}
                        )
                    elif isinstance(mask, list):
                        for path in mask:
                            if isinstance(path, str):
                                path = [path]
                            if not isinstance(path, list):
                                continue
                            selected = (
                                item
                                if path[:1] in (["attributes"], ["values"])
                                else attributes
                            )
                            for component in path:
                                if isinstance(selected, dict):
                                    selected = selected.get(component)
                                elif (
                                    isinstance(selected, list)
                                    and isinstance(component, int)
                                    and 0 <= component < len(selected)
                                ):
                                    selected = selected[component]
                                else:
                                    selected = None
                                    break
                            if selected is not None:
                                declarations.append(
                                    {"value": selected, "sensitive": True}
                                )
            for nested in item.values():
                visit(nested)

    visit(payload)
    raw_context = json.dumps(
        {"raw_context": payload, "sensitivity_declarations": declarations}
    ).encode("utf-8")
    return sensitive_artifact_values(raw_context)


def _screen_connector_change_set(
    change_set: TopologyChangeSet, *, sensitive_values: tuple[str, ...]
) -> TopologyChangeSet:
    payload = change_set.model_dump()
    payload["services"] = _screen_topology_payload(
        {"services": payload["services"]}, sensitive_values=sensitive_values
    )["services"]
    return TopologyChangeSet(**redact_value(payload, sensitive_values=sensitive_values))


def _import_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return {}
    import_metadata = metadata.get("import")
    if not isinstance(import_metadata, dict):
        return {}
    return import_metadata


def _extract_import_warnings(payload: dict[str, Any]) -> list[str]:
    import_metadata = _import_metadata(payload)
    warnings = import_metadata.get("warnings", [])
    if not isinstance(warnings, list):
        return []
    return _unique_messages([str(item) for item in warnings])


def _owner_labels(raw_owners: Any) -> tuple[list[str], bool]:
    if raw_owners is None:
        return [], False
    if not isinstance(raw_owners, list):
        return [], True
    labels: list[str] = []
    malformed = False
    for owner in raw_owners:
        if isinstance(owner, str):
            label = owner.strip()
            if label:
                labels.append(label)
        elif owner is not None:
            malformed = True
    return labels, malformed


def _resource_snapshot(payload: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not payload:
        return {}
    snapshot: dict[str, dict[str, Any]] = {}
    services_raw = payload.get("services", [])
    if not isinstance(services_raw, list):
        return {}
    for service in services_raw:
        if not isinstance(service, dict):
            continue
        service_id = str(service.get("id") or "").strip()
        if not service_id:
            continue
        resource_keys_raw = service.get("resource_keys", [])
        resource_keys = [
            str(resource_key).strip()
            for resource_key in resource_keys_raw
            if str(resource_key).strip()
        ]
        if not resource_keys:
            resource_keys = [f"service:{service_id}"]
        owners, _ = _owner_labels(service.get("owners", []))
        signature = {
            "service_id": service_id,
            "label": str(service.get("label") or service_id),
            "owner": str(service.get("owner") or ""),
            "owners": sorted(owners),
            "downstream": sorted(
                str(target).strip()
                for target in service.get("downstream", [])
                if str(target).strip()
            ),
        }
        for resource_key in resource_keys:
            snapshot[resource_key] = signature
    return snapshot


def _drift_setting_key(
    project: dict[str, Any], workspace: dict[str, Any] | None = None
) -> str:
    if workspace is None:
        return f"topology_drift_status::{project['id']}"
    return f"topology_drift_status::{project['id']}::{workspace['id']}"


def _source_status_setting_key(
    project: dict[str, Any], workspace: dict[str, Any] | None = None
) -> str:
    if workspace is None:
        return f"topology_source_status::{project['id']}"
    return f"topology_source_status::{project['id']}::{workspace['id']}"


def _save_topology_source_status(
    *,
    project: dict[str, Any],
    workspace: dict[str, Any] | None,
    source_type: str,
    source_ref: str,
    warnings: list[str],
    replace_existing: bool = False,
) -> None:
    entry = {
        "source_type": source_type,
        "source_ref": redact_reference(source_ref),
        "checked_at": _current_timestamp(),
        "warnings": _unique_messages(warnings),
    }
    entries: list[dict[str, Any]] = []
    if not replace_existing:
        existing_payload = _load_topology_source_status(project, workspace)
        entries = [
            existing_entry
            for existing_entry in _source_status_entries(existing_payload)
            if (
                str(existing_entry.get("source_type") or "").strip(),
                str(existing_entry.get("source_ref") or "").strip(),
            )
            != (source_type, source_ref)
        ]
    entries.append(entry)
    payload = {**entry, "entries": entries}
    with authorized_session(SessionLocal) as session:
        upsert_setting(
            session,
            commit=False,
            key=_source_status_setting_key(project, workspace),
            value=json.dumps(redact_value(payload)),
        )


def _load_topology_source_status(
    project: dict[str, Any], workspace: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    with authorized_session(SessionLocal) as session:
        record = get_setting(session, _source_status_setting_key(project, workspace))
        raw_value = record.value if record is not None else None
    if raw_value is None:
        return None
    try:
        payload = json.loads(raw_value)
    except JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    payload = redact_value(payload)
    for entry in [payload, *_source_status_entries(payload)]:
        if isinstance(entry.get("source_ref"), str):
            entry["source_ref"] = redact_reference(entry["source_ref"])
    return payload


def _source_status_entries(
    source_status: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if source_status is None:
        return []
    entries = source_status.get("entries")
    if not isinstance(entries, list):
        entries = [source_status]
    normalized_entries = []
    for entry in entries:
        if isinstance(entry, dict):
            normalized_entries.append(entry)
    return normalized_entries


def _source_status_matches_payload(
    source_status: dict[str, Any] | None, payload: dict[str, Any] | None
) -> bool:
    if source_status is None or payload is None:
        return False
    import_metadata = _import_metadata(payload)
    source_type = str(source_status.get("source_type") or "").strip()
    active_source_type = str(import_metadata.get("source_type") or "").strip()
    if source_type != active_source_type:
        checked_at = _parse_iso_datetime(str(source_status.get("checked_at") or ""))
        active_updated_at = _parse_iso_datetime(str(payload.get("updated_at") or ""))
        return (
            checked_at is not None
            and active_updated_at is not None
            and checked_at >= active_updated_at
        )
    source_ref = str(source_status.get("source_ref") or "").strip()
    active_source_ref = str(import_metadata.get("source_ref") or "").strip()
    requested_source_ref = str(
        import_metadata.get("requested_source_ref") or ""
    ).strip()
    if (
        source_type == "kubernetes"
        and active_source_type == "kubernetes"
        and source_ref == "current-context"
        and requested_source_ref == "current-context"
    ):
        return True
    return source_ref == active_source_ref


def _has_kubernetes_live_state_todo_warnings(warnings: list[str] | None) -> bool:
    return any(
        "kubernetes live-state context todo" in str(warning).lower()
        for warning in warnings or []
    )


def _has_kubernetes_live_state_degradation_warnings(
    warnings: list[str] | None,
) -> bool:
    degradation_markers = (
        "kubernetes live-state context todo",
        "kubernetes live-state import partially parsed",
        "kubernetes live-state import did not produce any supported resources",
        "kubernetes live-state import did not produce any non-namespace resources",
    )
    return any(
        any(marker in str(warning).lower() for marker in degradation_markers)
        for warning in warnings or []
    )


def _source_status_warnings(source_status: dict[str, Any] | None) -> list[str]:
    if source_status is None:
        return []
    warnings: list[str] = []
    for entry in _source_status_entries(source_status):
        entry_warnings = entry.get("warnings", [])
        if isinstance(entry_warnings, list):
            warnings.extend(str(item) for item in entry_warnings)
    return _unique_messages(warnings)


def _load_topology_source_status_warnings(
    project: dict[str, Any],
    workspace: dict[str, Any] | None = None,
    *,
    active_payload: dict[str, Any] | None = None,
    require_active_match: bool = False,
) -> list[str]:
    source_status = _load_topology_source_status(project, workspace)
    entries = _source_status_entries(source_status)
    if require_active_match:
        entries = [
            entry
            for entry in entries
            if _source_status_matches_payload(entry, active_payload)
        ]
    warnings: list[str] = []
    for entry in entries:
        entry_warnings = entry.get("warnings", [])
        if isinstance(entry_warnings, list):
            warnings.extend(str(item) for item in entry_warnings)
    return _unique_messages(warnings)


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _build_next_check_at(checked_at: str | None, interval_hours: int) -> str | None:
    checked_at_dt = _parse_iso_datetime(checked_at)
    if checked_at_dt is None:
        return None
    return (
        (checked_at_dt + timedelta(hours=interval_hours))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _load_cached_topology_drift(
    project: dict[str, Any], workspace: dict[str, Any] | None = None
) -> TopologyDriftStatus | None:
    with authorized_session(SessionLocal) as session:
        record = get_setting(session, _drift_setting_key(project, workspace))
        raw_value = record.value if record is not None else None
    if raw_value is None:
        return None
    try:
        payload = json.loads(raw_value)
    except JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    payload = redact_value(payload)
    payload["source_ref"] = redact_reference(payload.get("source_ref"))
    return TopologyDriftStatus(**payload)


def _cached_drift_matches_source(
    cached_status: TopologyDriftStatus | None,
    source_type: str | None,
    source_ref: str | None,
) -> bool:
    if cached_status is None or not source_type or not source_ref:
        return False
    cached_source_type = str(cached_status.source_type or "").strip()
    cached_source_ref = str(cached_status.source_ref or "").strip()
    return cached_source_type == source_type and cached_source_ref == source_ref


def _save_topology_drift(
    project: dict[str, Any],
    drift_status: TopologyDriftStatus,
    workspace: dict[str, Any] | None = None,
) -> TopologyDriftStatus:
    payload = redact_value(drift_status.model_dump())
    payload["source_ref"] = redact_reference(payload.get("source_ref"))
    drift_status = TopologyDriftStatus(**payload)
    with authorized_session(SessionLocal) as session:
        upsert_setting(
            session,
            commit=False,
            key=_drift_setting_key(project, workspace),
            value=json.dumps(drift_status.model_dump()),
        )
    return drift_status


def _is_drift_check_due(
    cached_status: TopologyDriftStatus | None, interval_hours: int
) -> bool:
    if cached_status is None:
        return True
    checked_at = _parse_iso_datetime(cached_status.checked_at)
    if checked_at is None:
        return True
    return datetime.now(UTC) >= checked_at + timedelta(hours=interval_hours)


def _build_drift_status(
    *,
    status: Literal["up_to_date", "drifted", "unsupported", "unavailable"],
    interval_hours: int,
    source_type: str | None,
    source_ref: str | None,
    total_resource_count: int = 0,
    added_resources: list[str] | None = None,
    removed_resources: list[str] | None = None,
    modified_resources: list[str] | None = None,
    warnings: list[str] | None = None,
) -> TopologyDriftStatus:
    checked_at = _current_timestamp()
    added = sorted(added_resources or [])
    removed = sorted(removed_resources or [])
    modified = sorted(modified_resources or [])
    changed_count = len(added) + len(removed) + len(modified)
    total = max(total_resource_count, len(added) + len(removed) + len(modified))
    change_percent = 0.0 if total == 0 else (changed_count / total) * 100.0
    alert = change_percent > TOPOLOGY_DRIFT_ALERT_THRESHOLD_PERCENT
    drift_warnings = list(warnings or [])
    if status == "drifted":
        threshold_text = "above" if alert else "within"
        drift_warnings.append(
            f"Topology drift detected — {change_percent:.1f}% of resources changed since the last import, {threshold_text} the {TOPOLOGY_DRIFT_ALERT_THRESHOLD_PERCENT:.0f}% alert threshold."
        )
    return TopologyDriftStatus(
        status=status,
        checked_at=checked_at,
        next_check_at=_build_next_check_at(checked_at, interval_hours),
        interval_hours=interval_hours,
        source_type=source_type,
        source_ref=source_ref,
        total_resource_count=total_resource_count,
        changed_resource_count=changed_count,
        change_percent=round(change_percent, 2),
        alert=alert,
        added_resources=added,
        removed_resources=removed,
        modified_resources=modified,
        warnings=_unique_messages(drift_warnings),
    )


def run_due_topology_drift_checks() -> list[TopologyDriftStatus]:
    """Run due topology drift checks for every known project/workspace scope."""
    drift_statuses: list[TopologyDriftStatus] = []
    with authorized_session(SessionLocal) as session:
        project_ids = {
            project.id
            for project in list_projects()
            if not project_requires_authorization(session, project.id)
        }
    topology_scopes: set[tuple[int, int | None]] = {
        (project_id, None) for project_id in project_ids
    }
    with authorized_session(SessionLocal) as session:
        rows = (
            session.query(TopologyVersion.project_id, TopologyVersion.workspace_id)
            .filter(TopologyVersion.project_id.in_(project_ids))
            .distinct()
            .all()
        )
    for project_id, workspace_id in rows:
        if project_id not in project_ids:
            continue
        topology_scopes.add((project_id, workspace_id))
    for project_id, workspace_id in sorted(
        topology_scopes,
        key=lambda scope: (scope[0], -1 if scope[1] is None else scope[1]),
    ):
        drift_statuses.append(
            check_topology_drift(project_id=project_id, workspace_id=workspace_id)
        )
    return drift_statuses


def _load_latest_topology_payload(
    project: dict,
    workspace: dict | None = None,
) -> tuple[dict | None, Path, TopologyStatus | None]:
    topology_path = _topology_scope_path(project, workspace)
    with authorized_session(SessionLocal) as session:
        stmt = session.query(TopologyVersion).filter(
            TopologyVersion.project_id == int(project["id"])
        )
        if workspace is None:
            stmt = stmt.filter(TopologyVersion.workspace_id.is_(None))
        else:
            stmt = stmt.filter(TopologyVersion.workspace_id == int(workspace["id"]))
        record = stmt.order_by(TopologyVersion.id.desc()).first()
        if record is None:
            if bool(project.get("is_default")) and not project_requires_authorization(
                session, int(project["id"])
            ):
                legacy_status = _read_legacy_topology_status()
                if legacy_status is not None:
                    return (
                        legacy_status.payload,
                        Path(legacy_status.path),
                        legacy_status,
                    )
            return None, topology_path, None
        try:
            payload = json.loads(record.payload_json or "{}")
        except JSONDecodeError:
            return (
                None,
                topology_path,
                _invalid_stored_topology_status(
                    topology_path,
                    "Topology validation failed — stored topology JSON is invalid.",
                ),
            )
        if not isinstance(payload, dict):
            return (
                None,
                topology_path,
                _invalid_stored_topology_status(
                    topology_path,
                    "Topology validation failed — stored topology must be a JSON object.",
                ),
            )
        metadata = _import_metadata(payload)
        aws_payload = str(metadata.get("source_type") or "").strip().lower() == "aws"
        if aws_payload != (record.source_type == "aws"):
            return (
                None,
                topology_path,
                _invalid_stored_topology_status(
                    topology_path,
                    "Stored AWS topology source metadata is inconsistent.",
                ),
            )
        if aws_payload and not _aws_import_available(
            session, int(project["id"]), metadata.get("source_ref")
        ):
            return (
                None,
                topology_path,
                TopologyStatus(
                    path=str(topology_path),
                    exists=True,
                    warnings=[
                        "The imported AWS topology is unavailable or expired in the active grounding scope."
                    ],
                ),
            )
        try:
            payload = _screen_topology_payload(payload)
        except TopologyImportError:
            return (
                None,
                topology_path,
                _invalid_stored_topology_status(
                    topology_path,
                    "Stored topology contains an unsafe sensitive reference.",
                ),
            )
        return payload, topology_path, None


def _read_legacy_topology_status() -> TopologyStatus | None:
    legacy_path = _topology_path()
    if not legacy_path.exists():
        return None
    try:
        payload = json.loads(legacy_path.read_text(encoding="utf-8"))
    except (OSError, JSONDecodeError):
        return TopologyStatus(
            path=str(legacy_path),
            exists=legacy_path.exists(),
            blocking_errors=[
                "Topology validation failed — active topology JSON is invalid."
            ],
        )
    if not isinstance(payload, dict):
        return TopologyStatus(
            path=str(legacy_path),
            exists=True,
            blocking_errors=[
                "Topology validation failed — active topology must be a JSON object."
            ],
        )
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    import_metadata = metadata.get("import")
    if not isinstance(import_metadata, dict):
        import_metadata = {}
    if str(import_metadata.get("source_type") or "").strip().lower() == "aws":
        # Only a stored project topology version can attest to an AWS import.
        import_metadata = {"source_type": "legacy-file", "source_ref": str(legacy_path)}
    import_metadata.setdefault("source_type", "legacy-file")
    import_metadata.setdefault("source_ref", str(legacy_path))
    metadata["import"] = import_metadata
    payload = {**payload, "metadata": metadata}
    return _build_topology_status(payload, path=legacy_path, exists=True)


def _parse_updated_at(updated_at_raw: str | None, warnings: list[str]) -> str | None:
    if not updated_at_raw:
        warnings.append(
            "Blast radius may be incomplete — topology update timestamp is missing."
        )
        return None

    try:
        updated_at = datetime.fromisoformat(updated_at_raw.replace("Z", "+00:00"))
    except ValueError:
        warnings.append(
            "Blast radius may be incomplete — topology update timestamp is invalid."
        )
        return None

    if datetime.now(UTC) - updated_at > timedelta(days=STALE_AFTER_DAYS):
        warnings.append(
            f"Blast radius may be incomplete — service topology was last updated more than {STALE_AFTER_DAYS} days ago."
        )
    return updated_at_raw


def _find_cycle(service_graph: dict[str, list[str]]) -> list[str]:
    visiting: set[str] = set()
    visited: set[str] = set()
    trail: list[str] = []

    def visit(service_id: str) -> list[str]:
        visiting.add(service_id)
        trail.append(service_id)
        for downstream_id in service_graph.get(service_id, []):
            if downstream_id not in service_graph:
                continue
            if downstream_id in visiting:
                cycle_start = trail.index(downstream_id)
                return trail[cycle_start:] + [downstream_id]
            if downstream_id in visited:
                continue
            cycle = visit(downstream_id)
            if cycle:
                return cycle
        trail.pop()
        visiting.remove(service_id)
        visited.add(service_id)
        return []

    for service_id in service_graph:
        if service_id in visited:
            continue
        cycle = visit(service_id)
        if cycle:
            return cycle
    return []


def _build_topology_status(
    payload: dict[str, Any], *, path: Path, exists: bool, observed_aws: bool = False
) -> TopologyStatus:
    try:
        payload = _screen_topology_payload(payload)
    except TopologyImportError:
        return TopologyStatus(
            path=str(redact_reference(str(path))),
            exists=exists,
            blocking_errors=["Topology contains an unsafe sensitive graph reference."],
        )
    warnings = list(_extract_import_warnings(payload))
    blocking_errors: list[str] = []
    services_raw = payload.get("services", [])
    if not isinstance(services_raw, list):
        blocking_errors.append("Topology validation failed — services must be a list.")
        services_raw = []

    preview_services: list[str] = []
    seen_ids: set[str] = set()
    inbound_service_ids: set[str] = set()
    service_graph: dict[str, list[str]] = {}
    dependency_count = 0
    resource_key_count = 0

    for index, service in enumerate(services_raw, start=1):
        if not isinstance(service, dict):
            blocking_errors.append(
                f"Topology validation failed — service entry {index} is not a JSON object."
            )
            continue

        service_id = str(service.get("id", "")).strip()
        if not service_id:
            blocking_errors.append(
                f"Topology validation failed — service entry {index} is missing an id."
            )
            continue
        if service_id in seen_ids:
            blocking_errors.append(
                f"Topology validation failed — duplicate service id '{service_id}' was provided."
            )
            continue

        seen_ids.add(service_id)
        preview_services.append(str(service.get("label") or service_id))

        resource_keys = service.get("resource_keys", [])
        if not isinstance(resource_keys, list):
            blocking_errors.append(
                f"Topology validation failed — service '{service_id}' has non-list resource_keys."
            )
            resource_keys = []
        valid_resource_keys = [
            str(resource_key).strip()
            for resource_key in resource_keys
            if str(resource_key).strip()
        ]
        resource_key_count += len(valid_resource_keys)

        downstream = service.get("downstream", [])
        if not isinstance(downstream, list):
            blocking_errors.append(
                f"Topology validation failed — service '{service_id}' has non-list downstream targets."
            )
            downstream = []
        valid_downstream = [
            str(target).strip() for target in downstream if str(target).strip()
        ]
        service_graph[service_id] = valid_downstream
        dependency_count += len(valid_downstream)
        for downstream_id in valid_downstream:
            inbound_service_ids.add(downstream_id)

    missing_refs = {
        downstream_id
        for downstream in service_graph.values()
        for downstream_id in downstream
        if downstream_id not in seen_ids
    }
    if missing_refs:
        blocking_errors.append(
            "Topology validation failed — missing downstream services referenced by topology: "
            + ", ".join(sorted(missing_refs))
            + "."
        )

    orphaned = sorted(
        service_id
        for service_id, downstream in service_graph.items()
        if len(service_graph) > 1
        and not downstream
        and service_id not in inbound_service_ids
    )
    if orphaned:
        warnings.append(
            "Topology validation warning — orphaned services with no upstream or downstream links: "
            + ", ".join(orphaned)
            + "."
        )

    cycle = _find_cycle(service_graph)
    if cycle and observed_aws:
        warnings.append(
            "AWS snapshot contains a dependency cycle: " + " -> ".join(cycle) + "."
        )
    elif cycle:
        blocking_errors.append(
            "Topology validation failed — circular dependency detected: "
            + " -> ".join(cycle)
            + "."
        )

    updated_at = _parse_updated_at(str(payload.get("updated_at") or ""), warnings)

    return TopologyStatus(
        payload=payload,
        path=str(redact_reference(str(path))),
        exists=exists,
        updated_at=updated_at,
        service_count=len(seen_ids),
        dependency_count=dependency_count,
        resource_key_count=resource_key_count,
        preview_services=preview_services[:5],
        warnings=_unique_messages(warnings),
        blocking_errors=blocking_errors,
    )


def _join_warnings(warnings: list[str]) -> str | None:
    if not warnings:
        return None
    return " ".join(warnings)


def _resource_ref_from_service(service_id: str, resource_keys: list[str]) -> str:
    if resource_keys:
        return resource_keys[0]
    return f"service:{service_id}"


def _parse_custom_source(source_ref: str) -> TopologyChangeSet:
    path = Path(source_ref)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise TopologyImportError(
            "topology_read_failed",
            "Topology source could not be read.",
            details={"path": str(path), "reason": str(exc)},
        ) from exc
    except JSONDecodeError as exc:
        raise TopologyImportError(
            "invalid_topology_definition",
            "Topology source must be valid JSON.",
            details={"path": str(path)},
        ) from exc

    if not isinstance(payload, dict):
        raise TopologyImportError(
            "invalid_topology_definition",
            "Topology source must be a JSON object.",
            details={"path": str(path)},
        )
    return _build_custom_change_set(payload)


def _terraform_state_unavailable_change_set(
    source_ref: str, message: str
) -> TopologyChangeSet:
    return TopologyChangeSet(
        operation="noop",
        warnings=[message],
        unsupported_resources=[
            TopologyImportResource(
                resource_ref=source_ref,
                message=message,
            )
        ],
    )


def _terraform_state_resource_address(resource: dict[str, Any]) -> str:
    address = str(resource.get("address") or "").strip()
    if address:
        return address
    resource_type = str(resource.get("type") or "").strip()
    resource_name = str(resource.get("name") or "").strip()
    if not resource_type or not resource_name:
        return ""
    prefix = str(resource.get("module") or "").strip()
    if str(resource.get("mode") or "").strip() == "data":
        resource_ref = f"data.{resource_type}.{resource_name}"
    else:
        resource_ref = f"{resource_type}.{resource_name}"
    if prefix:
        return f"{prefix}.{resource_ref}"
    return resource_ref


def _terraform_state_identity_keys(
    address: str,
    resource: dict[str, Any],
    instances: list[Any],
    *,
    sensitive_values: tuple[str, ...] = (),
) -> list[str]:
    keys = [address]
    sensitive_values = tuple(
        set(sensitive_values)
        | set(
            _sensitive_topology_values({"resource": resource, "instances": instances})
        )
    )
    for field in ("provider", "type"):
        value = str(resource.get(field) or "").strip()
        if value:
            keys.append(value)
    for instance in instances:
        if not isinstance(instance, dict):
            continue
        index_key = instance.get("index_key")
        if index_key is not None and not _terraform_identity_is_sensitive(
            instance, "index_key"
        ):
            if isinstance(index_key, str):
                keys.append(f"{address}[{json.dumps(index_key)}]")
            else:
                keys.append(f"{address}[{index_key}]")
        attributes = instance.get("attributes")
        if not isinstance(attributes, dict):
            continue
        for field in ("id", "arn", "name", "resource_id", "self_link"):
            if _terraform_identity_is_sensitive(instance, field):
                continue
            value = attributes.get(field)
            if isinstance(value, str) and value.strip():
                keys.append(value.strip())
    seen: set[str] = set()
    unique: list[str] = []
    for key in keys:
        if (
            key in seen
            or redact_reference(key, sensitive_values=sensitive_values) != key
            or REDACTED in key
        ):
            continue
        seen.add(key)
        unique.append(key)
    return unique


def _terraform_identity_is_sensitive(instance: dict[str, Any], field: str) -> bool:
    """Honor state attribute paths and JSON value sensitivity masks."""
    for key in ("sensitive_attributes", "sensitive_values"):
        mask = instance.get(key)
        if mask is True:
            return True
        if isinstance(mask, dict) and mask.get(field):
            return True
        if (
            isinstance(mask, dict)
            and isinstance(mask.get("attributes"), dict)
            and mask["attributes"].get(field)
        ):
            return True
        if isinstance(mask, list) and any(
            path == []
            or path == field
            or (
                isinstance(path, list)
                and path
                and (
                    path[0] == field
                    or path == ["attributes"]
                    or path[:2] == ["attributes", field]
                )
            )
            for path in mask
        ):
            return True
    return False


def _terraform_state_dependency_refs(instances: list[Any]) -> list[str]:
    dependencies: list[str] = []
    for instance in instances:
        if not isinstance(instance, dict):
            continue
        raw_dependencies = instance.get("dependencies", [])
        if not isinstance(raw_dependencies, list):
            continue
        for dependency in raw_dependencies:
            dependency_ref = str(dependency or "").strip()
            if dependency_ref:
                dependencies.append(dependency_ref)
    return sorted(set(dependencies))


def _kubernetes_live_state_unavailable_change_set(
    source_ref: str, message: str, warnings: list[str] | None = None
) -> TopologyChangeSet:
    normalized_warnings = _unique_messages(warnings or [message])
    return TopologyChangeSet(
        operation="noop",
        warnings=normalized_warnings,
        unsupported_resources=[
            TopologyImportResource(
                resource_ref=source_ref,
                message=message,
            )
        ],
    )


def _kubernetes_source_ref_error(source_ref: str) -> str | None:
    normalized = str(source_ref or "").strip()
    if normalized == "current-context":
        return None
    if (
        normalized.startswith("context:")
        and normalized.removeprefix("context:").strip()
    ):
        return None
    return (
        "Kubernetes live-state context TODO: source must be 'current-context' "
        "or 'context:<name>'; no topology changes were applied."
    )


def _kubernetes_context_from_source_ref(source_ref: str) -> str | None:
    normalized = str(source_ref or "").strip()
    if normalized == "current-context":
        return None
    return normalized.removeprefix("context:").strip()


def _resolve_kubernetes_import_source_ref(
    source_ref: str,
    *,
    deadline: float | None = None,
) -> tuple[str, list[str]]:
    normalized = str(source_ref or "").strip()
    if normalized != "current-context":
        return source_ref, []

    remaining_seconds = (
        KUBERNETES_LIVE_STATE_TIMEOUT_SECONDS
        if deadline is None
        else deadline - monotonic()
    )
    if remaining_seconds <= 0:
        return (
            normalized,
            [
                "Kubernetes live-state context TODO: resolving the current Kubernetes "
                f"context timed out after {KUBERNETES_LIVE_STATE_TIMEOUT_SECONDS} seconds; "
                "no topology changes were applied."
            ],
        )
    try:
        completed = subprocess.run(
            ["kubectl", "config", "current-context"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=remaining_seconds,
        )
    except FileNotFoundError:
        return normalized, [_kubernetes_context_todo_message(normalized)]
    except OSError:
        return (
            normalized,
            [
                "Kubernetes live-state context TODO: kubectl could not be executed; "
                "no topology changes were applied."
            ],
        )
    except subprocess.TimeoutExpired:
        return (
            normalized,
            [
                "Kubernetes live-state context TODO: resolving the current Kubernetes "
                f"context timed out after {KUBERNETES_LIVE_STATE_TIMEOUT_SECONDS} seconds; "
                "no topology changes were applied."
            ],
        )
    except UnicodeDecodeError:
        return (
            normalized,
            [
                "Kubernetes live-state context TODO: kubectl current-context output "
                "was not valid UTF-8; no topology changes were applied."
            ],
        )
    except subprocess.CalledProcessError:
        return (
            normalized,
            [
                "Kubernetes live-state context TODO: current Kubernetes context could "
                "not be resolved; no topology changes were applied."
            ],
        )

    context_name = completed.stdout.strip()
    if not context_name:
        return (
            normalized,
            [
                "Kubernetes live-state context TODO: current Kubernetes context was "
                "empty; no topology changes were applied."
            ],
        )
    resolved = f"context:{context_name}"
    _require_safe_topology_reference(resolved)
    return resolved, []


def _kubernetes_resource_access_todo_message(source_ref: str, resource: str) -> str:
    return (
        "Kubernetes live-state context TODO: cluster access is unavailable for "
        f"'{source_ref}' resource '{resource}'; that resource kind was skipped."
    )


def _is_kubernetes_authorization_failure(
    exc: subprocess.CalledProcessError,
) -> bool:
    stderr = exc.stderr
    if isinstance(stderr, bytes):
        stderr_text = stderr.decode("utf-8", errors="replace")
    else:
        stderr_text = str(stderr or "")
    normalized = stderr_text.lower()
    return any(
        marker in normalized
        for marker in (
            "forbidden",
            "cannot list",
            "permission denied",
            "unauthorized",
        )
    )


def _kubernetes_get_args(
    base_args: list[str],
    resource: str,
    *,
    all_namespaces: bool,
    namespace: str | None = None,
) -> list[str]:
    args = [*base_args, "get", resource]
    if namespace:
        args.extend(["-n", namespace])
    elif all_namespaces:
        args.append("-A")
    args.extend(["-o", "json"])
    return args


def _kubernetes_namespace_names(items: list[Any]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(_kubernetes_metadata(item).get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _read_kubernetes_live_state(
    source_ref: str,
    *,
    deadline: float | None = None,
) -> tuple[str | None, list[str]]:
    _require_safe_topology_reference(source_ref)
    source_ref_error = _kubernetes_source_ref_error(source_ref)
    if source_ref_error:
        return None, [source_ref_error]

    base_args = ["kubectl"]
    context_name = _kubernetes_context_from_source_ref(source_ref)
    if context_name:
        base_args.extend(["--context", context_name])

    items: list[Any] = []
    warnings: list[str] = []
    successful_reads = 0
    namespace_names: list[str] = []
    if deadline is None:
        deadline = monotonic() + KUBERNETES_LIVE_STATE_TIMEOUT_SECONDS
    for resource, is_namespaced in KUBERNETES_LIVE_STATE_RESOURCES:
        attempts: list[tuple[bool, str | None]] = (
            [(True, None)] if is_namespaced else [(False, None)]
        )
        attempt_index = 0
        while attempt_index < len(attempts):
            all_namespaces, namespace = attempts[attempt_index]
            attempt_index += 1
            remaining_seconds = deadline - monotonic()
            if remaining_seconds <= 0:
                warnings.append(
                    "Kubernetes live-state context TODO: cluster access timed out after "
                    f"{KUBERNETES_LIVE_STATE_TIMEOUT_SECONDS} seconds for '{source_ref}' "
                    f"before reading resource '{resource}'; that resource kind was skipped."
                )
                break
            args = _kubernetes_get_args(
                base_args,
                resource,
                all_namespaces=all_namespaces,
                namespace=namespace,
            )
            try:
                completed = subprocess.run(
                    args,
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=remaining_seconds,
                )
            except FileNotFoundError:
                if successful_reads > 0:
                    warnings.append(
                        "Kubernetes live-state context TODO: kubectl could not be "
                        f"executed while reading resource '{resource}'; that resource "
                        "kind was skipped."
                    )
                    return json.dumps({"items": items}), _unique_messages(warnings)
                return None, [_kubernetes_context_todo_message(source_ref)]
            except OSError:
                if successful_reads > 0:
                    warnings.append(
                        "Kubernetes live-state context TODO: kubectl could not be "
                        f"executed while reading resource '{resource}'; that resource "
                        "kind was skipped."
                    )
                    return json.dumps({"items": items}), _unique_messages(warnings)
                return (
                    None,
                    [
                        "Kubernetes live-state context TODO: kubectl could not be executed; "
                        "no topology changes were applied."
                    ],
                )
            except subprocess.TimeoutExpired:
                warnings.append(
                    "Kubernetes live-state context TODO: cluster access timed out after "
                    f"{KUBERNETES_LIVE_STATE_TIMEOUT_SECONDS} seconds for '{source_ref}' "
                    f"resource '{resource}'; that resource kind was skipped."
                )
                break
            except UnicodeDecodeError:
                warnings.append(
                    "Kubernetes live-state context TODO: kubectl output was not valid UTF-8 "
                    f"for resource '{resource}'; that resource kind was skipped."
                )
                break
            except subprocess.CalledProcessError as exc:
                if all_namespaces and is_namespaced:
                    if not _is_kubernetes_authorization_failure(exc):
                        warnings.append(
                            _kubernetes_resource_access_todo_message(
                                source_ref, resource
                            )
                        )
                        break
                    warnings.append(
                        "Kubernetes live-state context TODO: all-namespaces access is "
                        f"unavailable for '{source_ref}' resource '{resource}'."
                    )
                    if namespace_names:
                        attempts.extend((False, name) for name in namespace_names)
                    else:
                        warnings.append(
                            "Kubernetes live-state context TODO: namespace-scoped "
                            f"fallback is unavailable for '{source_ref}' resource "
                            f"'{resource}' because no readable namespaces were found; "
                            "that resource kind was skipped."
                        )
                    continue
                if namespace:
                    warnings.append(
                        "Kubernetes live-state context TODO: namespace-scoped access "
                        f"is unavailable for '{source_ref}' resource '{resource}' "
                        f"in namespace '{namespace}'; that namespace was skipped."
                    )
                    continue
                warnings.append(
                    _kubernetes_resource_access_todo_message(source_ref, resource)
                )
                break

            try:
                payload = json.loads(completed.stdout)
            except JSONDecodeError:
                warnings.append(
                    "Kubernetes live-state context TODO: kubectl returned invalid JSON "
                    f"for resource '{resource}'; that resource kind was skipped."
                )
                break
            if not isinstance(payload, dict):
                warnings.append(
                    "Kubernetes live-state context TODO: kubectl output was not a JSON "
                    f"object for resource '{resource}'; that resource kind was skipped."
                )
                break
            resource_items = payload.get("items", [])
            if not isinstance(resource_items, list):
                warnings.append(
                    "Kubernetes live-state context TODO: kubectl output did not include "
                    f"an items list for resource '{resource}'; that resource kind was skipped."
                )
                break
            successful_reads += 1
            if resource == "namespaces":
                namespace_names = _kubernetes_namespace_names(resource_items)
            items.extend(resource_items)

    if successful_reads == 0:
        return None, warnings or [_kubernetes_context_todo_message(source_ref)]
    return json.dumps({"items": items}), _unique_messages(warnings)


def _kubernetes_context_todo_message(source_ref: str) -> str:
    return (
        "Kubernetes live-state context TODO: cluster access is unavailable for "
        f"'{source_ref}'; no topology changes were applied."
    )


def _kubernetes_metadata(item: dict[str, Any]) -> dict[str, Any]:
    metadata = item.get("metadata", {})
    if not isinstance(metadata, dict):
        return {}
    return metadata


def _kubernetes_resource_ref(kind: str, namespace: str, name: str) -> str:
    if kind == "Namespace":
        return f"Namespace/{name}"
    if namespace:
        return f"{kind}/{namespace}/{name}"
    return f"{kind}/{name}"


def _kubernetes_short_resource_ref(kind: str, name: str) -> str:
    return f"{kind}/{name}"


def _kubernetes_selector_key(namespace: str, selector: dict[str, str]) -> str:
    selector_text = ",".join(f"{key}={selector[key]}" for key in sorted(selector))
    if namespace:
        return f"selector:{namespace}:{selector_text}"
    return f"selector:{selector_text}"


def _kubernetes_string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    mapped: dict[str, str] = {}
    for key, raw_value in value.items():
        key_text = str(key or "").strip()
        value_text = str(raw_value or "").strip()
        if key_text and value_text:
            mapped[key_text] = value_text
    return mapped


def _kubernetes_workload_labels(item: dict[str, Any]) -> dict[str, str]:
    spec = item.get("spec", {})
    if not isinstance(spec, dict):
        return {}
    template = spec.get("template", {})
    if not isinstance(template, dict):
        return {}
    metadata = template.get("metadata", {})
    if not isinstance(metadata, dict):
        return {}
    return _kubernetes_string_map(metadata.get("labels", {}))


def _kubernetes_selector(item: dict[str, Any], kind: str) -> dict[str, str]:
    spec = item.get("spec", {})
    if not isinstance(spec, dict):
        return {}
    selector = spec.get("selector", {})
    if kind == "Service":
        return _kubernetes_string_map(selector)
    if not isinstance(selector, dict):
        return {}
    return _kubernetes_string_map(selector.get("matchLabels", {}))


def _kubernetes_selector_matches(
    selector: dict[str, str], labels: dict[str, str]
) -> bool:
    if not selector:
        return False
    return all(labels.get(key) == value for key, value in selector.items())


def _parse_kubernetes_live_state_source(
    source_ref: str,
    *,
    deadline: float | None = None,
) -> TopologyChangeSet:
    raw_text, read_warnings = _read_kubernetes_live_state(
        source_ref,
        deadline=deadline,
    )
    if raw_text is None:
        unavailable_warnings = read_warnings or [
            _kubernetes_context_todo_message(source_ref)
        ]
        return _kubernetes_live_state_unavailable_change_set(
            source_ref,
            unavailable_warnings[0],
            unavailable_warnings,
        )
    try:
        payload = json.loads(raw_text)
    except JSONDecodeError:
        return _kubernetes_live_state_unavailable_change_set(
            source_ref,
            "Kubernetes live-state context TODO: kubectl returned invalid JSON; no topology changes were applied.",
        )
    if not isinstance(payload, dict):
        return _kubernetes_live_state_unavailable_change_set(
            source_ref,
            "Kubernetes live-state context TODO: kubectl output was not a JSON object; no topology changes were applied.",
        )
    items = payload.get("items", [])
    if not isinstance(items, list):
        return _kubernetes_live_state_unavailable_change_set(
            source_ref,
            "Kubernetes live-state context TODO: kubectl output did not include an items list; no topology changes were applied.",
        )

    sensitive_values = _sensitive_topology_values(payload)
    _require_safe_topology_reference(source_ref, sensitive_values=sensitive_values)
    services_by_id: dict[str, dict[str, Any]] = {}
    accepted_resources: list[TopologyImportResource] = []
    partially_parsed_resources: list[TopologyImportResource] = []
    skipped_resources: list[TopologyImportResource] = []
    workloads: list[dict[str, Any]] = []
    cluster_services: list[dict[str, Any]] = []

    for index, item in enumerate(items, start=1):
        item_ref = f"items[{index}]"
        if not isinstance(item, dict):
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=item_ref,
                    message="Kubernetes live-state item was not a JSON object and was ignored.",
                )
            )
            continue
        kind = str(item.get("kind") or "").strip()
        metadata = _kubernetes_metadata(item)
        name = str(metadata.get("name") or "").strip()
        namespace = str(metadata.get("namespace") or "").strip()
        if not kind or not name:
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=item_ref,
                    message="Kubernetes live-state item is missing kind/name identity and was ignored.",
                )
            )
            continue
        if kind in KUBERNETES_NAMESPACED_KINDS and not namespace:
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=_kubernetes_resource_ref(kind, "", name),
                    message=(
                        "Kubernetes live-state namespaced object is missing "
                        "metadata.namespace and was ignored."
                    ),
                )
            )
            continue
        if kind not in {"Namespace", "Service", *KUBERNETES_WORKLOAD_KINDS}:
            skipped_resources.append(
                TopologyImportResource(
                    resource_ref=_kubernetes_resource_ref(kind, namespace, name),
                    message="Kubernetes object kind was skipped because it is not mapped by this connector.",
                )
            )
            continue

        resource_ref = _kubernetes_resource_ref(kind, namespace, name)
        if resource_ref in services_by_id:
            skipped_resources.append(
                TopologyImportResource(
                    resource_ref=resource_ref,
                    service_id=resource_ref,
                    message="Duplicate Kubernetes live-state object was skipped.",
                )
            )
            continue

        resource_keys = [resource_ref]
        if kind == "Namespace":
            resource_keys.append(_kubernetes_short_resource_ref(kind, name))
        api_version = str(item.get("apiVersion") or "").strip()
        if api_version:
            resource_keys.append(f"{api_version}/{resource_ref}")
        selector = _kubernetes_selector(item, kind)
        if selector:
            selector_key = _kubernetes_selector_key(namespace, selector)
            if (
                redact_reference(selector_key) == selector_key
                and redact_value(selector) == selector
            ):
                resource_keys.append(selector_key)

        seen_keys: set[str] = set()
        unique_keys: list[str] = []
        for resource_key in resource_keys:
            if resource_key in seen_keys:
                continue
            seen_keys.add(resource_key)
            unique_keys.append(resource_key)

        services_by_id[resource_ref] = {
            "id": resource_ref,
            "label": resource_ref,
            "resource_keys": unique_keys,
            "downstream": [],
        }
        accepted_resources.append(
            TopologyImportResource(
                resource_ref=resource_ref,
                service_id=resource_ref,
                message="Kubernetes live-state object was mapped into the topology graph.",
            )
        )
        if kind in KUBERNETES_WORKLOAD_KINDS:
            workloads.append(
                {
                    "service_id": resource_ref,
                    "namespace": namespace,
                    "labels": _kubernetes_workload_labels(item),
                }
            )
        elif kind == "Service":
            cluster_services.append(
                {
                    "service_id": resource_ref,
                    "namespace": namespace,
                    "selector": selector,
                }
            )

    for service_id, service in services_by_id.items():
        if service_id.startswith("Namespace/"):
            namespace = service_id.removeprefix("Namespace/")
            service["downstream"].extend(
                target_id
                for target_id in services_by_id
                if target_id != service_id
                and target_id.split("/", maxsplit=2)[1] == namespace
            )

    for cluster_service in cluster_services:
        selector = cluster_service["selector"]
        if not selector:
            continue
        for workload in workloads:
            if cluster_service["namespace"] != workload["namespace"]:
                continue
            if _kubernetes_selector_matches(selector, workload["labels"]):
                services_by_id[workload["service_id"]]["downstream"].append(
                    cluster_service["service_id"]
                )

    normalized_services = []
    for service_id in sorted(services_by_id):
        service = dict(services_by_id[service_id])
        service["downstream"] = sorted(set(service["downstream"]))
        normalized_services.append(service)

    warnings: list[str] = list(read_warnings)
    if partially_parsed_resources:
        warnings.append(
            "Kubernetes live-state import partially parsed one or more objects; malformed entries were skipped."
        )
    if skipped_resources:
        warnings.append(
            "Kubernetes live-state import skipped unsupported or duplicate objects while preserving supported context."
        )
    if not accepted_resources:
        warnings.append(
            "Kubernetes live-state import did not produce any supported resources to apply."
        )
        if not items and not read_warnings:
            return _screen_connector_change_set(
                TopologyChangeSet(
                    operation="replace",
                    services=[],
                    warnings=warnings,
                    skipped_resources=skipped_resources,
                    partially_parsed_resources=partially_parsed_resources,
                ),
                sensitive_values=sensitive_values,
            )
        return _screen_connector_change_set(
            TopologyChangeSet(
                operation="noop",
                warnings=warnings,
                skipped_resources=skipped_resources,
                partially_parsed_resources=partially_parsed_resources,
            ),
            sensitive_values=sensitive_values,
        )

    if not any(
        not item.resource_ref.startswith("Namespace/") for item in accepted_resources
    ):
        warnings.append(
            "Kubernetes live-state import did not produce any non-namespace resources to apply."
        )
        return _screen_connector_change_set(
            TopologyChangeSet(
                operation="noop",
                warnings=warnings,
                accepted_resources=accepted_resources,
                skipped_resources=skipped_resources,
                partially_parsed_resources=partially_parsed_resources,
            ),
            sensitive_values=sensitive_values,
        )

    return _screen_connector_change_set(
        TopologyChangeSet(
            operation="replace",
            services=normalized_services,
            warnings=warnings,
            accepted_resources=accepted_resources,
            skipped_resources=skipped_resources,
            partially_parsed_resources=partially_parsed_resources,
        ),
        sensitive_values=sensitive_values,
    )


def _terraform_state_staleness_warning(path: Path) -> str | None:
    try:
        modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return None
    if datetime.now(UTC) - modified_at <= timedelta(days=STALE_AFTER_DAYS):
        return None
    return f"Terraform state context is stale — state file was last modified more than {STALE_AFTER_DAYS} days ago."


def _parse_terraform_state_source(source_ref: str) -> TopologyChangeSet:
    path = Path(source_ref)
    if not path.is_file():
        return _terraform_state_unavailable_change_set(
            source_ref,
            "Terraform state context is unavailable because the source is not a readable local state file; no topology changes were applied.",
        )
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return _terraform_state_unavailable_change_set(
            source_ref,
            "Terraform state context is unavailable; no topology changes were applied.",
        )
    try:
        payload = json.loads(raw_text)
    except JSONDecodeError:
        return _terraform_state_unavailable_change_set(
            source_ref,
            "Terraform state context is unavailable because the state file is not valid JSON; no topology changes were applied.",
        )
    if not isinstance(payload, dict):
        return _terraform_state_unavailable_change_set(
            source_ref,
            "Terraform state context is unavailable because the state file is not a JSON object; no topology changes were applied.",
        )
    if "resources" not in payload:
        return _terraform_state_unavailable_change_set(
            source_ref,
            "Terraform state context is unavailable because resources are missing; no topology changes were applied.",
        )
    resources_raw = payload.get("resources")
    if not isinstance(resources_raw, list):
        return _terraform_state_unavailable_change_set(
            source_ref,
            "Terraform state context is unavailable because resources are missing or malformed; no topology changes were applied.",
        )

    sensitive_values = _sensitive_topology_values(payload)
    _require_safe_topology_reference(source_ref, sensitive_values=sensitive_values)
    warnings: list[str] = []
    stale_warning = _terraform_state_staleness_warning(path)
    if stale_warning:
        warnings.append(stale_warning)
    services_by_id: dict[str, dict[str, Any]] = {}
    dependency_refs_by_service: dict[str, list[str]] = {}
    accepted_resources: list[TopologyImportResource] = []
    partially_parsed_resources: list[TopologyImportResource] = []
    skipped_resources: list[TopologyImportResource] = []

    for index, resource in enumerate(resources_raw, start=1):
        resource_ref = f"resources[{index}]"
        if not isinstance(resource, dict):
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=resource_ref,
                    message="Terraform state resource entry was not a JSON object and was ignored.",
                )
            )
            continue
        if str(resource.get("mode") or "managed").strip() == "data":
            skipped_resources.append(
                TopologyImportResource(
                    resource_ref=_terraform_state_resource_address(resource)
                    or resource_ref,
                    message="Terraform data source was skipped because it is not a managed infrastructure resource.",
                )
            )
            continue
        address = _terraform_state_resource_address(resource)
        if not address:
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=resource_ref,
                    message="Terraform state resource is missing type/name identity and was ignored.",
                )
            )
            continue
        if address in services_by_id:
            skipped_resources.append(
                TopologyImportResource(
                    resource_ref=address,
                    service_id=address,
                    message="Duplicate Terraform state resource address was skipped.",
                )
            )
            continue
        instances = resource.get("instances", [])
        if not isinstance(instances, list):
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=address,
                    service_id=address,
                    message="Terraform state resource instances were malformed and were ignored.",
                )
            )
            instances = []
        resource_keys = _terraform_state_identity_keys(
            address, resource, instances, sensitive_values=sensitive_values
        )
        services_by_id[address] = {
            "id": address,
            "label": address,
            "resource_keys": resource_keys,
            "downstream": [],
        }
        dependency_refs_by_service[address] = _terraform_state_dependency_refs(
            instances
        )
        accepted_resources.append(
            TopologyImportResource(
                resource_ref=address,
                service_id=address,
                message="Terraform state resource was mapped into the topology graph.",
            )
        )

    resource_key_to_service_id = {
        resource_key: service_id
        for service_id, service in services_by_id.items()
        for resource_key in service["resource_keys"]
    }
    for service_id, dependency_refs in dependency_refs_by_service.items():
        for dependency_ref in dependency_refs:
            dependency_service_id = resource_key_to_service_id.get(dependency_ref)
            if dependency_service_id is None:
                partially_parsed_resources.append(
                    TopologyImportResource(
                        resource_ref=f"{service_id}->{dependency_ref}",
                        service_id=service_id,
                        message=(
                            f"Terraform dependency '{dependency_ref}' could not be resolved "
                            "inside the state and was dropped."
                        ),
                    )
                )
                continue
            services_by_id[dependency_service_id]["downstream"].append(service_id)

    services = []
    for service_id in sorted(services_by_id):
        service = dict(services_by_id[service_id])
        service["downstream"] = sorted(set(service["downstream"]))
        services.append(service)

    if partially_parsed_resources:
        warnings.append(
            "Terraform state import partially parsed one or more resources; malformed entries or unresolved relationships were skipped."
        )
    if skipped_resources:
        warnings.append(
            "Terraform state import skipped data sources or duplicate resources while preserving managed infrastructure context."
        )
    if not accepted_resources and resources_raw:
        warnings.append(
            "Terraform state import did not produce any valid managed resources to apply."
        )
        return _screen_connector_change_set(
            TopologyChangeSet(
                operation="noop",
                warnings=warnings,
                skipped_resources=skipped_resources,
                partially_parsed_resources=partially_parsed_resources,
            ),
            sensitive_values=sensitive_values,
        )

    return _screen_connector_change_set(
        TopologyChangeSet(
            operation="replace",
            services=services,
            warnings=warnings,
            accepted_resources=accepted_resources,
            skipped_resources=skipped_resources,
            partially_parsed_resources=partially_parsed_resources,
        ),
        sensitive_values=sensitive_values,
    )


def _build_custom_change_set(payload: dict[str, Any]) -> TopologyChangeSet:
    payload = _screen_topology_payload(payload)
    services_raw = payload.get("services", [])
    if not isinstance(services_raw, list):
        raise TopologyImportError(
            "invalid_topology_definition",
            "Topology definition must provide services as a list.",
        )

    services: list[dict[str, Any]] = []
    seen_service_ids: set[str] = set()
    accepted_resources: list[TopologyImportResource] = []
    skipped_resources: list[TopologyImportResource] = []
    partially_parsed_resources: list[TopologyImportResource] = []

    for index, service in enumerate(services_raw, start=1):
        entry_ref = f"service[{index}]"
        if not isinstance(service, dict):
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=entry_ref,
                    message="Service entry was not a JSON object and was ignored.",
                )
            )
            continue

        service_id = str(service.get("id", "")).strip()
        if not service_id:
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=entry_ref,
                    message="Service entry is missing an id and was ignored.",
                )
            )
            continue

        resource_keys_raw = service.get("resource_keys", [])
        if not isinstance(resource_keys_raw, list):
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=service_id,
                    service_id=service_id,
                    message="Resource keys were malformed and were dropped.",
                )
            )
            resource_keys_raw = []
        resource_keys = [
            str(resource_key).strip()
            for resource_key in resource_keys_raw
            if str(resource_key).strip()
        ]

        if service_id in seen_service_ids:
            skipped_resources.append(
                TopologyImportResource(
                    resource_ref=_resource_ref_from_service(service_id, resource_keys),
                    service_id=service_id,
                    message="Duplicate service id was skipped.",
                )
            )
            continue

        downstream_raw = service.get("downstream", [])
        if not isinstance(downstream_raw, list):
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=service_id,
                    service_id=service_id,
                    message="Downstream targets were malformed and were dropped.",
                )
            )
            downstream_raw = []
        downstream = [
            str(target).strip() for target in downstream_raw if str(target).strip()
        ]
        owner_raw = service.get("owner")
        owner = ""
        if owner_raw is not None:
            if isinstance(owner_raw, str):
                owner = owner_raw.strip()
            else:
                partially_parsed_resources.append(
                    TopologyImportResource(
                        resource_ref=service_id,
                        service_id=service_id,
                        message="Owner label was malformed and was dropped.",
                    )
                )
        owners, malformed_owners = _owner_labels(service.get("owners", []))
        if malformed_owners:
            partially_parsed_resources.append(
                TopologyImportResource(
                    resource_ref=service_id,
                    service_id=service_id,
                    message="Owner labels were malformed and were dropped.",
                )
            )

        seen_service_ids.add(service_id)
        normalized_service = {
            "id": service_id,
            "label": str(service.get("label") or service_id),
            "resource_keys": resource_keys,
            "downstream": downstream,
        }
        if owner:
            normalized_service["owner"] = owner
        if owners:
            normalized_service["owners"] = owners
        services.append(normalized_service)

        if resource_keys:
            for resource_key in resource_keys:
                accepted_resources.append(
                    TopologyImportResource(
                        resource_ref=resource_key,
                        service_id=service_id,
                        message="Resource was mapped into the topology graph.",
                    )
                )
        else:
            accepted_resources.append(
                TopologyImportResource(
                    resource_ref=f"service:{service_id}",
                    service_id=service_id,
                    message="Service was mapped into the topology graph.",
                )
            )

    valid_service_ids = {service["id"] for service in services}
    normalized_services: list[dict[str, Any]] = []
    for service in services:
        valid_downstream: list[str] = []
        for downstream_id in service["downstream"]:
            if downstream_id not in valid_service_ids:
                partially_parsed_resources.append(
                    TopologyImportResource(
                        resource_ref=f"{service['id']}->{downstream_id}",
                        service_id=service["id"],
                        message=(
                            f"Downstream service '{downstream_id}' could not be resolved "
                            "and was dropped."
                        ),
                    )
                )
                continue
            valid_downstream.append(downstream_id)
        normalized_services.append({**service, "downstream": valid_downstream})

    warnings: list[str] = []
    if partially_parsed_resources:
        warnings.append(
            "Topology import partially parsed one or more resources; malformed entries or unresolved relationships were skipped."
        )
    if skipped_resources:
        warnings.append(
            "Topology import skipped duplicate services while preserving the first valid definition."
        )

    if not accepted_resources and services_raw:
        warnings.append("Topology import did not produce any valid services to apply.")
        return TopologyChangeSet(
            operation="noop",
            warnings=warnings,
            skipped_resources=skipped_resources,
            partially_parsed_resources=partially_parsed_resources,
        )

    return TopologyChangeSet(
        operation="replace",
        services=normalized_services,
        warnings=warnings,
        accepted_resources=accepted_resources,
        skipped_resources=skipped_resources,
        partially_parsed_resources=partially_parsed_resources,
    )


def _build_unimplemented_source_handler(source_type: str) -> TopologySourceHandler:
    def handler(source_ref: str) -> TopologyChangeSet:
        message = (
            f"Topology source '{source_type}' is registered but its connector is not implemented yet; "
            "no topology changes were applied."
        )
        return TopologyChangeSet(
            operation="noop",
            warnings=[message],
            unsupported_resources=[
                TopologyImportResource(
                    resource_ref=source_ref,
                    message=message,
                )
            ],
        )

    return handler


def _active_aws_configuration(
    session, project_id: int
) -> CloudProjectConfiguration | None:
    from services.cloud_context_service import CloudContextError, CloudContextService

    try:
        config = CloudContextService()._configuration(session, project_id)
    except CloudContextError:
        return None
    return config if config.enabled and config.provider == "aws" else None


def _aws_import_available(session, project_id: int, digest: str | None) -> bool:
    from models.repositories.cloud_snapshots import (
        CloudSnapshotIntegrityError,
        snapshot_available_in_scope,
    )

    config = _active_aws_configuration(session, project_id)
    if config is None:
        return False
    try:
        return snapshot_available_in_scope(
            session,
            project_id=project_id,
            digest=digest,
            provider=config.provider,
            scope_id=config.scope_id,
        )
    except CloudSnapshotIntegrityError:
        return False


def _retained_aws_observation(
    session,
    project_id: int,
    digest: str | None,
    config: CloudProjectConfiguration | None,
) -> LiveContextSnapshot | None:
    """Resolve the project-owned digest under the writer reservation."""
    from models.repositories.cloud_snapshots import (
        CloudSnapshotIntegrityError,
        get_snapshot,
    )

    if config is None or not digest:
        return None
    try:
        observation = get_snapshot(session, project_id=project_id, digest=digest)
    except CloudSnapshotIntegrityError:
        return None
    if (
        observation is None
        or observation.provider != config.provider
        or observation.scope_id != config.scope_id
    ):
        return None
    return observation


def _aws_snapshot_source(
    observation: str | LiveContextSnapshot,
    *,
    configuration: CloudProjectConfiguration | None = None,
) -> TopologyChangeSet:
    """Convert an authorized observation. A source string alone grants no access."""
    from cloud.aws.graph import build_graph_services
    from cloud.base import LiveContextSnapshot, ReadStatus, validate_snapshot
    from services.cloud_context_service import enrich_graph_services

    if (
        not isinstance(observation, LiveContextSnapshot)
        or observation.provider != "aws"
    ):
        return TopologyChangeSet(
            operation="noop",
            warnings=[
                "AWS topology requires a project-authorized retained AWS snapshot."
            ],
        )
    snapshot = validate_snapshot(observation)
    services = build_graph_services(snapshot)
    enrich_graph_services(snapshot, services, configuration=configuration)
    mapped = {node["id"] for node in services if node["resource_keys"]}
    accepted, partial, skipped = [], [], []
    for read in snapshot.resources:
        address = read.identity.address
        item = TopologyImportResource(
            resource_ref=address,
            service_id=address if address in mapped else None,
            message=f"AWS observation status: {read.status.value}.",
        )
        if address not in mapped:
            skipped.append(item)
        elif read.status == ReadStatus.PARTIAL:
            partial.append(item)
        else:
            accepted.append(item)
    warnings = []
    if skipped or partial:
        warnings.append("AWS snapshot has incomplete or unmapped resources.")
    if not mapped:
        warnings.append("No grounded AWS resource mappings are available.")
    return TopologyChangeSet(
        operation="replace",
        services=services,
        accepted_resources=accepted,
        skipped_resources=skipped,
        partially_parsed_resources=partial,
        warnings=warnings,
    )


TOPOLOGY_SOURCE_REGISTRY: dict[str, TopologySourceHandler] = {
    "aws": _aws_snapshot_source,
    "custom": _parse_custom_source,
    "terraform": _parse_terraform_state_source,
    "cloudformation": _build_unimplemented_source_handler("cloudformation"),
    "kubernetes": _parse_kubernetes_live_state_source,
    "ansible": _build_unimplemented_source_handler("ansible"),
}


def _lookup_source_handler(source_type: str) -> TopologySourceHandler:
    normalized = str(source_type or "").strip().lower()
    handler = TOPOLOGY_SOURCE_REGISTRY.get(normalized)
    if handler is not None:
        return handler

    def unsupported_handler(source_ref: str) -> TopologyChangeSet:
        message = (
            f"Topology source '{normalized or 'unknown'}' is unsupported; "
            "no topology changes were applied."
        )
        return TopologyChangeSet(
            operation="noop",
            warnings=[message],
            unsupported_resources=[
                TopologyImportResource(
                    resource_ref=source_ref,
                    message=message,
                )
            ],
        )

    return unsupported_handler


def _current_timestamp() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _build_payload_from_change_set(
    *,
    change_set: TopologyChangeSet,
    source_type: str,
    source_ref: str,
    requested_source_ref: str | None = None,
) -> dict[str, Any]:
    import_metadata: dict[str, Any] = {
        "source_type": source_type,
        "source_ref": source_ref,
        "warnings": change_set.warnings,
        "accepted_resources": [
            item.model_dump() for item in change_set.accepted_resources
        ],
        "skipped_resources": [
            item.model_dump() for item in change_set.skipped_resources
        ],
        "partially_parsed_resources": [
            item.model_dump() for item in change_set.partially_parsed_resources
        ],
        "unsupported_resources": [
            item.model_dump() for item in change_set.unsupported_resources
        ],
    }
    if requested_source_ref:
        import_metadata["requested_source_ref"] = requested_source_ref
    return {
        "updated_at": _current_timestamp(),
        "services": change_set.services,
        "metadata": {"import": import_metadata},
    }


def _build_legacy_mirror_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key != "metadata"}


def _persist_topology_payload(
    payload: dict[str, Any],
    *,
    project: dict[str, Any],
    workspace: dict[str, Any] | None,
    source_type: str,
) -> TopologyStatus:
    payload = _screen_topology_payload(payload)
    topology_path = _topology_scope_path(project, workspace)
    candidate_status = _build_topology_status(
        payload, path=topology_path, exists=False, observed_aws=source_type == "aws"
    )
    if candidate_status.blocking_errors:
        raise TopologyImportError(
            "invalid_topology_definition",
            " ".join(candidate_status.blocking_errors),
            details={"path": str(topology_path)},
        )

    with authorized_session(SessionLocal) as session:
        if (
            source_type != "aws"
            and bool(project.get("is_default"))
            and workspace is None
            and not project_requires_authorization(session, int(project["id"]))
        ):
            legacy_path = _topology_path()
            try:
                legacy_path.parent.mkdir(parents=True, exist_ok=True)
                legacy_path.write_text(
                    json.dumps(_build_legacy_mirror_payload(payload), indent=2),
                    encoding="utf-8",
                )
            except OSError as exc:
                raise TopologyImportError(
                    "topology_write_failed",
                    "Topology definition could not be mirrored to the legacy topology file.",
                    details={"path": str(legacy_path), "reason": str(exc)},
                ) from exc
        session.add(
            TopologyVersion(
                project_id=int(project["id"]),
                workspace_id=int(workspace["id"]) if workspace is not None else None,
                source_type=source_type,
                payload_json=json.dumps(payload),
            )
        )
        session.flush()
    candidate_status.exists = True
    return candidate_status


def _canonical_service(service: dict[str, Any]) -> dict[str, Any]:
    canonical = {
        "id": str(service.get("id") or "").strip(),
        "label": str(service.get("label") or "").strip(),
        "resource_keys": sorted(
            str(item).strip()
            for item in service.get("resource_keys", [])
            if str(item).strip()
        ),
        "downstream": sorted(
            str(item).strip()
            for item in service.get("downstream", [])
            if str(item).strip()
        ),
    }
    owner = str(service.get("owner") or "").strip()
    owners, _ = _owner_labels(service.get("owners", []))
    owners = sorted(owners)
    if owner:
        canonical["owner"] = owner
    if owners:
        canonical["owners"] = owners
    return canonical


def _build_topology_diff(
    before_payload: dict[str, Any] | None,
    after_payload: dict[str, Any] | None,
) -> TopologyImportDiff:
    before_services = before_payload.get("services", []) if before_payload else []
    after_services = after_payload.get("services", []) if after_payload else []

    before_map = {
        service["id"]: _canonical_service(service)
        for service in before_services
        if isinstance(service, dict) and str(service.get("id") or "").strip()
    }
    after_map = {
        service["id"]: _canonical_service(service)
        for service in after_services
        if isinstance(service, dict) and str(service.get("id") or "").strip()
    }

    added = sorted(
        service_id for service_id in after_map if service_id not in before_map
    )
    removed = sorted(
        service_id for service_id in before_map if service_id not in after_map
    )
    changed = sorted(
        service_id
        for service_id in before_map.keys() & after_map.keys()
        if before_map[service_id] != after_map[service_id]
    )
    return TopologyImportDiff(
        added_services=added,
        removed_services=removed,
        changed_services=changed,
    )


def _build_import_result(
    *,
    source_type: str,
    source_ref: str,
    applied: bool,
    change_set: TopologyChangeSet,
    before_payload: dict[str, Any] | None,
    after_payload: dict[str, Any] | None,
    warnings: list[str],
) -> TopologyImportResult:
    result = TopologyImportResult(
        source_type=source_type,
        source_ref=source_ref,
        applied=applied,
        warnings=_unique_messages(warnings),
        accepted_resources=change_set.accepted_resources,
        skipped_resources=change_set.skipped_resources,
        partially_parsed_resources=change_set.partially_parsed_resources,
        unsupported_resources=change_set.unsupported_resources,
        diff=_build_topology_diff(before_payload, after_payload),
    )
    screened = redact_value(result.model_dump())
    screened["source_ref"] = redact_reference(result.source_ref)
    return TopologyImportResult(**screened)


def _topology_source_revision(session, project, workspace):
    """Identify a source version even when a replacement has identical contents."""
    return (
        session.query(TopologyVersion.id)
        .filter(
            TopologyVersion.project_id == int(project["id"]),
            TopologyVersion.workspace_id
            == (int(workspace["id"]) if workspace else None),
        )
        .order_by(TopologyVersion.id.desc())
        .limit(1)
        .scalar()
    )


def _require_unchanged_topology_source(session, project, workspace, revision, payload):
    current_payload, _, _ = _load_latest_topology_payload(project, workspace)
    if (
        _topology_source_revision(session, project, workspace) != revision
        or current_payload != payload
    ):
        raise TopologyImportError(
            "topology_source_changed",
            "Topology changed during collection; retry against the current source.",
        )


def check_topology_drift(
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
    force: bool = False,
) -> TopologyDriftStatus:
    """Collect outside the writer reservation and revalidate before caching.

    Nested reads only reuse cached status: the caller owns its transaction and
    this service cannot release that transaction around external collection.
    """
    nested_operation = has_authorized_session()
    with authorized_session(SessionLocal) as authorization_session:
        interval_hours = get_topology_drift_check_interval_hours()
        project = build_project_payload(
            resolve_project_reference(project_id=project_id, project_key=project_key)
        )
        workspace_record = resolve_workspace_reference(
            project_id=int(project["id"]),
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
        workspace = (
            build_workspace_payload(workspace_record)
            if workspace_record is not None
            else None
        )
        guard_project(
            authorization_session,
            int(project["id"]),
            workspace_record.id if workspace_record else None,
            "topology.read",
            mutation=False,
        )
        if force:
            guard_project(
                authorization_session,
                int(project["id"]),
                workspace_record.id if workspace_record else None,
                "topology.manage",
                mutation=True,
            )
        payload, _, status_override = _load_latest_topology_payload(project, workspace)
        import_metadata = _import_metadata(payload or {})
        source_type = str(import_metadata.get("source_type") or "").strip() or None
        source_ref = str(import_metadata.get("source_ref") or "").strip() or None
        cached_status = _load_cached_topology_drift(project, workspace)

        if not force and (
            nested_operation
            or project_requires_authorization(authorization_session, int(project["id"]))
        ):
            if cached_status is not None and _cached_drift_matches_source(
                cached_status, source_type, source_ref
            ):
                return cached_status
            return _build_drift_status(
                status="unavailable",
                interval_hours=interval_hours,
                source_type=source_type,
                source_ref=source_ref,
                warnings=[
                    "Topology drift requires an authorized refresh for this project."
                ],
            )

        if (
            not force
            and _cached_drift_matches_source(cached_status, source_type, source_ref)
            and not _is_drift_check_due(cached_status, interval_hours)
        ):
            return cached_status or _build_drift_status(
                status="unavailable",
                interval_hours=interval_hours,
                source_type=source_type,
                source_ref=source_ref,
                warnings=["Topology drift check is unavailable."],
            )

        if payload is None or status_override is not None:
            return _save_topology_drift(
                project,
                _build_drift_status(
                    status="unavailable",
                    interval_hours=interval_hours,
                    source_type=source_type,
                    source_ref=source_ref,
                    warnings=[
                        "Topology drift is unavailable because no valid topology import is active."
                    ],
                ),
                workspace,
            )

        if not source_type or not source_ref:
            return _save_topology_drift(
                project,
                _build_drift_status(
                    status="unavailable",
                    interval_hours=interval_hours,
                    source_type=source_type,
                    source_ref=source_ref,
                    warnings=[
                        "Topology drift is unavailable because the active topology does not include an import source reference."
                    ],
                ),
                workspace,
            )

        if source_type == "manual":
            return _save_topology_drift(
                project,
                _build_drift_status(
                    status="unavailable",
                    interval_hours=interval_hours,
                    source_type=source_type,
                    source_ref=source_ref,
                    warnings=[
                        "Topology drift is unavailable for manual topology uploads because there is no source connector to re-evaluate."
                    ],
                ),
                workspace,
            )

        if nested_operation:
            raise TopologyImportError(
                "topology_collection_unavailable",
                "Topology collection requires a separate operation.",
            )
        revision = _topology_source_revision(authorization_session, project, workspace)

    collection_error = None
    try:
        _require_safe_topology_reference(source_ref)
        change_set = _lookup_source_handler(source_type)(source_ref)
    except TopologyImportError as exc:
        collection_error = exc

    with authorized_session(SessionLocal) as authorization_session:
        guard_project(
            authorization_session,
            int(project["id"]),
            int(workspace["id"]) if workspace else None,
            "topology.manage" if force else "topology.read",
            mutation=force,
        )
        # A legacy scope may have become protected while the connector was running.
        if not force and project_requires_authorization(
            authorization_session, int(project["id"])
        ):
            guard_project(
                authorization_session,
                int(project["id"]),
                int(workspace["id"]) if workspace else None,
                "topology.manage",
                mutation=True,
            )
        _require_unchanged_topology_source(
            authorization_session, project, workspace, revision, payload
        )
        if collection_error is not None:
            return _save_topology_drift(
                project,
                _build_drift_status(
                    status="unavailable",
                    interval_hours=interval_hours,
                    source_type=source_type,
                    source_ref=source_ref,
                    warnings=[str(collection_error)],
                ),
                workspace,
            )

        if source_type == "kubernetes" and (
            _has_kubernetes_live_state_todo_warnings(change_set.warnings)
            or bool(change_set.partially_parsed_resources)
        ):
            return _save_topology_drift(
                project,
                _build_drift_status(
                    status="unavailable",
                    interval_hours=interval_hours,
                    source_type=source_type,
                    source_ref=source_ref,
                    warnings=change_set.warnings,
                ),
                workspace,
            )

        if change_set.operation != "replace":
            return _save_topology_drift(
                project,
                _build_drift_status(
                    status="unsupported",
                    interval_hours=interval_hours,
                    source_type=source_type,
                    source_ref=source_ref,
                    warnings=change_set.warnings
                    or [
                        "Topology drift is not supported for the active source connector yet."
                    ],
                ),
                workspace,
            )

        current_resources = _resource_snapshot(payload)
        candidate_payload = {"services": change_set.services}
        candidate_resources = _resource_snapshot(candidate_payload)
        added_resources = sorted(
            resource_ref
            for resource_ref in candidate_resources
            if resource_ref not in current_resources
        )
        removed_resources = sorted(
            resource_ref
            for resource_ref in current_resources
            if resource_ref not in candidate_resources
        )
        modified_resources = sorted(
            resource_ref
            for resource_ref in current_resources.keys() & candidate_resources.keys()
            if current_resources[resource_ref] != candidate_resources[resource_ref]
        )
        drift_status = _build_drift_status(
            status=(
                "drifted"
                if added_resources or removed_resources or modified_resources
                else "up_to_date"
            ),
            interval_hours=interval_hours,
            source_type=source_type,
            source_ref=source_ref,
            total_resource_count=max(len(current_resources), len(candidate_resources)),
            added_resources=added_resources,
            removed_resources=removed_resources,
            modified_resources=modified_resources,
            warnings=change_set.warnings,
        )
        return _save_topology_drift(project, drift_status, workspace)


def get_topology_status(
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
    _analysis_changes: list[UnifiedChange] | None = None,
) -> TopologyStatus:
    """Return the active topology context with validation details for admin workflows."""
    with authorized_session(SessionLocal) as authorization_session:
        project = build_project_payload(
            resolve_project_reference(project_id=project_id, project_key=project_key)
        )
        workspace_record = resolve_workspace_reference(
            project_id=int(project["id"]),
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
        workspace = (
            build_workspace_payload(workspace_record)
            if workspace_record is not None
            else None
        )
        guard_project(
            authorization_session,
            int(project["id"]),
            workspace_record.id if workspace_record else None,
            "topology.read",
            mutation=False,
        )
        payload, topology_path, status_override = _load_latest_topology_payload(
            project, workspace
        )
        if status_override is not None and payload is None:
            status_override.warnings = _unique_messages(
                list(status_override.warnings)
                + _load_topology_source_status_warnings(project, workspace)
            )
            return status_override
        if payload is None:
            source_status_warnings = _load_topology_source_status_warnings(
                project, workspace
            )
            if bool(project.get("is_default")) and not project_requires_authorization(
                authorization_session, int(project["id"])
            ):
                legacy_status = _read_legacy_topology_status()
                if legacy_status is not None:
                    legacy_status.warnings = _unique_messages(
                        list(legacy_status.warnings) + source_status_warnings
                    )
                    return legacy_status
            return TopologyStatus(
                path=str(topology_path),
                exists=False,
                warnings=[
                    "Blast radius may be incomplete — service topology is not configured."
                ]
                + source_status_warnings,
            )
        status = _build_topology_status(
            payload,
            path=topology_path,
            exists=True,
            observed_aws=status_override is None
            and _import_metadata(payload).get("source_type") == "aws",
        )
        status.warnings = _unique_messages(
            list(status.warnings)
            + _load_topology_source_status_warnings(
                project,
                workspace,
                active_payload=payload,
                require_active_match=True,
            )
        )
        revision = _topology_source_revision(authorization_session, project, workspace)
    status.drift = check_topology_drift(
        project_id=int(project["id"]),
        workspace_id=int(workspace["id"]) if workspace is not None else None,
    )
    with authorized_session(SessionLocal) as authorization_session:
        guard_project(
            authorization_session,
            int(project["id"]),
            int(workspace["id"]) if workspace else None,
            "topology.read",
            mutation=False,
        )
        _require_unchanged_topology_source(
            authorization_session, project, workspace, revision, payload
        )
        if (
            _analysis_changes
            and status_override is None
            and _import_metadata(payload).get("source_type") == "aws"
        ):
            # The validated import and active configuration share this writer
            # reservation. Only comparison tokens leave it on parsed changes.
            from services.cloud_identity_service import read_scope_key

            config = _active_aws_configuration(
                authorization_session, int(project["id"])
            )
            if config and config.scope_id:
                key = read_scope_key(
                    authorization_session, int(project["id"]), config.scope_id
                )
                if key is not None:
                    for change in _analysis_changes:
                        change.bind_aws_scope_key(key)
        return status


def import_topology_source(
    source_type: str,
    source_ref: str,
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
) -> TopologyImportResult:
    """Import topology through the shared source registry."""
    nested_operation = has_authorized_session()
    with authorized_session(SessionLocal) as authorization_session:
        _require_safe_topology_reference(source_ref)
        _require_safe_topology_reference(source_type)
        normalized_source_type = str(source_type or "").strip().lower()
        if not normalized_source_type:
            raise TopologyImportError(
                "invalid_topology_source",
                "Topology source type is required.",
            )

        project = build_project_payload(
            resolve_project_reference(project_id=project_id, project_key=project_key)
        )
        workspace_record = resolve_workspace_reference(
            project_id=int(project["id"]),
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
        workspace = (
            build_workspace_payload(workspace_record)
            if workspace_record is not None
            else None
        )
        guard_project(
            authorization_session,
            int(project["id"]),
            workspace_record.id if workspace_record else None,
            "topology.manage",
            mutation=True,
        )
        previous_payload, _, _ = _load_latest_topology_payload(project, workspace)
        if nested_operation:
            raise TopologyImportError(
                "topology_collection_unavailable",
                "Topology collection requires a separate operation.",
            )
        revision = _topology_source_revision(authorization_session, project, workspace)

    resolved_source_ref = source_ref
    source_ref_warnings: list[str] = []
    kubernetes_deadline: float | None = None
    if normalized_source_type == "kubernetes":
        kubernetes_deadline = monotonic() + KUBERNETES_LIVE_STATE_TIMEOUT_SECONDS
        resolved_source_ref, source_ref_warnings = (
            _resolve_kubernetes_import_source_ref(
                source_ref,
                deadline=kubernetes_deadline,
            )
        )
    if source_ref_warnings:
        change_set = _kubernetes_live_state_unavailable_change_set(
            resolved_source_ref,
            source_ref_warnings[0],
            source_ref_warnings,
        )
    elif normalized_source_type == "kubernetes":
        change_set = _parse_kubernetes_live_state_source(
            resolved_source_ref,
            deadline=kubernetes_deadline,
        )
    elif normalized_source_type != "aws":
        change_set = _lookup_source_handler(normalized_source_type)(resolved_source_ref)

    with authorized_session(SessionLocal) as authorization_session:
        guard_project(
            authorization_session,
            int(project["id"]),
            int(workspace["id"]) if workspace else None,
            "topology.manage",
            mutation=True,
        )
        _require_unchanged_topology_source(
            authorization_session, project, workspace, revision, previous_payload
        )
        observation = None
        if normalized_source_type == "aws":
            # The snapshot covers the whole project, even for workspace imports.
            guard_project(
                authorization_session,
                int(project["id"]),
                capability="report.read",
                mutation=False,
            )
            config = _active_aws_configuration(
                authorization_session, int(project["id"])
            )
            observation = _retained_aws_observation(
                authorization_session, int(project["id"]), resolved_source_ref, config
            )
            aws_handler = cast(AwsSnapshotSourceHandler, _lookup_source_handler("aws"))
            change_set = aws_handler(
                observation if observation is not None else resolved_source_ref,
                configuration=config,
            )
        warnings = list(change_set.warnings)

        if change_set.operation == "noop":
            if normalized_source_type == "kubernetes":
                _save_topology_source_status(
                    project=project,
                    workspace=workspace,
                    source_type=normalized_source_type,
                    source_ref=resolved_source_ref,
                    warnings=warnings,
                )
                _save_topology_drift(
                    project,
                    _build_drift_status(
                        status="unavailable",
                        interval_hours=get_topology_drift_check_interval_hours(),
                        source_type=normalized_source_type,
                        source_ref=resolved_source_ref,
                        warnings=warnings,
                    ),
                    workspace,
                )
            return _build_import_result(
                source_type=normalized_source_type,
                source_ref=resolved_source_ref,
                applied=False,
                change_set=change_set,
                before_payload=previous_payload,
                after_payload=previous_payload,
                warnings=warnings,
            )

        payload = _build_payload_from_change_set(
            change_set=change_set,
            source_type=normalized_source_type,
            source_ref=resolved_source_ref,
            requested_source_ref=(
                "current-context"
                if normalized_source_type == "kubernetes"
                and str(source_ref or "").strip() == "current-context"
                else None
            ),
        )
        if observation is not None:
            payload["updated_at"] = observation.read_window_end.isoformat()
        status = _persist_topology_payload(
            payload,
            project=project,
            workspace=workspace,
            source_type=normalized_source_type,
        )
        if observation is not None:
            warnings = _unique_messages([*warnings, *status.warnings])
        _save_topology_source_status(
            project=project,
            workspace=workspace,
            source_type=normalized_source_type,
            source_ref=resolved_source_ref,
            warnings=[],
            replace_existing=normalized_source_type != "kubernetes",
        )
        _save_topology_drift(
            project,
            _build_drift_status(
                status=(
                    "unavailable"
                    if normalized_source_type == "kubernetes"
                    and _has_kubernetes_live_state_degradation_warnings(warnings)
                    else "up_to_date"
                ),
                interval_hours=get_topology_drift_check_interval_hours(),
                source_type=normalized_source_type,
                source_ref=resolved_source_ref,
                total_resource_count=len(_resource_snapshot(status.payload or {})),
                warnings=warnings,
            ),
            workspace,
        )
        if (
            normalized_source_type == "kubernetes"
            and str(source_ref or "").strip() == "current-context"
            and resolved_source_ref != "current-context"
        ):
            _save_topology_source_status(
                project=project,
                workspace=workspace,
                source_type=normalized_source_type,
                source_ref="current-context",
                warnings=[],
            )
        return _build_import_result(
            source_type=normalized_source_type,
            source_ref=resolved_source_ref,
            applied=True,
            change_set=change_set,
            before_payload=previous_payload,
            after_payload=status.payload,
            warnings=warnings,
        )


def save_topology_definition(
    raw_text: str,
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
) -> TopologyStatus:
    """Persist topology input as the active blast-radius context and return validation feedback."""
    with authorized_session(SessionLocal) as authorization_session:
        validation_status = validate_topology_definition(
            raw_text,
            project_id=project_id,
            project_key=project_key,
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
        if validation_status.blocking_errors:
            raise ValueError(" ".join(validation_status.blocking_errors))

        payload = dict(validation_status.payload or {})
        project = build_project_payload(
            resolve_project_reference(project_id=project_id, project_key=project_key)
        )
        workspace_record = resolve_workspace_reference(
            project_id=int(project["id"]),
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
        workspace = (
            build_workspace_payload(workspace_record)
            if workspace_record is not None
            else None
        )
        guard_project(
            authorization_session,
            int(project["id"]),
            workspace_record.id if workspace_record else None,
            "topology.manage",
            mutation=True,
        )
        change_set = _build_custom_change_set(payload)

        try:
            status = _persist_topology_payload(
                _build_payload_from_change_set(
                    change_set=change_set,
                    source_type="manual",
                    source_ref="inline://manual-topology",
                ),
                project=project,
                workspace=workspace,
                source_type="manual",
            )
            _save_topology_source_status(
                project=project,
                workspace=workspace,
                source_type="manual",
                source_ref="inline://manual-topology",
                warnings=[],
                replace_existing=True,
            )
            status = get_topology_status(
                project_id=int(project["id"]),
                workspace_id=int(workspace["id"]) if workspace is not None else None,
            )
            return status
        except TopologyImportError as exc:
            raise ValueError(exc.message) from exc


def validate_topology_definition(
    raw_text: str,
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
) -> TopologyStatus:
    """Validate topology input without persisting it."""
    with authorized_session(SessionLocal) as authorization_session:
        try:
            payload = json.loads(raw_text)
        except JSONDecodeError as exc:
            raise ValueError("Topology definition must be valid JSON.") from exc

        if not isinstance(payload, dict):
            raise ValueError("Topology definition must be a JSON object.")

        project = build_project_payload(
            resolve_project_reference(project_id=project_id, project_key=project_key)
        )
        workspace_record = resolve_workspace_reference(
            project_id=int(project["id"]),
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
        workspace = (
            build_workspace_payload(workspace_record)
            if workspace_record is not None
            else None
        )
        guard_project(
            authorization_session,
            int(project["id"]),
            workspace_record.id if workspace_record else None,
            "topology.read",
            mutation=False,
        )
        validation_payload = dict(payload)
        validation_payload["updated_at"] = _current_timestamp()
        validation_status = _build_topology_status(
            validation_payload,
            path=_topology_scope_path(project, workspace),
            exists=False,
        )

        if validation_status.payload is None and validation_status.blocking_errors:
            return validation_status

        change_set = _build_custom_change_set(payload)
        if change_set.operation == "noop" and payload.get("services"):
            message = _join_warnings(change_set.warnings) or (
                "Topology import did not produce any valid services to apply."
            )
            validation_status.blocking_errors.append(message)
        validation_status.warnings = _unique_messages(
            list(validation_status.warnings) + list(change_set.warnings)
        )
        return validation_status


def topology_analysis_inputs(status: TopologyStatus) -> tuple[dict | None, str | None]:
    """Use the payload and warnings from the same authorized status read."""
    return status.payload, _join_warnings(status.blocking_errors + status.warnings)


def load_topology(
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
) -> tuple[dict | None, str | None]:
    """Load topology context and return an optional warning."""
    status = get_topology_status(
        project_id=project_id,
        project_key=project_key,
        workspace_id=workspace_id,
        workspace_key=workspace_key,
    )
    return topology_analysis_inputs(status)
