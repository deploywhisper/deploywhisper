"""Analysis workflow orchestration."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
import html
import json
import math
from datetime import UTC, datetime
from time import perf_counter
from typing import Any
from pydantic import BaseModel, Field

from analysis.blast_radius import (
    BlastRadiusResult,
    aws_topology_freshness,
    compute_blast_radius,
)
from analysis.cloud_grounding import apply_grounding_degradation
from analysis.divergence import DivergenceAssessment
from cloud.collection import CollectionBudget, PlanGroundingOutcome
from analysis.incident_matcher import (
    IncidentMatch,
    find_incident_matches,
)
from analysis.risk_engine import score_evidence
from analysis.risk_scorer import (
    RiskAssessment,
    apply_context_uncertainty,
    apply_divergence_floor,
    score_changes,
)
from analysis.rollback_planner import RollbackPlan, generate_rollback_plan
from evidence.extractor import extract_batch_evidence
from evidence.mappers import build_findings
from evidence.models import (
    ContextCompleteness,
    ContextSourceMetadata,
    ContextSourceFreshness,
    EvidenceItem,
    Finding,
    OwnerSignal,
)
from llm.narrator import NarrativeResult, generate_narrative
from services.content_security import (
    REDACTION_WARNING,
    redact_value,
    sensitive_submission_values,
)
from llm.prompt_security import (
    UNTRUSTED_DATA_SYSTEM_INSTRUCTION,
    build_untrusted_json_payload,
)
from llm.providers import generate_completion_with_settings, SENSITIVE_RESPONSE_NOTICE
from parsers.base import ParseBatchResult, UnifiedChange, is_non_mutating_action
from services.intake_service import (
    build_parse_batch,
    artifact_security_aliases,
    remap_artifact_identities,
)
from services.ai_iac_risk_service import label_ai_iac_risk_findings
from services.divergence_service import (
    DivergenceRequestError,
    compare_retained_plan,
    divergence_admission,
    divergence_findings,
    divergence_has_gaps,
    ensure_comparison_publishable,
)
from services.project_service import (
    ProjectResolutionError,
    resolve_project_reference,
    resolve_workspace_reference,
)
from services.report_service import (
    REPORT_SCHEMA_VERSION,
    build_share_report_link,
    persist_analysis_report,
    readable_report_schema_version,
)
from services.settings_service import resolve_provider_runtime
from services.submission_manifest import SubmissionManifest, build_submission_manifest
from services.incident_service import get_incident_index_snapshot
from services.confidence_ledger import EvidenceLawStatus, evidence_law_status
from services.ownership_service import (
    CodeownersSource,
    build_ownership_context,
    uploaded_codeowners_sources,
)
from services.topology_service import (
    STALE_AFTER_DAYS,
    TopologyStatus,
    get_topology_status,
    topology_analysis_inputs,
)


def evaluate_evidence(
    evidence_items: list[EvidenceItem],
    *,
    partial_context: bool = False,
    topology: dict | None = None,
    raw_files: dict[str, bytes | None] | None = None,
    change_metadata_by_id: dict[str, dict[str, Any]] | None = None,
    supplemental_changes: list[UnifiedChange] | None = None,
    completion_client=None,
    allow_llm_assistance: bool = True,
    sensitive_values: tuple[str, ...] = (),
) -> RiskAssessment:
    """Return a reusable unified risk assessment from evidence inputs."""
    return score_evidence(
        evidence_items,
        partial_context=partial_context,
        topology=topology,
        raw_files=raw_files,
        change_metadata_by_id=change_metadata_by_id,
        supplemental_changes=supplemental_changes,
        completion_client=completion_client,
        allow_llm_assistance=allow_llm_assistance,
        sensitive_values=sensitive_values,
    )


def _change_metadata_by_id(batch: ParseBatchResult) -> dict[str, dict[str, Any]]:
    metadata_by_id: dict[str, dict[str, Any]] = {}
    for file_result in batch.files:
        if file_result.status != "parsed":
            continue
        for change in file_result.changes:
            if change.metadata:
                metadata_by_id[change.change_id] = dict(change.metadata)
    return metadata_by_id


def _all_changes_are_non_mutating_terraform(changes: list[UnifiedChange]) -> bool:
    return bool(changes) and all(
        change.tool == "terraform" and is_non_mutating_action(change.action)
        for change in changes
    )


def _supplemental_non_mutating_terraform_changes(
    changes: list[UnifiedChange], evidence_items: list[EvidenceItem]
) -> list[UnifiedChange]:
    evidence_change_ids = {
        change_id
        for item in evidence_items
        for change_id in item.related_change_ids
        if change_id
    }
    return [
        change
        for change in changes
        if change.tool == "terraform"
        and is_non_mutating_action(change.action)
        and change.change_id not in evidence_change_ids
    ]


def evaluate_parse_batch(
    batch: ParseBatchResult,
    *,
    partial_context: bool | None = None,
    evidence_items: list[EvidenceItem] | None = None,
    topology: dict | None = None,
    raw_files: dict[str, bytes | None] | None = None,
    completion_client=None,
    allow_llm_assistance: bool = True,
    sensitive_values: tuple[str, ...] = (),
) -> RiskAssessment:
    """Compatibility wrapper that scores extracted evidence for a parse batch."""
    scored_evidence_items = (
        list(evidence_items)
        if evidence_items is not None
        else extract_batch_evidence(batch)
    )
    changes = _collect_changes(batch)
    partial_context_value = (
        batch.has_partial_context if partial_context is None else partial_context
    )
    if not scored_evidence_items and _all_changes_are_non_mutating_terraform(changes):
        return score_changes(
            changes,
            partial_context=partial_context_value,
            topology=topology,
            raw_files=raw_files,
            completion_client=completion_client,
            allow_llm_assistance=allow_llm_assistance,
            sensitive_values=sensitive_values,
        )
    if not scored_evidence_items:
        scored_evidence_items = extract_batch_evidence(batch)
    return evaluate_evidence(
        scored_evidence_items,
        partial_context=partial_context_value,
        topology=topology,
        raw_files=raw_files,
        change_metadata_by_id=_change_metadata_by_id(batch),
        supplemental_changes=_supplemental_non_mutating_terraform_changes(
            changes, scored_evidence_items
        ),
        completion_client=completion_client,
        allow_llm_assistance=allow_llm_assistance,
        sensitive_values=sensitive_values,
    )


class AnalysisArtifacts(BaseModel):
    cloud_collection: CollectionBudget | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Operational metrics from a trusted optional cloud collection",
    )
    parse_batch: ParseBatchResult = Field(..., description="Per-file parse results")
    submission_manifest: SubmissionManifest = Field(
        default_factory=SubmissionManifest,
        description="Submission coverage and artifact outcome manifest",
    )
    evidence_items: list[EvidenceItem] = Field(
        default_factory=list,
        description="Traceable evidence extracted from parsed changes",
    )
    findings: list[Finding] = Field(
        default_factory=list,
        description="Reviewer-facing findings with explicit confidence",
    )
    assessment: RiskAssessment = Field(..., description="Unified risk assessment")
    blast_radius: BlastRadiusResult = Field(..., description="Blast radius result")
    rollback_plan: RollbackPlan = Field(..., description="Rollback planning result")
    incident_matches: list[IncidentMatch] = Field(
        default_factory=list, description="Incident similarity matches"
    )
    narrative: NarrativeResult = Field(..., description="Narrative briefing result")


class AnalysisRunResult(AnalysisArtifacts):
    live_context: DivergenceAssessment | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    persisted_report: dict = Field(..., description="Persisted report metadata")


class AnalysisPersistenceError(RuntimeError):
    """Raised when report persistence fails after deterministic analysis completed."""

    code = "report_persistence_failed"
    public_reason = (
        "Report persistence did not complete. Retry the analysis; if it repeats, "
        "review local application logs and persistence configuration."
    )

    def __init__(self, reason: str) -> None:
        super().__init__(
            "Report persistence failed; final analysis success was not returned."
        )
        self.reason = reason


class AdvisorySummary(BaseModel):
    advisory_only: bool = Field(
        ..., description="Whether the output is advisory rather than blocking"
    )
    should_block: bool = Field(
        ..., description="Whether DeployWhisper itself should block deployment"
    )
    requires_attention: bool = Field(
        ..., description="Whether humans should provide additional review"
    )
    severity: str = Field(..., description="Shared risk severity")
    recommendation: str = Field(..., description="Shared deploy recommendation")
    top_risk: str = Field(..., description="Most important shared risk summary")
    partial_context: bool = Field(
        ..., description="Whether parser coverage was partial"
    )
    narrative_degraded: bool = Field(
        ..., description="Whether narrative generation degraded to fallback output"
    )
    uncertainty_flags: list[str] = Field(
        default_factory=list, description="Machine-readable uncertainty indicators"
    )


class ShareSummary(BaseModel):
    advisory_only: bool = Field(
        ..., description="Whether the shared summary is advisory rather than blocking"
    )
    should_block: bool = Field(
        ..., description="Whether DeployWhisper itself should block deployment"
    )
    severity: str = Field(..., description="Risk severity for the shared summary")
    recommendation: str = Field(
        ..., description="Deploy recommendation for the shared summary"
    )
    headline: str = Field(
        ..., description="Top narrative line for PR or approval-thread use"
    )
    blast_radius_summary: str = Field(..., description="Concise blast-radius summary")
    rollback_summary: str = Field(..., description="Concise rollback summary")
    uncertainty_summary: str = Field(
        ..., description="Concise uncertainty and review note"
    )
    markdown: str = Field(..., description="Markdown-ready advisory summary")
    plain_text: str = Field(..., description="Plain-text advisory summary")
    json_payload: "ShareSummaryJsonPayload" = Field(
        ..., description="Machine-friendly share-summary payload"
    )


class ShareSummaryFinding(BaseModel):
    title: str = Field(..., description="Short finding title for sharing")
    severity: str = Field(..., description="Finding severity")
    evidence_count: int = Field(..., description="Evidence items linked to the finding")
    confidence: float = Field(..., description="Finding confidence score")
    evidence_label: str | None = Field(
        default=None,
        description="Reviewer-facing label for external or non-DeployWhisper evidence",
    )


class ShareSummaryContext(BaseModel):
    score: float = Field(..., description="Context completeness score")
    label: str = Field(..., description="Context completeness badge label")
    summary: str = Field(..., description="Short context completeness summary")


class ShareSummaryScannerConflict(BaseModel):
    finding_id: str = Field(..., description="Finding with conflicting scanner context")
    finding_title: str = Field(..., description="Reviewer-facing finding title")
    scanner_source: str = Field(..., description="Scanner evidence source reference")
    scanner_freshness: str = Field(..., description="Scanner source freshness status")
    deterministic_source: str = Field(
        ..., description="DeployWhisper deterministic evidence source"
    )
    deterministic_freshness: str = Field(
        ..., description="DeployWhisper deterministic source freshness status"
    )
    conflict_summary: str = Field(..., description="Short conflict explanation")
    confidence_impact: str = Field(
        ..., description="How the conflict affects confidence interpretation"
    )
    recommended_verification: str = Field(
        ..., description="Reviewer action for resolving the conflict"
    )


class ShareSummaryJsonPayload(BaseModel):
    version: str = Field(default="v1", description="Share-summary payload version")
    report_schema_version: str = Field(
        default=REPORT_SCHEMA_VERSION,
        description="Report schema version used by the source persisted report",
    )
    report_id: int | None = Field(default=None, description="Persisted report ID")
    report_link: str | None = Field(default=None, description="Deep link to the report")
    rollback_link: str | None = Field(
        default=None, description="Deep link to the report rollback view"
    )
    verdict_banner: str = Field(..., description="Verdict banner for PR comments")
    evidence_law_status: EvidenceLawStatus = Field(
        ..., description="Evidence Law verification status for severe claims"
    )
    evidence_law_detail: str = Field(
        ..., description="Human-readable Evidence Law verification detail"
    )
    headline: str = Field(..., description="Top summary line")
    top_findings: list[ShareSummaryFinding] = Field(
        default_factory=list, description="Top findings to surface"
    )
    evidence_count: int = Field(..., description="Total evidence-item count")
    external_evidence_count: int = Field(
        default=0,
        description="External scanner evidence items included as review context",
    )
    external_evidence_summary: str | None = Field(
        default=None,
        description="How external scanner context should be interpreted",
    )
    scanner_conflicts: list[ShareSummaryScannerConflict] = Field(
        default_factory=list,
        description="Scanner-vs-deterministic/context conflicts requiring review",
    )
    blast_radius_summary: str = Field(..., description="Concise blast-radius summary")
    rollback_summary: str = Field(..., description="Concise rollback summary")
    context_completeness: ShareSummaryContext = Field(
        ..., description="Context completeness summary"
    )
    advisory_summary: str = Field(..., description="Advisory-only review summary")


_SHARE_SUMMARY_BASE_FINDING_LIMIT = 3
_SHARE_SUMMARY_EXTERNAL_CONTEXT_EXTRA_LIMIT = 2
# Reports derive the insufficient-context flag from their stored score (< 0.70).
_UNVERIFIED_DIVERGENCE_CONTEXT_CAP = 0.69


def _collect_changes(parse_batch: ParseBatchResult) -> list[UnifiedChange]:
    changes: list[UnifiedChange] = []
    for file_result in parse_batch.files:
        if file_result.status == "parsed":
            changes.extend(file_result.changes)
    return changes


def _normalize_incident_matches(matches: list[IncidentMatch]) -> list[IncidentMatch]:
    return [
        IncidentMatch.model_validate(match.model_dump())
        if isinstance(match, BaseModel)
        else IncidentMatch.model_validate(match)
        for match in matches
    ]


def _raw_files_for_parse_batch(
    files: list[tuple[str, bytes | None]],
    parse_batch: ParseBatchResult,
) -> dict[str, bytes | None]:
    parsed_names = {
        file_result.file_name
        for file_result in parse_batch.files
        if file_result.status == "parsed"
    }
    return {name: raw_content for name, raw_content in files if name in parsed_names}


def _topology_freshness_days(
    updated_at: str | None, *, now: datetime | None = None
) -> int | None:
    if not updated_at:
        return None
    try:
        parsed = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return max(((now or datetime.now(UTC)) - parsed).days, 0)


def _freshness_score(topology_freshness_days: int | None) -> float:
    if topology_freshness_days is None:
        return 0.0
    if topology_freshness_days <= STALE_AFTER_DAYS:
        return 1.0
    return max(0.0, 1.0 - ((topology_freshness_days - STALE_AFTER_DAYS) / 60))


def _incident_score(incident_index_size: int) -> float:
    return min(incident_index_size / 10, 1.0)


def _unique_texts(values: list[str]) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique.append(normalized)
    return unique


def _context_confidence_level(context_score: float) -> str:
    if context_score >= 0.85:
        return "high"
    if context_score >= 0.7:
        return "medium"
    return "low"


def _scope_label(
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
) -> str:
    project = f"project:{project_key or project_id or 'unscoped'}"
    if workspace_key is not None or workspace_id is not None:
        return f"{project}/workspace:{workspace_key or workspace_id}"
    return project


def _source_id(source_type: str, source_ref: str | None) -> str:
    cleaned_ref = str(source_ref or "unknown").strip() or "unknown"
    return f"{source_type}:{cleaned_ref}"


def _warning_conflicts(warnings: list[str] | None) -> list[str]:
    conflicts: list[str] = []
    for warning in warnings or []:
        warning_text = str(warning or "").strip()
        if not warning_text:
            continue
        lower_warning = warning_text.lower()
        if "conflict" in lower_warning:
            conflicts.append("topology_conflict")
        elif "drift" in lower_warning:
            conflicts.append("topology_drift")
    return _unique_texts(conflicts)


def _topology_warning_limitations(warnings: list[str] | None) -> list[str]:
    limitations: list[str] = []
    for warning in warnings or []:
        warning_text = str(warning or "").strip().lower()
        if not warning_text:
            continue
        if "kubernetes live-state context todo" in warning_text:
            limitations.append("kubernetes_live_state_context_todo")
        elif "kubernetes live-state import partially parsed" in warning_text:
            limitations.append("partial_kubernetes_live_state")
        elif (
            "kubernetes live-state import did not produce any supported resources"
            in warning_text
        ):
            limitations.append("empty_kubernetes_live_state")
        elif (
            "kubernetes live-state import did not produce any non-namespace resources"
            in warning_text
        ):
            limitations.append("namespace_only_kubernetes_live_state")
        elif "conflict" in warning_text:
            limitations.append("topology_conflict")
        elif "drift" in warning_text:
            limitations.append("topology_drift")
        else:
            limitations.append("topology_warning")
    return _unique_texts(limitations)


def _topology_context_source(
    *,
    topology_status: Any | None,
    topology_freshness_days: int | None,
    topology_warnings: list[str],
    topology_score: float,
    scope: str,
    now: datetime | None = None,
) -> ContextSourceMetadata:
    topology_payload = getattr(topology_status, "payload", None)
    import_metadata = {}
    if isinstance(topology_payload, dict):
        metadata = topology_payload.get("metadata")
        if isinstance(metadata, dict) and isinstance(metadata.get("import"), dict):
            import_metadata = metadata["import"]
    source_kind = str(import_metadata.get("source_type") or "topology").strip()
    source_ref = str(
        import_metadata.get("source_ref")
        or getattr(topology_status, "path", None)
        or "topology:missing"
    ).strip()
    freshness_status: ContextSourceFreshness
    observation_time = getattr(topology_status, "updated_at", None)
    old_topology = (
        topology_freshness_days is not None
        and topology_freshness_days > STALE_AFTER_DAYS
    )
    if source_kind == "aws":
        freshness_status = aws_topology_freshness(
            observation_time, import_metadata, now=now or datetime.now(UTC)
        )
        old_topology = freshness_status == "stale"
        if _warning_conflicts(topology_warnings) and freshness_status != "missing":
            freshness_status = "conflicting"
    elif topology_freshness_days is None:
        freshness_status = "missing"
    elif _warning_conflicts(topology_warnings):
        freshness_status = "conflicting"
    elif _has_kubernetes_live_state_degradation(topology_warnings):
        freshness_status = "incomplete"
    elif topology_freshness_days > STALE_AFTER_DAYS:
        freshness_status = "stale"
    else:
        freshness_status = "current"
    if source_kind == "aws" and freshness_status != "current":
        topology_score = min(topology_score, 0.5)
    limitations = _unique_texts(
        [
            *(["missing_topology"] if topology_freshness_days is None else []),
            *(["stale_topology"] if old_topology else []),
            *_topology_warning_limitations(topology_warnings),
        ]
    )
    return ContextSourceMetadata(
        source_id=_source_id(f"topology:{source_kind}", source_ref),
        source_type="topology",
        source_ref=source_ref,
        scope=scope,
        freshness_status=freshness_status,
        last_observed_at=observation_time,
        age_days=topology_freshness_days,
        confidence=topology_score,
        conflicts=_warning_conflicts(topology_warnings),
        limitations=limitations,
    )


def _incident_context_source(
    *,
    incident_index_snapshot: dict[str, Any],
    incident_index_size: int,
    scope: str,
) -> ContextSourceMetadata:
    version = str(
        incident_index_snapshot.get("incident_index_version") or "incidents:unknown"
    )
    last_indexed_at = incident_index_snapshot.get("incident_index_last_indexed_at")
    freshness_status = str(
        incident_index_snapshot.get("incident_index_freshness_status")
        or ("current" if incident_index_size else "empty")
    )
    limitations = [] if incident_index_size else ["empty_incident_index"]
    conflicts = [] if incident_index_size else ["missing_incident_history"]
    if incident_index_size and freshness_status == "stale":
        limitations.append("stale_incident_index")
    elif incident_index_size and freshness_status == "conflicting":
        limitations.append("incident_index_conflicting")
        conflicts.append("incident_index_conflicting")
    elif incident_index_size and freshness_status == "incomplete":
        limitations.append("incident_index_incomplete")
    elif incident_index_size and freshness_status not in {"current", "empty"}:
        limitations.append(f"incident_index_{freshness_status}")
    return ContextSourceMetadata(
        source_id=_source_id("incident:index", version),
        source_type="incident",
        source_ref=version,
        scope=scope,
        freshness_status=freshness_status,
        last_observed_at=last_indexed_at,
        age_days=_topology_freshness_days(last_indexed_at),
        confidence=round(
            _incident_context_confidence(incident_index_size, freshness_status), 2
        ),
        conflicts=conflicts,
        limitations=limitations,
    )


def _incident_context_confidence(
    incident_index_size: int,
    incident_freshness_status: str,
) -> float:
    score = _incident_score(incident_index_size)
    if incident_index_size and incident_freshness_status != "current":
        return min(score, 0.5)
    return score


def _ownership_context_sources(
    *,
    owner_signals: list[OwnerSignal],
    ownership_unmapped_subjects: list[str],
    scope: str,
    topology_source: ContextSourceMetadata | None,
    live_tag_conflicts: tuple[str, ...],
) -> list[ContextSourceMetadata]:
    sources: list[ContextSourceMetadata] = []
    grouped_signals: dict[tuple[str, str], list[OwnerSignal]] = {}
    for signal in owner_signals:
        source_kind = str(signal.source or "ownership").strip() or "ownership"
        source_ref = str(signal.source_ref or source_kind).strip() or source_kind
        grouped_signals.setdefault((source_kind, source_ref), []).append(signal)
    for (source_kind, source_ref), signals in grouped_signals.items():
        subjects = _unique_texts([signal.subject for signal in signals])
        owners = _unique_texts(
            owner for signal in signals for owner in list(signal.owners)
        )
        from_aws = source_kind == "aws_live_tags"
        uses_topology = from_aws or source_kind == "topology"
        freshness_status: ContextSourceFreshness = "current"
        confidence = 1.0 if owners else 0.5
        limitations = [] if owners else [f"ownership_source_has_no_owners:{source_ref}"]
        observed_at = None
        conflicts = []
        if uses_topology:
            freshness_status = (
                topology_source.freshness_status
                if topology_source
                else "not_applicable"
            )
            confidence = min(
                confidence, topology_source.confidence if topology_source else 0.0
            )
            if from_aws:
                if topology_source and topology_source.source_ref == source_ref:
                    observed_at = topology_source.last_observed_at
                if not observed_at:
                    freshness_status = "unknown"
                conflicts = list(live_tag_conflicts)
                if conflicts and freshness_status == "current":
                    freshness_status = "conflicting"
                if freshness_status != "current" or conflicts:
                    confidence = min(confidence, 0.5)
            if freshness_status not in {"current", "not_applicable"}:
                limitations.append(f"topology_ownership_source_{freshness_status}")
        sources.append(
            ContextSourceMetadata(
                source_id=_source_id(f"ownership:{source_kind}", source_ref),
                source_type="ownership",
                source_ref=source_ref,
                scope=scope,
                freshness_status=freshness_status,
                confidence=confidence,
                limitations=limitations,
                conflicts=conflicts,
                last_observed_at=observed_at,
            )
        )
        if not subjects:
            sources[-1].limitations.append("ownership_source_has_no_subjects")
    if ownership_unmapped_subjects:
        sources.append(
            ContextSourceMetadata(
                source_id="ownership:unmapped",
                source_type="ownership",
                source_ref="unmapped-subjects",
                scope=scope,
                freshness_status="incomplete",
                confidence=0.5 if sources else 0.0,
                limitations=list(ownership_unmapped_subjects),
            )
        )
    if not sources:
        sources.append(
            ContextSourceMetadata(
                source_id="ownership:none",
                source_type="ownership",
                source_ref="ownership-signals",
                scope=scope,
                freshness_status="not_applicable",
                confidence=0.0,
                limitations=["no_ownership_signals"],
            )
        )
    return sources


def _artifact_context_source_ref(file_name: str) -> tuple[str, list[str]]:
    source_ref = str(file_name or "").strip() or "unknown-file"
    limitations = [] if str(file_name or "").strip() else ["missing_artifact_name"]
    return source_ref, limitations


def _build_context_sources(
    *,
    parse_batch: ParseBatchResult,
    scope: str,
    topology_context_source: ContextSourceMetadata | None,
    incident_index_snapshot: dict[str, Any],
    incident_index_size: int,
    include_incident_context: bool,
    raw_parser_success_rate: float,
    evidence_success_rate: float,
    owner_signals: list[OwnerSignal],
    ownership_unmapped_subjects: list[str],
    live_tag_conflicts: tuple[str, ...],
) -> list[ContextSourceMetadata]:
    sources: list[ContextSourceMetadata] = []
    for file_result in parse_batch.files:
        artifact_source_ref, artifact_limitations = _artifact_context_source_ref(
            file_result.file_name
        )
        status = "current" if file_result.status == "parsed" else "incomplete"
        limitations: list[str] = list(artifact_limitations)
        if file_result.status != "parsed":
            limitations.append(f"{file_result.status}_artifact")
        if file_result.issue is not None:
            limitations.append("parser_issue")
        sources.append(
            ContextSourceMetadata(
                source_id=_source_id("artifact", artifact_source_ref),
                source_type="artifact",
                source_ref=artifact_source_ref,
                scope=scope,
                freshness_status=status,
                confidence=1.0 if file_result.status == "parsed" else 0.0,
                limitations=_unique_texts(limitations),
            )
        )
    if topology_context_source is not None:
        sources.append(topology_context_source)
    if include_incident_context:
        sources.append(
            _incident_context_source(
                incident_index_snapshot=incident_index_snapshot,
                incident_index_size=incident_index_size,
                scope=scope,
            )
        )
    parser_success_by_tool = _parser_success_by_tool(parse_batch)
    for tool_name, score in parser_success_by_tool.items():
        sources.append(
            ContextSourceMetadata(
                source_id=_source_id("parser", tool_name),
                source_type="parser",
                source_ref=tool_name,
                scope=scope,
                freshness_status="not_applicable" if score >= 1.0 else "incomplete",
                confidence=round(score, 2),
                limitations=[] if score >= 1.0 else ["partial_parser_coverage"],
            )
        )
    if not parser_success_by_tool:
        sources.append(
            ContextSourceMetadata(
                source_id="parser:none",
                source_type="parser",
                source_ref="submitted-artifacts",
                scope=scope,
                freshness_status="incomplete",
                confidence=round(raw_parser_success_rate, 2),
                limitations=["no_parser_results"],
            )
        )
    sources.append(
        ContextSourceMetadata(
            source_id="evidence:extractor",
            source_type="evidence",
            source_ref="analysis-evidence",
            scope=scope,
            freshness_status="not_applicable"
            if evidence_success_rate >= 1.0
            else "incomplete",
            confidence=round(evidence_success_rate, 2),
            limitations=[]
            if evidence_success_rate >= 1.0
            else ["partial_evidence_coverage"],
        )
    )
    sources.extend(
        _ownership_context_sources(
            owner_signals=owner_signals,
            ownership_unmapped_subjects=ownership_unmapped_subjects,
            scope=scope,
            topology_source=topology_context_source,
            live_tag_conflicts=live_tag_conflicts,
        )
    )
    return sources


def _context_source_for_evidence(
    evidence_item: EvidenceItem,
    context_sources: list[ContextSourceMetadata],
) -> ContextSourceMetadata | None:
    if evidence_item.context_source is not None:
        return evidence_item.context_source
    if evidence_item.source_type == "artifact":
        artifact = evidence_item.artifact.strip()
        source_ref = evidence_item.source_ref.strip()
        for source in context_sources:
            if source.source_type != "artifact":
                continue
            if artifact and source.source_ref == artifact:
                return source
            if source.source_ref and _source_ref_matches(
                source_ref, f"artifact://{source.source_ref}"
            ):
                return source
    type_matches = [
        source
        for source in context_sources
        if source.source_type == evidence_item.source_type
    ]
    if evidence_item.source_ref:
        for source in type_matches:
            if source.source_ref and _source_ref_matches(
                evidence_item.source_ref, source.source_ref
            ):
                return source
    return None


def _source_ref_matches(candidate_ref: str, source_ref: str) -> bool:
    if candidate_ref == source_ref:
        return True
    if not candidate_ref.startswith(source_ref):
        return False
    suffix = candidate_ref[len(source_ref) :]
    return suffix == "" or suffix[0] in {"#", "?"}


def _evidence_items_with_context_sources(
    evidence_items: list[EvidenceItem],
    context_sources: list[ContextSourceMetadata],
) -> list[EvidenceItem]:
    if not context_sources:
        return evidence_items
    enriched: list[EvidenceItem] = []
    for evidence_item in evidence_items:
        matched = _context_source_for_evidence(evidence_item, context_sources)
        if matched is None:
            enriched.append(evidence_item)
        else:
            enriched.append(
                evidence_item.model_copy(update={"context_source": matched})
            )
    return enriched


def _context_todos(
    *,
    evidence_success_rate: float,
    topology_freshness_days: int | None,
    topology_is_stale: bool,
    topology_warnings: list[str] | None = None,
    incident_index_size: int,
    parser_success_rate: float,
    incident_freshness_status: str = "unknown",
    include_topology_context: bool = True,
    include_incident_context: bool = True,
) -> list[str]:
    todos: list[str] = []
    if include_topology_context:
        if topology_freshness_days is None:
            todos.append(
                "Import or refresh topology context for this project/workspace."
            )
        elif topology_is_stale:
            todos.append("Refresh stale topology context for this project/workspace.")
        if _has_kubernetes_live_state_todo(topology_warnings):
            todos.append(
                "Resolve Kubernetes live-state context TODOs before relying on topology context."
            )
    if include_incident_context and incident_index_size == 0:
        todos.append("Import relevant incident history for this project/workspace.")
    elif include_incident_context and incident_freshness_status == "stale":
        todos.append("Refresh stale incident history for this project/workspace.")
    elif include_incident_context and incident_freshness_status != "current":
        todos.append(
            f"Resolve incident history freshness: {incident_freshness_status}."
        )
    if parser_success_rate < 1.0:
        todos.append("Review parser errors and resubmit supported artifacts.")
    if evidence_success_rate < 1.0:
        todos.append("Review evidence extraction gaps for supported artifacts.")
    return todos


def _context_uncertainty(
    *,
    context_score: float,
    evidence_success_rate: float,
    topology_freshness_days: int | None,
    topology_is_stale: bool,
    topology_warnings: list[str] | None = None,
    incident_index_size: int,
    parser_success_rate: float,
    incident_freshness_status: str = "unknown",
    ownership_unmapped_subjects: list[str] | tuple[str, ...] = (),
    include_topology_context: bool = True,
    include_incident_context: bool = True,
) -> str | None:
    weak_signals: list[str] = []
    if include_topology_context:
        if topology_freshness_days is None:
            weak_signals.append("topology context is unavailable")
        elif topology_is_stale:
            weak_signals.append("topology context is stale")
        if _has_kubernetes_live_state_todo(topology_warnings):
            weak_signals.append("Kubernetes live-state context has unresolved TODOs")
        elif _has_kubernetes_live_state_degradation(topology_warnings):
            weak_signals.append("Kubernetes live-state context is degraded")
    if include_incident_context and incident_index_size == 0:
        weak_signals.append("incident history is unavailable")
    elif include_incident_context and incident_freshness_status == "stale":
        weak_signals.append("incident history is stale")
    elif include_incident_context and incident_freshness_status != "current":
        weak_signals.append(
            f"incident history freshness is {incident_freshness_status}"
        )
    if parser_success_rate < 1.0:
        weak_signals.append("parser coverage is partial")
    if evidence_success_rate < 1.0:
        weak_signals.append("evidence coverage is partial")
    if ownership_unmapped_subjects:
        weak_signals.append("ownership mapping is incomplete")
    if context_score < 0.7:
        message = (
            "Insufficient context: missing parser coverage, evidence coverage, "
            "ownership mapping, or enabled project context prevents a confident low-risk verdict."
        )
        if weak_signals:
            message += " Weak signals: " + "; ".join(weak_signals) + "."
        return message
    if not weak_signals:
        return None
    return "Uncertainty: " + "; ".join(weak_signals) + "."


def _has_kubernetes_live_state_todo(warnings: list[str] | None) -> bool:
    return any(
        "kubernetes live-state context todo" in str(warning).lower()
        for warning in warnings or []
    )


def _has_kubernetes_live_state_degradation(warnings: list[str] | None) -> bool:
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


def _topology_has_source(payload: object, source_type: str) -> bool:
    if not isinstance(payload, dict):
        return False
    metadata = payload.get("metadata", {})
    if not isinstance(metadata, dict):
        return False
    import_metadata = metadata.get("import", {})
    if not isinstance(import_metadata, dict):
        return False
    return str(import_metadata.get("source_type") or "").strip() == source_type


def _has_usable_topology_payload(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    services = payload.get("services", [])
    if not isinstance(services, list):
        return False
    for service in services:
        if not isinstance(service, dict):
            continue
        service_id = str(service.get("id") or "").strip()
        resource_keys = service.get("resource_keys", [])
        resource_key_texts = (
            [
                str(resource_key).strip()
                for resource_key in resource_keys
                if str(resource_key).strip()
            ]
            if isinstance(resource_keys, list)
            else []
        )
        if service_id and not service_id.startswith("Namespace/"):
            return True
        if any(
            resource_key and not resource_key.startswith("Namespace/")
            for resource_key in resource_key_texts
        ):
            return True
    return False


def _evidence_success_rate(
    changes: list[UnifiedChange], evidence_items: list[EvidenceItem]
) -> float:
    material_change_ids = {
        change.change_id
        for change in changes
        if change.change_id and not is_non_mutating_action(change.action)
    }
    if not material_change_ids:
        return 1.0
    covered_change_ids = {
        change_id
        for item in evidence_items
        for change_id in item.related_change_ids
        if change_id in material_change_ids
    }
    return len(covered_change_ids) / len(material_change_ids)


def _parser_success_by_tool(parse_batch: ParseBatchResult) -> dict[str, float]:
    tool_totals: dict[str, int] = {}
    tool_successes: dict[str, int] = {}
    for file_result in parse_batch.files:
        tool_name = file_result.tool.strip() or "unknown"
        tool_totals[tool_name] = tool_totals.get(tool_name, 0) + 1
        if file_result.status == "parsed":
            tool_successes[tool_name] = tool_successes.get(tool_name, 0) + 1
    return {
        tool_name: round(tool_successes.get(tool_name, 0) / total, 2)
        for tool_name, total in sorted(tool_totals.items())
        if total > 0
    }


def _build_context_completeness(
    parse_batch: ParseBatchResult,
    *,
    evidence_items: list[EvidenceItem] | None = None,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
    include_topology_context: bool = True,
    include_incident_context: bool = True,
    topology: dict | None = None,
    topology_status: TopologyStatus | None = None,
    codeowners_sources: tuple[CodeownersSource, ...] = (),
    raw_files: dict[str, bytes | None] | None = None,
    sensitive_values: tuple[str, ...] = (),
    now: datetime | None = None,
) -> ContextCompleteness:
    topology_last_imported_at = None
    topology_warnings: list[str] = []
    topology_payload_is_usable = False
    topology_payload_is_kubernetes = False
    topology_score: float | None = None
    if include_topology_context and topology_status is None:
        # Standalone context callers may supply a prior topology payload. AWS
        # ownership must compare against the authorized observation used here.
        requested_aws = _topology_has_source(topology, "aws")
        topology_status = get_topology_status(
            project_id=project_id,
            project_key=project_key,
            workspace_id=workspace_id,
            workspace_key=workspace_key,
            _analysis_changes=_collect_changes(parse_batch) if requested_aws else None,
        )
        if requested_aws:
            topology = topology_status.payload
    if topology_status is not None:
        topology_payload = getattr(topology_status, "payload", None)
        topology_last_imported_at = topology_status.updated_at
        topology_warnings = list(getattr(topology_status, "warnings", []) or [])
        topology_payload_is_usable = _has_usable_topology_payload(topology_payload)
        topology_payload_is_kubernetes = _topology_has_source(
            topology_payload, "kubernetes"
        )
        topology_drift = getattr(topology_status, "drift", None)
        topology_drift_warnings = list(getattr(topology_drift, "warnings", []) or [])
        if getattr(
            topology_drift, "status", None
        ) == "unavailable" and _has_kubernetes_live_state_degradation(
            topology_drift_warnings
        ):
            topology_warnings = _unique_texts(
                topology_warnings + topology_drift_warnings
            )
    comparison_now = now or datetime.now(UTC)
    topology_freshness_days = _topology_freshness_days(
        topology_last_imported_at, now=comparison_now
    )
    if not include_incident_context or (project_id is None and project_key is None):
        incident_index_size = 0
        incident_index_snapshot = {
            "incident_index_version": "incidents:unscoped",
            "incident_index_last_indexed_at": None,
            "incident_index_freshness_status": "empty",
        }
    else:
        try:
            incident_index_snapshot = get_incident_index_snapshot(
                project_id=project_id,
                project_key=project_key,
                workspace_id=workspace_id,
                workspace_key=workspace_key,
            )
        except Exception:
            incident_index_snapshot = {
                "incident_index_size": 0,
                "incident_index_version": "incidents:unknown",
                "incident_index_last_indexed_at": None,
                "incident_index_freshness_status": "stale",
            }
        incident_index_size = int(
            incident_index_snapshot.get("incident_index_size") or 0
        )
    incident_freshness_status = str(
        incident_index_snapshot.get("incident_index_freshness_status")
        or ("current" if incident_index_size else "empty")
    )
    raw_parser_success_rate = parse_batch.parsed_count / max(len(parse_batch.files), 1)
    parser_success_rate = round(raw_parser_success_rate, 2)
    evidence_success_rate = _evidence_success_rate(
        _collect_changes(parse_batch), list(evidence_items or [])
    )
    weighted_scores = [
        (raw_parser_success_rate, 0.35),
        (evidence_success_rate, 0.20),
    ]
    scope = _scope_label(
        project_id=project_id,
        project_key=project_key,
        workspace_id=workspace_id,
        workspace_key=workspace_key,
    )
    topology_context_source = None
    if include_topology_context:
        topology_score = _freshness_score(topology_freshness_days)
        if topology_payload_is_kubernetes and not topology_payload_is_usable:
            topology_score = 0.0
        if _has_kubernetes_live_state_degradation(topology_warnings):
            topology_score = (
                0.0 if not topology_payload_is_usable else min(topology_score, 0.5)
            )
        topology_context_source = _topology_context_source(
            topology_status=topology_status,
            topology_freshness_days=topology_freshness_days,
            topology_warnings=topology_warnings,
            topology_score=topology_score,
            scope=scope,
            now=comparison_now,
        )
        # Use the same confidence for aggregation and display. Keep the
        # unrounded value for the aggregate, as with the other weighted inputs.
        weighted_scores.append((topology_context_source.confidence, 0.25))
        topology_context_source.confidence = round(
            topology_context_source.confidence, 2
        )
    if include_incident_context:
        weighted_scores.append(
            (
                _incident_context_confidence(
                    incident_index_size, incident_freshness_status
                ),
                0.20,
            )
        )
    total_weight = sum(weight for _, weight in weighted_scores) or 1.0
    raw_context_score = min(
        1.0,
        sum(score * weight for score, weight in weighted_scores) / total_weight,
    )
    ownership_topology = topology if include_topology_context else None
    ownership_context = build_ownership_context(
        parse_batch,
        topology=ownership_topology,
        codeowners_sources=codeowners_sources,
        raw_files=raw_files,
        sensitive_values=sensitive_values,
    )
    context_score = round(raw_context_score, 2)
    topology_is_stale = (
        topology_context_source is not None
        and "stale_topology" in topology_context_source.limitations
    )
    context_todos = _context_todos(
        evidence_success_rate=evidence_success_rate,
        topology_freshness_days=topology_freshness_days,
        topology_is_stale=topology_is_stale,
        topology_warnings=topology_warnings,
        incident_index_size=incident_index_size,
        incident_freshness_status=incident_freshness_status,
        parser_success_rate=raw_parser_success_rate,
        include_topology_context=include_topology_context,
        include_incident_context=include_incident_context,
    )
    context_todos = _unique_texts(context_todos + list(ownership_context.context_todos))
    context_sources = _build_context_sources(
        parse_batch=parse_batch,
        scope=scope,
        topology_context_source=topology_context_source,
        incident_index_snapshot=incident_index_snapshot,
        incident_index_size=incident_index_size,
        include_incident_context=include_incident_context,
        raw_parser_success_rate=raw_parser_success_rate,
        evidence_success_rate=evidence_success_rate,
        owner_signals=list(ownership_context.owner_signals),
        ownership_unmapped_subjects=list(ownership_context.unmapped_subjects),
        live_tag_conflicts=ownership_context.live_tag_conflicts,
    )
    return ContextCompleteness(
        topology_freshness_days=topology_freshness_days,
        topology_last_imported_at=topology_last_imported_at,
        incident_index_size=incident_index_size,
        incident_index_version=str(
            incident_index_snapshot.get("incident_index_version") or "incidents:empty"
        ),
        incident_index_last_indexed_at=incident_index_snapshot.get(
            "incident_index_last_indexed_at"
        ),
        incident_index_freshness_status=incident_freshness_status,
        parser_success_rate=parser_success_rate,
        evidence_success_rate=round(evidence_success_rate, 2),
        parser_success_by_tool=_parser_success_by_tool(parse_batch),
        context_score=context_score,
        confidence_level=_context_confidence_level(raw_context_score),
        uncertainty=_context_uncertainty(
            context_score=raw_context_score,
            evidence_success_rate=evidence_success_rate,
            topology_freshness_days=topology_freshness_days,
            topology_is_stale=topology_is_stale,
            topology_warnings=topology_warnings,
            incident_index_size=incident_index_size,
            incident_freshness_status=incident_freshness_status,
            parser_success_rate=raw_parser_success_rate,
            ownership_unmapped_subjects=ownership_context.unmapped_subjects,
            include_topology_context=include_topology_context,
            include_incident_context=include_incident_context,
        ),
        context_todos=context_todos,
        insufficient_context=raw_context_score < 0.7,
        owner_signals=list(ownership_context.owner_signals),
        escalation_hints=list(ownership_context.escalation_hints),
        ownership_unmapped_subjects=list(ownership_context.unmapped_subjects),
        context_sources=context_sources,
    )


def build_context_completeness(
    parse_batch: ParseBatchResult,
    *,
    evidence_items: list[EvidenceItem] | None = None,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
    include_topology_context: bool = True,
    include_incident_context: bool = True,
    topology: dict | None = None,
    codeowners_sources: tuple[CodeownersSource, ...] = (),
    raw_files: dict[str, bytes | None] | None = None,
    sensitive_values: tuple[str, ...] = (),
) -> ContextCompleteness:
    """Build the shared context-completeness signal for analysis callers."""

    return _build_context_completeness(
        parse_batch,
        evidence_items=evidence_items,
        project_id=project_id,
        project_key=project_key,
        workspace_id=workspace_id,
        workspace_key=workspace_key,
        include_topology_context=include_topology_context,
        include_incident_context=include_incident_context,
        topology=topology,
        codeowners_sources=codeowners_sources,
        raw_files=raw_files,
        sensitive_values=sensitive_values,
    )


def _skipped_narrative(reason: str, assessment: RiskAssessment) -> NarrativeResult:
    return NarrativeResult(
        available=False,
        opening_sentence="",
        explanation="",
        guidance=[],
        degraded=True,
        warnings=list(assessment.warnings) + [reason],
        failure_notice=reason,
        source="fallback",
    )


def _interaction_confidence_prompt_payload(
    assessment: RiskAssessment, *, sensitive_values: tuple[str, ...] = ()
) -> str:
    payload = {
        "instructions": {
            "format": "Return JSON with key 'confidences' containing objects with keys 'key' and 'confidence'.",
            "constraints": [
                "Only use interaction keys present in the payload.",
                "Confidence must be a number between 0 and 1.",
                "Do not invent extra interactions.",
            ],
        },
        "interactions": [
            {
                "key": interaction.key,
                "summary": interaction.summary,
                "contributing_files": interaction.contributing_files,
                "contributing_resources": interaction.contributing_resources,
            }
            for interaction in assessment.interaction_risks
        ],
        "top_risk": assessment.top_risk,
        "contributors": [
            {
                "resource_id": contributor.resource_id,
                "severity": contributor.severity,
                "reasoning": contributor.reasoning,
            }
            for contributor in assessment.contributors[:5]
        ],
    }
    return build_untrusted_json_payload(
        redact_value(payload, sensitive_values=sensitive_values)
    )


def _interaction_confidence_overrides(
    assessment: RiskAssessment,
    *,
    completion_client=None,
    sensitive_values: tuple[str, ...] = (),
) -> dict[str, float]:
    if assessment.source != "heuristic+llm" or not assessment.interaction_risks:
        return {}

    runtime = resolve_provider_runtime()
    try:
        raw_response = generate_completion_with_settings(
            [
                {
                    "role": "system",
                    "content": (
                        "You assign confidence scores to inferred deployment findings. "
                        f"{UNTRUSTED_DATA_SYSTEM_INSTRUCTION} "
                        "Return only JSON with key 'confidences'."
                    ),
                },
                {
                    "role": "user",
                    "content": _interaction_confidence_prompt_payload(
                        assessment, sensitive_values=sensitive_values
                    ),
                },
            ],
            provider=runtime["provider"],
            model=runtime["model"],
            api_base=runtime["api_base"],
            api_key=runtime["api_key"],
            local_mode=runtime["local_mode"],
            completion_client=completion_client,
        )
        payload = json.loads(raw_response)
    except Exception as exc:  # noqa: BLE001
        if str(exc) == SENSITIVE_RESPONSE_NOTICE:
            notice = f"Interaction confidence: {SENSITIVE_RESPONSE_NOTICE}"
            assessment.warnings = list(dict.fromkeys([*assessment.warnings, notice]))
        return {}

    overrides: dict[str, float] = {}
    allowed_keys = {interaction.key for interaction in assessment.interaction_risks}
    for item in payload.get("confidences", []):
        if not isinstance(item, dict):
            continue
        key = str(item.get("key", "")).strip()
        confidence = item.get("confidence")
        if key not in allowed_keys or not isinstance(confidence, (int, float)):
            continue
        overrides[key] = max(0.0, min(1.0, round(float(confidence), 2)))
    return overrides


def build_advisory_summary(
    assessment: RiskAssessment, narrative: NarrativeResult
) -> AdvisorySummary:
    uncertainty_flags: list[str] = []
    context_uncertainty = bool(assessment.context_completeness.uncertainty)
    context_todos = bool(assessment.context_completeness.context_todos)
    if assessment.partial_context:
        uncertainty_flags.append("partial_context")
    if assessment.context_completeness.context_score < 0.7:
        uncertainty_flags.append("low_context_completeness")
    if assessment.context_completeness.insufficient_context:
        uncertainty_flags.append("insufficient_context")
    if context_uncertainty:
        uncertainty_flags.append("context_uncertainty")
    if context_todos:
        uncertainty_flags.append("context_todos")
    if assessment.warnings:
        uncertainty_flags.append("assessment_warnings")
    if narrative.degraded:
        uncertainty_flags.append("narrative_degraded")
    if narrative.warnings:
        uncertainty_flags.append("narrative_warnings")

    return AdvisorySummary(
        advisory_only=True,
        should_block=False,
        requires_attention=(
            assessment.recommendation != "go"
            or assessment.partial_context
            or assessment.context_completeness.context_score < 0.7
            or assessment.context_completeness.insufficient_context
            or context_uncertainty
            or context_todos
            or bool(assessment.warnings)
            or narrative.degraded
        ),
        severity=assessment.severity,
        recommendation=assessment.recommendation,
        top_risk=assessment.top_risk,
        partial_context=assessment.partial_context,
        narrative_degraded=narrative.degraded,
        uncertainty_flags=uncertainty_flags,
    )


def _shorten(text: str, limit: int) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: max(limit - 1, 0)].rstrip() + "…"


def _report_link(report_id: int | None) -> str | None:
    return build_share_report_link(report_id)


def _truthy_bool_signal(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, int | float):
        if not math.isfinite(float(value)):
            return False
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on"}:
            return True
        if normalized in {"false", "0", "no", "n", "off", ""}:
            return False
    return False


def _mapping_or_empty(value: object) -> dict:
    return dict(value) if isinstance(value, dict) else {}


def _manifest_item_has_partial_context_signal(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    if _truthy_bool_signal(item.get("partial")):
        return True
    status = str(item.get("status") or "").strip().lower()
    if status in {"failed", "excluded", "sensitive"}:
        return True
    parse_status = str(item.get("parse_status") or "").strip().lower()
    return bool(parse_status and parse_status != "parsed")


def _has_partial_context_signal(report: dict) -> bool:
    if _truthy_bool_signal(report.get("partial_context")):
        return True
    advisory = report.get("advisory")
    if isinstance(advisory, dict) and _truthy_bool_signal(
        advisory.get("partial_context")
    ):
        return True
    manifest = report.get("submission_manifest")
    if isinstance(manifest, dict):
        if _truthy_bool_signal(manifest.get("partial_analysis")):
            return True
        for item in manifest.get("items") or []:
            if _manifest_item_has_partial_context_signal(item):
                return True
    for item in report.get("submission_manifest_fallback") or []:
        if _manifest_item_has_partial_context_signal(item):
            return True
    context = _mapping_or_empty(report.get("context_completeness"))
    if _truthy_bool_signal(context.get("partial_context")):
        return True
    if _truthy_bool_signal(context.get("insufficient_context")):
        return True
    if str(context.get("uncertainty") or "").strip():
        return True
    if _context_todo_items(context.get("context_todos")):
        return True
    try:
        if float(context.get("parser_success_rate", 1.0)) < 1.0:
            return True
    except (TypeError, ValueError):
        pass
    warnings = [str(warning).lower() for warning in (report.get("warnings") or [])]
    return any(
        "partial context" in warning or "failed to parse" in warning
        for warning in warnings
    )


def _has_context_attention_signal(report: dict) -> bool:
    if _has_partial_context_signal(report):
        return True
    context = _mapping_or_empty(report.get("context_completeness"))
    try:
        return float(context.get("evidence_success_rate", 1.0)) < 1.0
    except (TypeError, ValueError):
        return False


def _advisory_requires_attention_signal(report: dict) -> bool | None:
    advisory = report.get("advisory")
    if not isinstance(advisory, dict) or "requires_attention" not in advisory:
        return None
    return _truthy_bool_signal(advisory.get("requires_attention"))


def _warning_requires_attention_signal(warning: object) -> bool:
    normalized = str(warning or "").strip().lower()
    return bool(normalized and not normalized.startswith("narrative"))


def _has_warning_attention_signal(report: dict) -> bool:
    return any(
        _warning_requires_attention_signal(warning)
        for warning in (report.get("warnings") or [])
    )


def _context_summary_from_report(report: dict) -> ShareSummaryContext:
    context = _mapping_or_empty(report.get("context_completeness"))
    context_summary = _context_summary(context)
    if (
        not _has_partial_context_signal(report)
        or context_summary.label == "LIMITED CONTEXT"
    ):
        return context_summary
    uncertainty = str(context.get("uncertainty") or "").strip()
    return ShareSummaryContext(
        score=context_summary.score,
        label="LIMITED CONTEXT",
        summary=(
            f"LIMITED CONTEXT ({context_summary.score:.2f}) - "
            + (uncertainty or "one or more submitted artifacts were not analyzed.")
        ),
    )


def _finding_severity_rank(severity: str) -> int:
    return {"critical": 4, "high": 3, "medium": 2, "low": 1}.get(severity, 0)


def _finding_evidence_count(
    finding: dict, evidence_items: list[dict[str, object]]
) -> int:
    count = len(_finding_evidence_items(finding, evidence_items))
    if count:
        return count
    return len(finding.get("evidence_refs") or [])


def _finding_evidence_items(
    finding: dict, evidence_items: list[dict[str, object]]
) -> list[dict[str, object]]:
    finding_id = str(finding.get("finding_id") or "").strip()
    matched = (
        [
            item
            for item in evidence_items
            if str(item.get("finding_id") or "").strip() == finding_id
        ]
        if finding_id
        else []
    )
    refs = {str(ref) for ref in finding.get("evidence_refs") or []}
    ref_items = [
        item for item in evidence_items if str(item.get("evidence_id") or "") in refs
    ]
    merged: list[dict[str, object]] = []
    seen: set[tuple[str, str | int]] = set()
    for item in [*matched, *ref_items]:
        evidence_id = str(item.get("evidence_id") or "").strip()
        identity: tuple[str, str | int] = (
            ("evidence_id", evidence_id) if evidence_id else ("object", id(item))
        )
        if identity in seen:
            continue
        seen.add(identity)
        merged.append(item)
    return merged


def _is_external_scanner_evidence(item: dict[str, object]) -> bool:
    return any(
        str(item.get(key) or "") == "external_scanner"
        for key in ("source_kind", "source_type")
    )


_NON_DEPLOYWHISPER_EVIDENCE_SOURCES = frozenset({"external_scanner", "user_context"})


def _is_deploywhisper_evidence(item: dict[str, object]) -> bool:
    if _is_external_scanner_evidence(item):
        return False
    sources = {
        str(item.get(key) or "")
        for key in ("source_kind", "source_type")
        if str(item.get(key) or "")
    }
    return not (sources & _NON_DEPLOYWHISPER_EVIDENCE_SOURCES)


def _finding_evidence_label(
    finding: dict, evidence_items: list[dict[str, object]]
) -> str | None:
    linked_evidence_items = _finding_evidence_items(finding, evidence_items)
    has_external_scanner = any(
        _is_external_scanner_evidence(item) for item in linked_evidence_items
    )
    has_deploywhisper_evidence = any(
        _is_deploywhisper_evidence(item) for item in linked_evidence_items
    )
    if has_external_scanner and has_deploywhisper_evidence:
        return "Includes external context"
    if has_external_scanner:
        return "External evidence"
    persisted_label = str(finding.get("evidence_label") or "").strip()
    if persisted_label in {"External evidence", "Includes external context"}:
        return persisted_label
    if str(finding.get("evidence_classification") or "") == "external":
        return "External evidence"
    return None


def _mapping_items(value: object) -> list[dict]:
    if not isinstance(value, list | tuple):
        return []
    return [item for item in value if isinstance(item, dict)]


def _share_finding_confidence(value: object) -> float:
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(confidence):
        return 0.0
    return max(0.0, min(confidence, 1.0))


def _context_number(
    context: dict,
    key: str,
    *,
    missing_default: float,
    invalid_default: float = 0.0,
) -> float:
    if key not in context:
        return missing_default
    try:
        value = float(context.get(key))
    except (TypeError, ValueError):
        return invalid_default
    if not math.isfinite(value):
        return invalid_default
    return max(0.0, min(value, 1.0))


def _context_todo_items(value: object) -> list[str]:
    if not isinstance(value, list | tuple):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _context_summary(context: dict) -> ShareSummaryContext:
    score = round(_context_number(context, "context_score", missing_default=1.0), 2)
    partial_context = (
        _context_number(context, "parser_success_rate", missing_default=1.0) < 1.0
    )
    partial_evidence = (
        _context_number(context, "evidence_success_rate", missing_default=1.0) < 1.0
    )
    insufficient_context = _truthy_bool_signal(context.get("insufficient_context"))
    uncertainty = str(context.get("uncertainty") or "").strip()
    context_todos = bool(_context_todo_items(context.get("context_todos")))
    label = (
        "LIMITED CONTEXT"
        if (
            score < 0.7
            or partial_context
            or partial_evidence
            or insufficient_context
            or uncertainty
            or context_todos
        )
        else "STRONG CONTEXT"
    )
    if uncertainty:
        summary = f"{label} ({score:.2f}) - {uncertainty}"
    else:
        summary = f"{label} ({score:.2f})" + (
            " - one or more artifacts failed to parse cleanly."
            if partial_context
            else (
                " - evidence coverage is partial."
                if partial_evidence
                else (
                    " - supporting topology or incident history may be stale."
                    if score < 0.7 or insufficient_context
                    else " - supporting topology, evidence, parser, and incident context look healthy."
                )
            )
        )
    return ShareSummaryContext(score=score, label=label, summary=summary)


def _blast_radius_summary(report: dict) -> str:
    blast_radius = dict(report.get("blast_radius") or {})
    affected = list(blast_radius.get("affected") or [])
    affected_labels = ", ".join(
        _shorten(str(node.get("label", "")), 32) for node in affected[:3]
    )
    if not affected_labels:
        affected_labels = "No mapped downstream services"
    if len(affected) > 3:
        affected_labels += ", …"
    summary = (
        f"{int(blast_radius.get('direct_count', 0))} direct / "
        f"{int(blast_radius.get('transitive_count', 0))} transitive"
        f" ({affected_labels})"
    )
    warning = blast_radius.get("warning")
    if warning:
        summary += f" Warning: {_shorten(str(warning), 80)}"
    return summary


def _rollback_summary(report: dict) -> str:
    rollback_plan = dict(report.get("rollback_plan") or {})
    steps = list(rollback_plan.get("steps") or [])
    first_step_title = (
        _shorten(str(steps[0].get("title", "No rollback steps available")), 64)
        if steps
        else "No rollback steps available"
    )
    summary = (
        f"{int(rollback_plan.get('complexity_score', 1))}/5 "
        f"{str(rollback_plan.get('complexity', 'low')).upper()} · "
        f"First step: {first_step_title}"
    )
    warning = rollback_plan.get("warning")
    if warning:
        summary += f" Warning: {_shorten(str(warning), 72)}"
    return summary


def _share_findings(report: dict) -> list[ShareSummaryFinding]:
    evidence_items = _mapping_items(report.get("evidence_items"))
    findings = _mapping_items(report.get("findings"))
    sorted_findings = sorted(
        findings,
        key=lambda item: (
            -_finding_severity_rank(str(item.get("severity", ""))),
            -_share_finding_confidence(item.get("confidence")),
            str(item.get("title", "")),
        ),
    )
    selected_findings = list(sorted_findings[:_SHARE_SUMMARY_BASE_FINDING_LIMIT])
    selected_ids = {
        str(finding.get("finding_id") or id(finding)) for finding in selected_findings
    }
    external_context_extra_count = 0
    extra_candidates = sorted_findings[_SHARE_SUMMARY_BASE_FINDING_LIMIT:]
    for preferred_label in ("External evidence", None):
        for finding in extra_candidates:
            if (
                external_context_extra_count
                >= _SHARE_SUMMARY_EXTERNAL_CONTEXT_EXTRA_LIMIT
            ):
                break
            finding_id = str(finding.get("finding_id") or id(finding))
            if finding_id in selected_ids:
                continue
            evidence_label = _finding_evidence_label(finding, evidence_items)
            if not evidence_label:
                continue
            if preferred_label is not None and evidence_label != preferred_label:
                continue
            selected_findings.append(finding)
            selected_ids.add(finding_id)
            external_context_extra_count += 1
    return [
        ShareSummaryFinding(
            title=_shorten(str(finding.get("title", "")), 72),
            severity=str(finding.get("severity", "medium")),
            evidence_count=_finding_evidence_count(finding, evidence_items),
            confidence=round(_share_finding_confidence(finding.get("confidence")), 2),
            evidence_label=_finding_evidence_label(finding, evidence_items),
        )
        for finding in selected_findings
    ]


def _external_scanner_evidence_count(report: dict) -> int:
    evidence_items = _mapping_items(report.get("evidence_items"))
    row_count = sum(1 for item in evidence_items if _is_external_scanner_evidence(item))
    visible_deploywhisper_count = len(evidence_items) - row_count
    total_count = _share_summary_evidence_count(report)
    existing_count = _existing_share_summary_int(report, "external_evidence_count")
    candidate_count = max(row_count, existing_count or 0)
    max_external_count = max(row_count, total_count - visible_deploywhisper_count)
    return min(candidate_count, max_external_count)


def _share_summary_evidence_count(report: dict) -> int:
    row_count = len(_mapping_items(report.get("evidence_items")))
    existing_count = _existing_share_summary_int(report, "evidence_count")
    return max(row_count, existing_count or 0)


def _existing_share_summary_int(report: dict, key: str) -> int | None:
    json_payload = _existing_share_summary_json_payload(report)
    if json_payload is None:
        return None
    value = json_payload.get(key)
    try:
        count = int(value)
    except (TypeError, ValueError):
        return None
    return max(0, count)


def _existing_share_summary_json_payload(report: dict) -> dict | None:
    share_summary = report.get("share_summary")
    if isinstance(share_summary, BaseModel):
        share_summary = share_summary.model_dump()
    if not isinstance(share_summary, dict):
        return None
    json_payload = share_summary.get("json_payload")
    if isinstance(json_payload, BaseModel):
        json_payload = json_payload.model_dump()
    if not isinstance(json_payload, dict):
        return None
    return json_payload


def _external_scanner_evidence_summary(count: int) -> str | None:
    if count <= 0:
        return None
    noun = "item is" if count == 1 else "items are"
    return (
        f"{count} external scanner evidence {noun} included as context, "
        "not DeployWhisper severity proof."
    )


def _evidence_context_source(item: dict[str, object]) -> dict[str, object]:
    context_source = item.get("context_source")
    return context_source if isinstance(context_source, dict) else {}


def _evidence_freshness(item: dict[str, object]) -> str:
    context_source = _evidence_context_source(item)
    freshness = str(context_source.get("freshness_status") or "").strip().lower()
    return freshness or "unknown"


def _evidence_severity_signal(item: dict[str, object]) -> str:
    for key in ("severity_hint", "severity", "level"):
        value = str(item.get(key) or "").strip().lower()
        if value:
            return value
    return "unknown"


def _evidence_source_detail(item: dict[str, object]) -> str:
    for key in ("source_ref", "evidence_id", "artifact", "location"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return "unknown source"


def _scanner_identity_detail(item: dict[str, object], index: int) -> str:
    evidence_id = str(item.get("evidence_id") or "").strip()
    if evidence_id:
        return evidence_id
    artifact = str(item.get("artifact") or "").strip()
    location = str(item.get("location") or "").strip()
    if artifact or location:
        return f"{artifact}:{location}"
    source_ref = str(item.get("source_ref") or "").strip()
    if source_ref:
        return f"{source_ref}#{index}"
    return f"scanner-evidence-{index}"


def _context_conflict_signals(item: dict[str, object]) -> list[str]:
    context_source = _evidence_context_source(item)
    signals: list[str] = []
    for field_name in ("conflicts", "limitations"):
        values = context_source.get(field_name)
        if values is None:
            continue
        if not isinstance(values, list | tuple):
            values = [values]
        signals.extend(str(value).strip() for value in values if str(value).strip())
    return signals


_CONFLICTING_FRESHNESS_STATUSES = frozenset(
    {"conflicting", "stale", "incomplete", "missing"}
)
_COMPACT_SCANNER_CONFLICT_LIMIT = 1
_PLAIN_SCANNER_CONFLICT_LIMIT = 3
_MARKDOWN_ESCAPE_CHARS = frozenset("\\`*_{}[]()#+!|")


def _clean_inline_text(value: object) -> str:
    return " ".join(str(value or "").split())


def _markdown_escape_inline(value: object) -> str:
    escaped = html.escape(_clean_inline_text(value), quote=False)
    return "".join(
        f"\\{char}" if char in _MARKDOWN_ESCAPE_CHARS else char for char in escaped
    )


def _scanner_conflict_source_summary(
    *,
    scanner_conflicts: list[str],
    deterministic_conflicts: list[str],
) -> str | None:
    parts: list[str] = []
    if scanner_conflicts:
        parts.append("scanner: " + "; ".join(scanner_conflicts[:2]))
    if deterministic_conflicts:
        parts.append("deterministic: " + "; ".join(deterministic_conflicts[:2]))
    if not parts:
        return None
    return "Evidence carries conflicting context (" + " | ".join(parts) + ")."


def _freshness_conflict_summary(
    *, scanner_freshness: str, deterministic_freshness: str
) -> str:
    if scanner_freshness == deterministic_freshness:
        return (
            "Scanner and deterministic evidence freshness are both "
            f"{scanner_freshness}."
        )
    return (
        f"Scanner freshness is {scanner_freshness} while deterministic "
        f"evidence freshness is {deterministic_freshness}."
    )


def _scanner_conflict_summary(
    *,
    scanner_severity: str,
    finding_severity: str,
    deterministic_severity: str,
    scanner_freshness: str,
    deterministic_freshness: str,
    scanner_context_conflicts: list[str],
    deterministic_context_conflicts: list[str],
    has_severity_conflict: bool,
    has_deterministic_severity_conflict: bool,
    has_freshness_conflict: bool,
) -> str:
    parts: list[str] = []
    if has_severity_conflict:
        parts.append(
            f"Scanner severity {scanner_severity} differs from "
            f"DeployWhisper severity {finding_severity}."
        )
    if has_deterministic_severity_conflict:
        parts.append(
            f"Scanner severity {scanner_severity} differs from "
            f"deterministic evidence severity {deterministic_severity}."
        )
    source_summary = _scanner_conflict_source_summary(
        scanner_conflicts=scanner_context_conflicts,
        deterministic_conflicts=deterministic_context_conflicts,
    )
    if source_summary is not None:
        parts.append(source_summary)
    if has_freshness_conflict:
        parts.append(
            _freshness_conflict_summary(
                scanner_freshness=scanner_freshness,
                deterministic_freshness=deterministic_freshness,
            )
        )
    return " ".join(parts)


def _share_scanner_conflict_detail(
    conflict: ShareSummaryScannerConflict,
    *,
    summary_limit: int,
    source_limit: int | None = None,
    markdown: bool = False,
) -> str:
    format_text = _markdown_escape_inline if markdown else _clean_inline_text
    finding_label = _clean_inline_text(conflict.finding_title)
    if conflict.finding_id and conflict.finding_id not in finding_label:
        finding_label = f"{finding_label} ({conflict.finding_id})"
    conflict_summary = _shorten(
        _clean_inline_text(conflict.conflict_summary), summary_limit
    )
    scanner_source = _clean_inline_text(conflict.scanner_source)
    deterministic_source = _clean_inline_text(conflict.deterministic_source)
    if source_limit is not None:
        scanner_source = _shorten(scanner_source, source_limit)
        deterministic_source = _shorten(deterministic_source, source_limit)
    return (
        f"Finding: {format_text(finding_label)}. "
        f"{format_text(conflict_summary)} "
        f"Scanner source: {format_text(scanner_source)} "
        f"({format_text(conflict.scanner_freshness)}); deterministic source: "
        f"{format_text(deterministic_source)} "
        f"({format_text(conflict.deterministic_freshness)}). "
        f"Verification: {format_text(conflict.recommended_verification)} "
        f"{format_text(conflict.confidence_impact)}"
    )


def _scanner_conflict_priority(
    conflict: ShareSummaryScannerConflict,
) -> tuple[int, int, int]:
    summary = conflict.conflict_summary.lower()
    severity_priority = (
        2 if "scanner severity" in summary and "differs" in summary else 0
    )
    freshness_priority = max(
        (
            {
                "conflicting": 4,
                "missing": 3,
                "stale": 2,
                "incomplete": 2,
                "unknown": 1,
            }.get(status, 0)
            for status in (
                conflict.scanner_freshness.lower(),
                conflict.deterministic_freshness.lower(),
            )
        ),
        default=0,
    )
    context_priority = 1 if "conflicting context" in summary else 0
    return severity_priority, freshness_priority, context_priority


def _prioritized_scanner_conflicts(
    scanner_conflicts: list[ShareSummaryScannerConflict],
) -> list[ShareSummaryScannerConflict]:
    return [
        conflict
        for _, conflict in sorted(
            enumerate(scanner_conflicts),
            key=lambda indexed: (
                *_scanner_conflict_priority(indexed[1]),
                -indexed[0],
            ),
            reverse=True,
        )
    ]


def _share_scanner_conflict_markdown_lines(
    scanner_conflicts: list[ShareSummaryScannerConflict],
    *,
    compact: bool = False,
) -> list[str]:
    if not scanner_conflicts:
        return []
    conflict_limit = (
        _COMPACT_SCANNER_CONFLICT_LIMIT if compact else len(scanner_conflicts)
    )
    summary_limit = 120 if compact else 640
    rendered_conflicts = (
        _prioritized_scanner_conflicts(scanner_conflicts)
        if compact
        else scanner_conflicts
    )
    lines = [
        "- Scanner conflict: "
        + _share_scanner_conflict_detail(
            conflict,
            summary_limit=summary_limit,
            source_limit=96 if compact else None,
            markdown=True,
        )
        for conflict in rendered_conflicts[:conflict_limit]
    ]
    omitted_count = len(scanner_conflicts) - conflict_limit
    if omitted_count > 0:
        lines.append(
            "- Scanner conflicts: "
            f"{omitted_count} additional conflicts are available in the JSON "
            "payload/report; review all before acting."
        )
    return lines


def _share_scanner_conflict_plain_text(
    scanner_conflicts: list[ShareSummaryScannerConflict],
) -> str:
    if not scanner_conflicts:
        return ""
    conflict_limit = _PLAIN_SCANNER_CONFLICT_LIMIT
    rendered_conflicts = _prioritized_scanner_conflicts(scanner_conflicts)
    parts = [
        "Scanner conflict: "
        + _share_scanner_conflict_detail(
            conflict,
            summary_limit=180,
        )
        for conflict in rendered_conflicts[:conflict_limit]
    ]
    omitted_count = len(scanner_conflicts) - conflict_limit
    if omitted_count > 0:
        parts.append(
            f"{omitted_count} additional scanner conflicts are available in "
            "the JSON payload/report."
        )
    return " ".join(parts)


def _scanner_conflicts(report: dict) -> list[ShareSummaryScannerConflict]:
    evidence_items = _mapping_items(report.get("evidence_items"))
    findings = _mapping_items(report.get("findings"))
    conflicts: list[ShareSummaryScannerConflict] = []
    seen: set[tuple[str, str, str]] = set()
    for finding in findings:
        linked_items = _finding_evidence_items(finding, evidence_items)
        scanner_items = [
            item for item in linked_items if _is_external_scanner_evidence(item)
        ]
        deterministic_items = [
            item
            for item in linked_items
            if _is_deploywhisper_evidence(item)
            and _truthy_bool_signal(item.get("deterministic"))
            and str(item.get("determinism_level") or "deterministic").lower()
            == "deterministic"
        ]
        if not scanner_items or not deterministic_items:
            continue
        finding_severity = str(finding.get("severity") or "unknown").lower()
        finding_confidence = _share_finding_confidence(finding.get("confidence"))
        for scanner_index, scanner_item in enumerate(scanner_items):
            scanner_severity = _evidence_severity_signal(scanner_item)
            scanner_freshness = _evidence_freshness(scanner_item)
            scanner_context_conflicts = _context_conflict_signals(scanner_item)
            has_severity_conflict = (
                scanner_severity != "unknown"
                and finding_severity != "unknown"
                and scanner_severity != finding_severity
            )
            scanner_source = _evidence_source_detail(scanner_item)
            scanner_identity = _scanner_identity_detail(scanner_item, scanner_index)
            finding_id = str(finding.get("finding_id") or "").strip()
            finding_identity = finding_id or f"finding-object:{id(finding)}"
            for deterministic_item in deterministic_items:
                deterministic_severity = _evidence_severity_signal(deterministic_item)
                deterministic_freshness = _evidence_freshness(deterministic_item)
                deterministic_context_conflicts = _context_conflict_signals(
                    deterministic_item
                )
                has_deterministic_severity_conflict = (
                    scanner_severity != "unknown"
                    and deterministic_severity != "unknown"
                    and scanner_severity != deterministic_severity
                )
                has_freshness_conflict = scanner_freshness != deterministic_freshness
                if not (
                    has_severity_conflict
                    or has_deterministic_severity_conflict
                    or has_freshness_conflict
                    or scanner_context_conflicts
                    or deterministic_context_conflicts
                ):
                    continue
                deterministic_source = str(
                    deterministic_item.get("evidence_id")
                    or _evidence_source_detail(deterministic_item)
                )
                conflict_key = (
                    finding_identity,
                    scanner_identity,
                    deterministic_source,
                )
                if conflict_key in seen:
                    continue
                seen.add(conflict_key)
                confidence_impact = (
                    f"Scanner confidence impact: scanner signal is {scanner_severity}; "
                    f"DeployWhisper confidence remains {finding_confidence:.2f} and "
                    f"severity remains {finding_severity} under Evidence Law."
                )
                conflicts.append(
                    ShareSummaryScannerConflict(
                        finding_id=finding_id,
                        finding_title=_shorten(
                            str(finding.get("title") or finding_id), 96
                        ),
                        scanner_source=scanner_source,
                        scanner_freshness=scanner_freshness,
                        deterministic_source=deterministic_source,
                        deterministic_freshness=deterministic_freshness,
                        conflict_summary=_scanner_conflict_summary(
                            scanner_severity=scanner_severity,
                            finding_severity=finding_severity,
                            deterministic_severity=deterministic_severity,
                            scanner_freshness=scanner_freshness,
                            deterministic_freshness=deterministic_freshness,
                            scanner_context_conflicts=scanner_context_conflicts,
                            deterministic_context_conflicts=(
                                deterministic_context_conflicts
                            ),
                            has_severity_conflict=has_severity_conflict,
                            has_deterministic_severity_conflict=(
                                has_deterministic_severity_conflict
                            ),
                            has_freshness_conflict=has_freshness_conflict,
                        ),
                        confidence_impact=confidence_impact,
                        recommended_verification=(
                            "Review scanner evidence against deterministic evidence "
                            "before acting."
                        ),
                    )
                )
    return conflicts


def _redacted_scanner_conflicts(
    scanner_conflicts: list[ShareSummaryScannerConflict],
) -> list[ShareSummaryScannerConflict]:
    return [
        conflict.model_copy(
            update={
                "finding_id": "detail omitted",
                "finding_title": "Finding detail omitted",
                "scanner_source": "scanner evidence detail omitted",
                "scanner_freshness": "detail omitted",
                "deterministic_source": "deterministic evidence detail omitted",
                "deterministic_freshness": "detail omitted",
                "conflict_summary": (
                    "Scanner evidence conflicts with deterministic evidence; "
                    "source details are omitted for this view."
                ),
                "confidence_impact": (
                    "Scanner conflict exists, but evidence detail is omitted; "
                    "DeployWhisper confidence and severity remain evidence-law bounded."
                ),
                "recommended_verification": (
                    "Open the private report or underlying evidence before acting."
                ),
            }
        )
        for conflict in scanner_conflicts
    ]


def _share_finding_line(finding: ShareSummaryFinding) -> str:
    label = f"[{finding.evidence_label}] " if finding.evidence_label else ""
    return (
        f"  - {_share_finding_plain_title(finding)} "
        f"{label}({finding.evidence_count} evidence)"
    )


def _share_finding_plain_title(finding: ShareSummaryFinding) -> str:
    title = finding.title.strip()
    severity_prefix = f"{finding.severity.upper()}:"
    if title.upper().startswith(severity_prefix):
        return title
    return f"{finding.severity.upper()}: {title}"


def build_share_summary(
    report: dict, *, evidence_detail_available: bool = True
) -> ShareSummary:
    """Build a markdown + JSON share summary from the persisted report object."""
    severity = str(report.get("severity", "medium"))
    recommendation = str(report.get("recommendation", "caution"))
    narrative_opening = str(report.get("narrative_opening") or "").strip()
    top_risk = str(report.get("top_risk") or "")
    headline = _shorten(
        narrative_opening or f"{recommendation.upper()}: {top_risk}",
        160,
    )
    verdict_banner = f"DeployWhisper {severity.upper()} · {recommendation.upper()}"
    top_findings = _share_findings(report)
    evidence_count = _share_summary_evidence_count(report)
    external_evidence_count = _external_scanner_evidence_count(report)
    external_evidence_summary = _external_scanner_evidence_summary(
        external_evidence_count
    )
    scanner_conflicts = _scanner_conflicts(report)
    if not evidence_detail_available:
        scanner_conflicts = _redacted_scanner_conflicts(scanner_conflicts)
    evidence_status, evidence_detail = evidence_law_status(
        report, evidence_detail_available=evidence_detail_available
    )
    blast_radius_summary = _blast_radius_summary(report)
    rollback_summary = _rollback_summary(report)
    context_summary = _context_summary_from_report(report)
    report_id = int(report["id"]) if report.get("id") is not None else None
    report_link = _report_link(report_id)
    rollback_link = report_link
    partial_context = _has_context_attention_signal(report)
    narrative_available = _truthy_bool_signal(report.get("narrative_available", True))
    narrative_degraded = _truthy_bool_signal(report.get("narrative_degraded"))
    advisory_requires_attention = _advisory_requires_attention_signal(report)
    baseline_requires_attention = (
        advisory_requires_attention
        if advisory_requires_attention is not None
        else (
            recommendation != "go"
            or context_summary.score < 0.7
            or partial_context
            or context_summary.label == "LIMITED CONTEXT"
            or not narrative_available
            or narrative_degraded
            or _has_warning_attention_signal(report)
        )
    )
    requires_attention = baseline_requires_attention or evidence_status in {
        "Needs review",
        "Reconciled",
    }
    uncertainty_summary = (
        "This result requires additional human review before release."
        if requires_attention
        else "Standard approval flow is sufficient."
    )
    json_payload = ShareSummaryJsonPayload(
        report_schema_version=readable_report_schema_version(
            report.get("report_schema_version")
        ),
        report_id=report_id,
        report_link=report_link,
        rollback_link=rollback_link,
        verdict_banner=verdict_banner,
        evidence_law_status=evidence_status,
        evidence_law_detail=evidence_detail,
        headline=headline,
        top_findings=top_findings,
        evidence_count=evidence_count,
        external_evidence_count=external_evidence_count,
        external_evidence_summary=external_evidence_summary,
        scanner_conflicts=scanner_conflicts,
        blast_radius_summary=blast_radius_summary,
        rollback_summary=rollback_summary,
        context_completeness=context_summary,
        advisory_summary=uncertainty_summary,
    )

    markdown_lines = [
        f"### {verdict_banner}",
        f"**Summary:** {headline}",
        f"- Findings: {len(top_findings)} shown / {len(report.get('findings') or [])} total · {evidence_count} evidence items",
    ]
    if external_evidence_summary is not None:
        markdown_lines.append(
            f"- External scanner context: {external_evidence_summary}"
        )
    markdown_lines.extend(_share_scanner_conflict_markdown_lines(scanner_conflicts))
    markdown_lines.extend(
        _share_finding_line(finding) for finding in json_payload.top_findings
    )
    markdown_lines.extend(
        [
            f"- Blast radius: {blast_radius_summary}",
            (
                f"- Rollback: [View rollback plan]({rollback_link}) · {rollback_summary}"
                if rollback_link
                else f"- Rollback: {rollback_summary}"
            ),
            f"- Evidence Law: {evidence_status} - {evidence_detail}",
            f"- Context: {context_summary.summary}",
            f"- Advisory only: {uncertainty_summary}",
        ]
    )
    markdown = "\n".join(markdown_lines)
    if len(markdown) > 1500:
        compact_findings = list(json_payload.top_findings[:3])
        for finding in json_payload.top_findings[3:]:
            if finding.evidence_label:
                compact_findings.append(finding)
        finding_lines = [_share_finding_line(finding) for finding in compact_findings]
        markdown = "\n".join(
            [
                f"### {verdict_banner}",
                f"**Summary:** {_shorten(headline, 120)}",
                f"- Findings: {len(report.get('findings') or [])} total · {evidence_count} evidence items",
                *(
                    [
                        f"- External scanner context: {_shorten(external_evidence_summary, 120)}"
                    ]
                    if external_evidence_summary is not None
                    else []
                ),
                *(
                    _share_scanner_conflict_markdown_lines(
                        scanner_conflicts,
                        compact=True,
                    )
                ),
                *finding_lines,
                f"- Blast radius: {_shorten(blast_radius_summary, 120)}",
                (
                    f"- Rollback: [View rollback plan]({rollback_link})"
                    if rollback_link
                    else f"- Rollback: {_shorten(rollback_summary, 120)}"
                ),
                f"- Evidence Law: {evidence_status} - {_shorten(evidence_detail, 100)}",
                f"- Context: {context_summary.label} ({context_summary.score:.2f})",
                f"- Advisory only: {uncertainty_summary}",
            ]
        )
    plain_text = " ".join(
        [
            verdict_banner + ".",
            f"Summary: {headline}",
            f"Findings: {len(top_findings)} shown / {len(report.get('findings') or [])} total and {evidence_count} evidence items.",
            " ".join(
                f"{_share_finding_plain_title(finding)}: {finding.evidence_label}."
                for finding in top_findings
                if finding.evidence_label
            ),
            (
                f"External scanner context: {external_evidence_summary}"
                if external_evidence_summary is not None
                else ""
            ),
            _share_scanner_conflict_plain_text(scanner_conflicts),
            f"Blast radius: {blast_radius_summary}.",
            f"Rollback: {rollback_summary}.",
            f"Evidence Law: {evidence_status} - {evidence_detail}.",
            (
                f"Rollback link: {rollback_link}."
                if rollback_link
                else "Rollback link unavailable."
            ),
            f"Context: {context_summary.summary}.",
            f"Advisory only: {uncertainty_summary}",
        ]
    )

    return ShareSummary(
        advisory_only=True,
        should_block=False,
        severity=severity,
        recommendation=recommendation,
        headline=headline,
        blast_radius_summary=blast_radius_summary,
        rollback_summary=rollback_summary,
        uncertainty_summary=uncertainty_summary,
        markdown=markdown,
        plain_text=plain_text,
        json_payload=json_payload,
    )


def build_analysis_artifacts(
    files: list[tuple[str, bytes | None]],
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
    completion_client=None,
    include_topology_context: bool = True,
    include_incident_context: bool = True,
    include_narrative: bool = True,
    allow_llm_assistance: bool = True,
    audit_context: dict[str, Any] | None = None,
    grounding_outcome: PlanGroundingOutcome | None = None,
    live_context: DivergenceAssessment | None = None,
    _parse_batch: ParseBatchResult | None = None,
) -> AnalysisArtifacts:
    """Build all analysis artifacts up to, but not including, persistence."""
    parse_batch = _parse_batch if _parse_batch is not None else build_parse_batch(files)
    sensitive_values = sensitive_submission_values(files)
    submission_manifest = build_submission_manifest(
        files,
        parse_batch=parse_batch,
        audit_context=audit_context,
    )
    partial_context = parse_batch.has_partial_context or (
        submission_manifest.partial_analysis
    )
    codeowners_sources = uploaded_codeowners_sources(files)
    analysis_raw_files = _raw_files_for_parse_batch(files, parse_batch)
    evidence_items = extract_batch_evidence(
        parse_batch,
        project_id=project_id,
        project_key=project_key,
        workspace_id=workspace_id,
        workspace_key=workspace_key,
        redaction_status_by_artifact={
            item.name: item.redaction_status for item in submission_manifest.items
        },
    )
    changes = _collect_changes(parse_batch)
    topology_status = None
    if include_topology_context:
        topology_status = get_topology_status(
            project_id=project_id,
            project_key=project_key,
            workspace_id=workspace_id,
            workspace_key=workspace_key,
            _analysis_changes=changes,
        )
        topology, topology_warning = topology_analysis_inputs(topology_status)
    else:
        topology, topology_warning = None, None
    assessment = evaluate_parse_batch(
        parse_batch,
        partial_context=partial_context,
        evidence_items=evidence_items,
        topology=topology,
        raw_files=analysis_raw_files,
        completion_client=completion_client,
        allow_llm_assistance=allow_llm_assistance,
        sensitive_values=sensitive_values,
    )
    topology_evaluated_at = datetime.now(UTC)
    context_completeness = _build_context_completeness(
        parse_batch,
        evidence_items=evidence_items,
        project_id=project_id,
        project_key=project_key,
        workspace_id=workspace_id,
        workspace_key=workspace_key,
        include_topology_context=include_topology_context,
        include_incident_context=include_incident_context,
        topology=topology,
        topology_status=topology_status,
        now=topology_evaluated_at,
        codeowners_sources=codeowners_sources,
        raw_files=analysis_raw_files,
        sensitive_values=sensitive_values,
    )
    evidence_items = _evidence_items_with_context_sources(
        evidence_items, list(context_completeness.context_sources)
    )
    assessment.context_completeness = context_completeness
    assessment = apply_context_uncertainty(assessment)
    assessment = apply_grounding_degradation(
        assessment, grounding_outcome, project_id=project_id
    )
    if live_context is not None:
        if divergence_has_gaps(live_context):
            assessment.partial_context = True
            assessment.context_completeness.insufficient_context = True
            assessment.context_completeness.context_score = min(
                assessment.context_completeness.context_score,
                _UNVERIFIED_DIVERGENCE_CONTEXT_CAP,
            )
            if not assessment.context_completeness.uncertainty:
                assessment.context_completeness.uncertainty = "Some plan details could not be verified against a current retained observation."
            confidence = assessment.confidence
            assessment = apply_context_uncertainty(assessment)
            assessment.confidence = min(confidence, assessment.confidence)
        if live_context.observation_status == "stale":
            assessment.warnings.append("The retained live observation is stale.")
        if live_context.freshness.status == "stale":
            assessment.warnings.append(
                "The recorded plan was stale when live state was observed."
            )
        assessment = apply_divergence_floor(
            assessment, requires_caution=live_context.requires_caution
        )
    findings = build_findings(
        assessment=assessment,
        evidence_items=evidence_items,
        interaction_confidence_overrides=_interaction_confidence_overrides(
            assessment,
            completion_client=completion_client,
            sensitive_values=sensitive_values,
        ),
    )
    findings = label_ai_iac_risk_findings(
        findings,
        assessment=assessment,
        evidence_items=evidence_items,
        provenance_by_artifact={
            item.name: item.provenance for item in submission_manifest.items
        },
    )
    blast_radius = compute_blast_radius(
        changes,
        topology,
        topology_warning,
        now=topology_evaluated_at,
        raw_files=analysis_raw_files,
        sensitive_values=sensitive_values,
    )
    rollback_plan = generate_rollback_plan(changes, partial_context=partial_context)
    incident_matches = _normalize_incident_matches(
        []
        if not include_incident_context or (project_id is None and project_key is None)
        else find_incident_matches(
            changes,
            project_id=project_id,
            project_key=project_key,
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
    )
    if not include_narrative:
        narrative = _skipped_narrative(
            "Narrative skipped for deterministic benchmark profile.", assessment
        )
    elif live_context is not None and live_context.requires_caution:
        # The displayed briefing follows the same floor as the structured verdict.
        narrative = NarrativeResult(
            opening_sentence=f"{assessment.recommendation.upper()}. Confirmed plan divergence requires review.",
            explanation="The retained observation differs on a security-relevant or destructive change.",
            guidance=["Regenerate the plan and review the refreshed differences."],
            degraded=False,
        )
    else:
        narrative = generate_narrative(
            assessment.model_copy(deep=True),
            [finding.model_copy(deep=True) for finding in findings],
            completion_client=completion_client,
            raw_files=analysis_raw_files,
            sensitive_values=sensitive_values,
        )
    artifacts = AnalysisArtifacts(
        cloud_collection=(
            grounding_outcome.budget
            if grounding_outcome is not None and grounding_outcome.state != "disabled"
            else None
        ),
        parse_batch=parse_batch,
        submission_manifest=submission_manifest,
        evidence_items=evidence_items,
        findings=findings,
        assessment=assessment,
        blast_radius=blast_radius,
        rollback_plan=rollback_plan,
        incident_matches=incident_matches,
        narrative=narrative,
    )
    payload = artifacts.model_dump(mode="json")
    aliases = artifact_security_aliases(files, sensitive_values=sensitive_values)
    identities = remap_artifact_identities(payload, aliases)
    sanitized = redact_value(identities, sensitive_values=sensitive_values)
    redacted_names = {
        item["name"]
        for original, item in zip(
            payload["submission_manifest"]["items"],
            sanitized["submission_manifest"]["items"],
            strict=True,
        )
        if original != item
    }
    for original, item in zip(
        payload["evidence_items"], sanitized["evidence_items"], strict=True
    ):
        if original != item and item["redaction_status"] == "none":
            item["redaction_status"] = "redacted"
            redacted_names.add(item["artifact"])
    for item in sanitized["submission_manifest"]["items"]:
        if item["name"] in redacted_names and item["redaction_status"] == "none":
            item["redaction_status"] = "redacted"
    if redacted_names:
        sanitized["submission_manifest"]["redaction"]["content_redacted"] = True
    if sanitized != payload or submission_manifest.redaction.get("content_redacted"):
        sanitized["assessment"]["warnings"] = list(
            dict.fromkeys([*sanitized["assessment"]["warnings"], REDACTION_WARNING])
        )
    return AnalysisArtifacts.model_validate(sanitized)


def resolve_analysis_project_scope(
    *,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
):
    """Resolve the required analysis project before artifact parsing."""
    raw_project_key = str(project_key) if project_key is not None else None
    cleaned_project_key = (
        raw_project_key.strip() if raw_project_key is not None else None
    )
    if project_id is None and raw_project_key is not None and not cleaned_project_key:
        raise ProjectResolutionError(
            "invalid_project_reference",
            "Project key must contain at least one letter or number.",
        )
    if project_id is None and not cleaned_project_key:
        raise ProjectResolutionError(
            "missing_project_scope",
            (
                "Project scope is required for analysis submission. "
                "Provide a project_key or project_id, select a project in the UI, "
                "or use a workflow integration that derives one."
            ),
        )
    from services.project_service import authorized_session, guard_project

    with authorized_session() as session:
        resolved_project = resolve_project_reference(
            project_id=project_id,
            project_key=cleaned_project_key or None,
        )
        workspace = resolve_workspace_reference(
            project_id=resolved_project.id,
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
        guard_project(
            session,
            resolved_project.id,
            workspace.id if workspace else None,
            "analysis.submit",
            mutation=True,
        )
        return resolved_project


def analyze_uploaded_files(
    files: list[tuple[str, bytes | None]],
    completion_client=None,
    project_id: int | None = None,
    project_key: str | None = None,
    workspace_id: int | None = None,
    workspace_key: str | None = None,
    audit_context: dict | None = None,
    _on_persisted=None,
    grounding_outcome: PlanGroundingOutcome | None = None,
    snapshot_digest: str | None = None,
    plan_stale_after_seconds: int | None = None,
) -> AnalysisRunResult:
    """Run the shared parse -> assess -> persist pipeline."""
    from services.project_service import TrustedAuthorizationError, authorized_session

    started_at = perf_counter()
    resolved_project = resolve_analysis_project_scope(
        project_id=project_id,
        project_key=project_key,
        workspace_id=workspace_id,
        workspace_key=workspace_key,
    )
    if snapshot_digest is None and plan_stale_after_seconds is not None:
        raise DivergenceRequestError("invalid_grounding_snapshot")
    parse_batch = build_parse_batch(files) if snapshot_digest is not None else None
    comparison = (
        compare_retained_plan(
            files,
            project_id=resolved_project.id,
            snapshot_digest=snapshot_digest,
            stale_after_seconds=plan_stale_after_seconds,
            parse_batch=parse_batch,
        )
        if snapshot_digest is not None
        else None
    )
    # Only trusted server composition supplies a collected outcome. Public
    # request fields and CLI flags do not install a connector or authority port.
    grounding_kwargs = (
        {"grounding_outcome": grounding_outcome}
        if grounding_outcome is not None
        else {}
    )
    if comparison is not None:
        grounding_kwargs["live_context"] = comparison
        grounding_kwargs["_parse_batch"] = parse_batch
    artifacts = build_analysis_artifacts(
        files,
        project_id=resolved_project.id,
        workspace_id=workspace_id,
        workspace_key=workspace_key,
        completion_client=completion_client,
        audit_context=audit_context,
        **grounding_kwargs,
    )
    analysis_duration_seconds = max(1, round(perf_counter() - started_at))
    try:
        # An internal automation adapter may bind report/link/output in the same
        # final operation. Analysis above retains short independent context reads.
        publication_context = (
            divergence_admission(
                resolved_project.id, comparison.snapshot_digest, comparison=comparison
            )
            if comparison is not None
            else authorized_session()
            if _on_persisted is not None
            else nullcontext()
        )
        with ExitStack() as stack:
            admission = stack.enter_context(publication_context)
            publication_kwargs = {}
            if comparison is not None:
                ensure_comparison_publishable(comparison, admission.snapshot)
                findings, evidence = divergence_findings(comparison, admission)
                artifacts.findings.extend(findings)
                artifacts.evidence_items.extend(evidence)
                publication_kwargs["_live_evidence_admission"] = admission
            if artifacts.blast_radius.context_source.get("type") == "aws":
                from services.topology_evidence import topology_publication

                admission, finding, item = stack.enter_context(
                    topology_publication(
                        resolved_project.id,
                        workspace_id,
                        workspace_key,
                        artifacts.blast_radius.context_source["ref"],
                        admission if comparison is not None else None,
                    )
                )
                artifacts.findings.append(finding)
                artifacts.evidence_items.append(item)
                publication_kwargs["_live_evidence_admission"] = admission
            persisted_report = persist_analysis_report(
                artifacts.parse_batch,
                artifacts.assessment,
                artifacts.narrative,
                blast_radius=artifacts.blast_radius,
                rollback_plan=artifacts.rollback_plan,
                incident_matches=artifacts.incident_matches,
                findings=artifacts.findings,
                evidence_items=artifacts.evidence_items,
                artifact_snapshots={name: raw_content for name, raw_content in files},
                submitted_artifacts=list(files),
                project_id=resolved_project.id,
                workspace_id=workspace_id,
                workspace_key=workspace_key,
                audit_context=audit_context,
                analysis_duration_seconds=analysis_duration_seconds,
                **publication_kwargs,
            )
            if _on_persisted is not None:
                _on_persisted(persisted_report)
    except (
        TrustedAuthorizationError,
        DivergenceRequestError,
        AnalysisPersistenceError,
    ):
        raise
    except Exception as exc:  # noqa: BLE001
        raise AnalysisPersistenceError(str(exc)) from exc
    return AnalysisRunResult(
        **artifacts.model_dump(),
        persisted_report=persisted_report,
        live_context=comparison,
    )
