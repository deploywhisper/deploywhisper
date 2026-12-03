"""Internal cloud orchestration with an installed server authorization boundary."""

from __future__ import annotations

from concurrent.futures import Future, wait
from contextlib import contextmanager
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from threading import BoundedSemaphore, Event, Thread
import time
from typing import Annotated, Callable, ContextManager, Iterator, Literal, Protocol
from uuid import uuid4

from pydantic import (
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    AfterValidator,
    field_validator,
)
from sqlalchemy import event, or_, select
from sqlalchemy.orm import Session

from cloud.base import (
    FrozenModel,
    LiveContextSnapshot,
    ResourceIdentity,
    ResourceRead,
    ReadStatus,
    build_snapshot,
    validate_snapshot,
)
from cloud.redaction import redact_snapshot
from cloud.registry import (
    create_connector,
    UnknownProviderError,
    UnimplementedProviderError,
)
from evidence.models import (
    ContextSourceFreshness,
    ContextSourceMetadata,
    EvidenceItem,
    RiskSeverity,
)
from models.repositories.projects import get_project
from models.repositories.settings import get_setting, upsert_setting
from models.tables import (
    AnalysisReport,
    ProjectWorkspace,
    Project,
    EvidenceItem as StoredEvidence,
    Finding as StoredFinding,
)

CloudOperation = Literal["configure", "collect", "read", "admit", "purge"]
DEFAULT_SNAPSHOT_STALE_AFTER = timedelta(hours=1)

_PLAN_COLLECTION_SLOTS = BoundedSemaphore(4)


class AuthorizedCloudUnitOfWork(Protocol):
    """Installed by trusted server code, never supplied through request parameters.

    The port owns transaction commit/rollback, reserves the writer before reads,
    and rechecks its existing authorization policy whenever check() is called.
    Callers publishing reports inside admission must use commit=False.
    """

    def session(
        self, project_id: int, operation: CloudOperation
    ) -> ContextManager[Session]: ...

    def check(
        self, session: Session, project_id: int, operation: CloudOperation
    ) -> None: ...


class CloudContextError(ValueError):
    """Closed cause codes deliberately exclude provider/validation payloads."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class _PlanCollectionStopped(CloudContextError):
    def __init__(self):
        super().__init__("collection_interrupted")


def _safe_environment_name(value: str) -> str:
    from analysis.divergence import _PlanScreen

    if not _PlanScreen((), mask_accounts=True).text(value, maximum=64):
        raise ValueError("invalid_environment_label")
    return value


EnvironmentName = Annotated[
    StrictStr,
    Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$"),
    AfterValidator(_safe_environment_name),
]


class NetworkEnvironment(FrozenModel):
    region: StrictStr = Field(pattern=r"^(?:us|eu|ap|sa|ca|me|af|il|mx)-[a-z]+-[1-9]$")
    network_id: StrictStr = Field(
        pattern=r"^(?:vpc|subnet)-(?:[0-9a-f]{8}|[0-9a-f]{17})$"
    )
    environment: EnvironmentName


class AwsEnvironmentLabels(FrozenModel):
    """Operator labels for one configured account scope and its exact network IDs."""

    account_environment: EnvironmentName | None = None
    networks: tuple[NetworkEnvironment, ...] = Field(default=(), max_length=256)

    @field_validator("networks")
    @classmethod
    def _unique_networks(cls, networks):
        if len({(n.region, n.network_id) for n in networks}) != len(networks):
            raise ValueError("duplicate_environment_network")
        return networks


class CloudProjectConfiguration(FrozenModel):
    project_id: StrictInt = Field(ge=1)
    enabled: StrictBool = False
    provider: StrictStr | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,31}$")
    scope_id: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    mask_accounts: StrictBool = True
    environment_labels: AwsEnvironmentLabels | None = None


class GroundingOutcome(FrozenModel):
    state: Literal["disabled", "snapshot"]
    snapshot: LiveContextSnapshot | None = None
    context: ContextSourceMetadata | None = None


def _utc(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise CloudContextError("invalid_clock")
    return value.astimezone(timezone.utc)


def snapshot_context(
    snapshot: LiveContextSnapshot | None,
    *,
    now: datetime,
    conflicting: bool = False,
    stale_after: timedelta = DEFAULT_SNAPSHOT_STALE_AFTER,
) -> ContextSourceMetadata:
    now = _utc(now)
    if not isinstance(stale_after, timedelta) or stale_after.total_seconds() < 0:
        raise CloudContextError("invalid_freshness_policy")
    if snapshot is None:
        return ContextSourceMetadata(
            source_id="live_state:missing",
            source_type="live_state",
            scope="unavailable",
            freshness_status="missing",
            confidence=0,
        )
    snapshot = validate_snapshot(snapshot)
    age = now - snapshot.read_window_end
    state: ContextSourceFreshness = (
        "conflicting"
        if conflicting
        else "unknown"
        if age.total_seconds() < 0
        else "incomplete"
        if snapshot.partial
        else "stale"
        if age > stale_after
        else "current"
    )
    return ContextSourceMetadata(
        source_id="live_state:" + snapshot.digest,
        source_type="live_state",
        source_ref=f"live_state://{snapshot.project_id}/{snapshot.digest}",
        scope=snapshot.scope_id,
        freshness_status=state,
        last_observed_at=snapshot.read_window_end.isoformat(),
        age_days=max(0, age.days),
        confidence=1 if state == "current" else 0,
        conflicts=["configured_scope_conflict"] if conflicting else [],
        limitations=["partial_observation"] if snapshot.partial else [],
    )


class _EvidenceAdmission:
    def __init__(self, service, session, project_id, snapshot, check):
        self.session = session
        self._service = service
        self._project_id = project_id
        self._snapshot = snapshot
        self._check = check
        self._active = True
        self._minted: dict[str, EvidenceItem] = {}
        self._topology_binding = None
        self._nonce = uuid4().hex
        self._before_live_rows = self._live_rows()
        self._before_live_ids = set(self._before_live_rows)

    @property
    def snapshot(self) -> LiveContextSnapshot:
        if not self._active:
            raise CloudContextError("admission_closed")
        self._check()
        if self._snapshot is None:
            raise CloudContextError("project_snapshot_not_admitted")
        return self._snapshot

    def claim_ids_for_publication(self, evidence_items):
        if not self._active:
            raise CloudContextError("admission_closed")
        self._check()
        expected = {item.evidence_id: item for item in evidence_items}
        if len(expected) != len(evidence_items) or expected != self._minted:
            raise CloudContextError("invalid_evidence_publication")
        return frozenset(expected), frozenset(
            item.finding_id for item in evidence_items
        )

    def _live_rows(self):
        # Read columns, not ORM identities: pending ORM edits and bulk SQL must
        # be compared with the actual retained values after flush.
        return {
            row.evidence_id: tuple(row)
            for row in self.session.execute(
                select(StoredEvidence.__table__).where(
                    or_(
                        StoredEvidence.source_type == "live_state",
                        StoredEvidence.source_kind == "live_state",
                        StoredEvidence.source_ref.startswith(
                            "live_state://", autoescape=True
                        ),
                    )
                )
            )
        }

    def _live_ids(self, report_ids=None):
        # The reserved writer transaction makes newly appearing live evidence
        # part of this publication unit, including rows in other projects.
        predicate = or_(
            StoredEvidence.source_type == "live_state",
            StoredEvidence.source_kind == "live_state",
            StoredEvidence.source_ref.startswith("live_state://", autoescape=True),
        )
        statement = select(StoredEvidence.evidence_id).where(predicate)
        if report_ids is not None:
            if not report_ids:
                return set()
            statement = statement.where(StoredEvidence.analysis_id.in_(report_ids))
        return set(self.session.scalars(statement))

    @staticmethod
    def _finding_refs(finding):
        try:
            refs = json.loads(finding.evidence_refs_json)
        except (ValueError, TypeError, AttributeError):
            raise CloudContextError("invalid_evidence_publication") from None
        if (
            not isinstance(refs, list)
            or any(not isinstance(value, str) or not value for value in refs)
            or len(refs) != len(set(refs))
        ):
            raise CloudContextError("invalid_evidence_publication")
        return refs

    def evidence_for(
        self,
        resource_address: str,
        fact_name: str,
        finding_id: str,
        analysis_id: int = 0,
        severity_hint: RiskSeverity = "low",
    ) -> EvidenceItem:
        if not self._active:
            raise CloudContextError("admission_closed")
        self._check()
        resource = next(
            (
                r
                for r in self.snapshot.resources
                if r.identity.address == resource_address
            ),
            None,
        )
        if resource is None or resource.status != ReadStatus.READ:
            raise CloudContextError("resource_not_observed")
        fact = next((f for f in resource.facts if f.name == fact_name), None)
        if fact is None:
            raise CloudContextError("fact_not_observed")
        if type(analysis_id) is not int or analysis_id < 0:
            raise CloudContextError("invalid_report_scope")
        if analysis_id:
            report = self.session.get(AnalysisReport, analysis_id)
            if report is None or report.project_id != self._project_id:
                raise CloudContextError("invalid_report_scope")
        if (
            not isinstance(finding_id, str)
            or not finding_id.strip()
            or len(finding_id) > 64
        ):
            raise CloudContextError("invalid_finding_identity")
        from models.repositories.cloud_snapshots import source_ref

        resource_hash = hashlib.sha256(resource_address.encode()).hexdigest()
        evidence_id = hashlib.sha256(
            json.dumps(
                [
                    self._nonce,
                    self._project_id,
                    self._snapshot.digest,
                    resource_address,
                    fact_name,
                    finding_id,
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        try:
            evidence = EvidenceItem(
                evidence_id=evidence_id,
                analysis_id=analysis_id,
                finding_id=finding_id,
                project_id=self._project_id,
                source_type="live_state",
                source_ref=source_ref(
                    self._project_id, self._snapshot.digest, resource_hash
                ),
                artifact=self._snapshot.digest,
                resource=resource_address,
                operation="read",
                summary=f"{fact.name} = {json.dumps(fact.value, ensure_ascii=True)}",
                severity_hint=severity_hint,
                deterministic=True,
                confidence=1,
                redaction_status=self._snapshot.redaction_status,
                related_change_ids=[resource_address],
                context_source=snapshot_context(
                    self._snapshot, now=self._service._now()
                ),
            )
        except (ValidationError, ValueError, TypeError):
            raise CloudContextError("invalid_evidence_claim") from None
        self._minted[evidence_id] = evidence.model_copy(deep=True)
        return evidence

    def _active_topology_observation(self, digest, workspace_id):
        """Verify the imported source and active scope under the report's writer lock."""
        from models.repositories.cloud_snapshots import get_snapshot
        from models.tables import TopologyVersion
        from services.project_service import guard_project

        for capability in ("topology.read", "analysis.submit"):
            guard_project(
                self.session,
                self._project_id,
                workspace_id,
                capability,
                mutation=capability == "analysis.submit",
            )
        version = self.session.scalar(
            select(TopologyVersion)
            .where(
                TopologyVersion.project_id == self._project_id,
                TopologyVersion.workspace_id == workspace_id,
            )
            .order_by(TopologyVersion.id.desc())
            .limit(1)
        )
        if version is None or version.source_type != "aws":
            raise CloudContextError("topology_source_changed")
        metadata = json.loads(version.payload_json)["metadata"]["import"]
        if metadata.get("source_type") != "aws" or metadata.get("source_ref") != digest:
            raise CloudContextError("topology_source_changed")
        config = self._service._configuration(self.session, self._project_id)
        if not config.enabled or config.provider != "aws":
            raise CloudContextError("topology_scope_changed")
        snapshot = get_snapshot(
            self.session, project_id=self._project_id, digest=digest
        )
        if (
            snapshot is None
            or snapshot.provider != "aws"
            or snapshot.scope_id != config.scope_id
        ):
            raise CloudContextError("topology_snapshot_unavailable")
        return snapshot

    def _topology_reference(self, digest, workspace_id, finding_id, session):
        """Mint provenance exclusively for the digest imported into this destination."""
        if (
            not self._active
            or session is not self.session
            or self._topology_binding is not None
        ):
            raise CloudContextError("invalid_evidence_publication")
        self._check()
        from models.repositories.cloud_snapshots import source_ref_prefix

        snapshot = self._active_topology_observation(digest, workspace_id)
        item = EvidenceItem(
            evidence_id=uuid4().hex,
            analysis_id=0,
            finding_id=finding_id,
            project_id=self._project_id,
            workspace_id=workspace_id,
            source_type="live_state",
            source_ref=source_ref_prefix(self._project_id, snapshot.digest),
            artifact=snapshot.digest,
            operation="read",
            summary="Retained AWS observation used to construct the project topology.",
            severity_hint="low",
            deterministic=True,
            confidence=1,
            redaction_status=snapshot.redaction_status,
            context_source=snapshot_context(snapshot, now=self._service._now()),
        )
        self._minted[item.evidence_id] = item.model_copy(deep=True)
        self._topology_binding = (self._project_id, workspace_id, snapshot.digest)
        return item

    def matches_topology(self, project_id, workspace_id, digest):
        return self._active and self._topology_binding == (
            project_id,
            workspace_id,
            digest,
        )

    def _verify_publication(self):
        self._check()
        self.session.flush()
        current_rows = self._live_rows()
        if any(
            current_rows.get(evidence_id) != row
            for evidence_id, row in self._before_live_rows.items()
        ):
            raise CloudContextError("invalid_evidence_publication")
        minted_ids = set(self._minted)
        if not (self._live_ids() - self._before_live_ids) <= minted_ids:
            raise CloudContextError("invalid_evidence_publication")
        report_ids = set()
        for evidence in self._minted.values():
            row = self.session.get(
                StoredEvidence, evidence.evidence_id, populate_existing=True
            )
            if row is None:
                raise CloudContextError("evidence_not_published")
            report = self.session.get(
                AnalysisReport, row.analysis_id, populate_existing=True
            )
            finding = self.session.get(
                StoredFinding, row.finding_id, populate_existing=True
            )
            project = self.session.get(
                Project, self._project_id, populate_existing=True
            )
            workspace = (
                self.session.get(
                    ProjectWorkspace, report.workspace_id, populate_existing=True
                )
                if report is not None and report.workspace_id is not None
                else None
            )
            scope_metadata_valid = (
                project is not None
                and report is not None
                and (
                    report.workspace_id is None
                    or (
                        workspace is not None
                        and workspace.project_id == self._project_id
                    )
                )
                and row.project_key in (None, project.project_key)
                and (
                    row.workspace_id is None
                    or report is not None
                    and row.workspace_id == report.workspace_id
                )
                and (
                    row.workspace_key is None
                    or workspace is not None
                    and workspace.project_id == self._project_id
                    and row.workspace_key == workspace.workspace_key
                )
            )
            refs = self._finding_refs(finding)
            if (
                not scope_metadata_valid
                or report is None
                or report.project_id != self._project_id
                or finding is None
                or finding.analysis_id != row.analysis_id
                or row.project_id != self._project_id
                or row.finding_id != evidence.finding_id
                or row.source_ref != evidence.source_ref
                or row.source_type != "live_state"
                or row.source_kind != "live_state"
                or row.determinism_level != "deterministic"
                or not row.deterministic
                or row.evidence_id not in refs
                or row.artifact != evidence.artifact
                or row.location != evidence.location
                or row.operation != evidence.operation
                or row.confidence != evidence.confidence
                or row.redaction_status != evidence.redaction_status
                or row.severity_hint != evidence.severity_hint
                or json.loads(row.context_source_json or "null")
                != evidence.context_source.model_dump(mode="json")
                or json.loads(row.related_change_ids_json or "null")
                != evidence.related_change_ids
                or row.summary != evidence.summary
                or row.resource != evidence.resource
                or (evidence.analysis_id and evidence.analysis_id != row.analysis_id)
            ):
                raise CloudContextError("invalid_evidence_publication")
            report_ids.add(row.analysis_id)
        if self._topology_binding is not None:
            project_id, workspace_id, digest = self._topology_binding
            self._active_topology_observation(digest, workspace_id)
            if len(report_ids) != 1:
                raise CloudContextError("invalid_topology_publication")
            report = self.session.get(
                AnalysisReport, next(iter(report_ids)), populate_existing=True
            )
            radius = json.loads(report.blast_radius_json)
            source = radius.get("context_source", {})
            if (
                report.project_id,
                report.workspace_id,
                source.get("ref"),
            ) != self._topology_binding or source.get("type") != "aws":
                raise CloudContextError("invalid_topology_publication")
            prefix = f"live_state://{project_id}/{digest}#"
            for node in radius.get("affected", ()):
                expected_source = prefix + node["service_id"] + ":"
                if any(
                    not fact["source"].startswith(expected_source)
                    for fact in node.get("liveness", ())
                ):
                    raise CloudContextError("invalid_topology_publication")
        # Every live row in this publication must be one of its minted claims.
        if not self._live_ids(report_ids) <= minted_ids:
            raise CloudContextError("invalid_evidence_publication")
        for finding in self.session.scalars(
            select(StoredFinding)
            .where(StoredFinding.analysis_id.in_(report_ids))
            .execution_options(populate_existing=True)
        ):
            for evidence_ref in self._finding_refs(finding):
                linked = self.session.get(
                    StoredEvidence, evidence_ref, populate_existing=True
                )
                if linked is None or linked.analysis_id != finding.analysis_id:
                    raise CloudContextError("invalid_evidence_publication")
        self._check()


class CloudContextService:
    """Foundation only: no routes, default analysis hook or production auth adapter."""

    def __init__(
        self,
        *,
        unit_of_work: AuthorizedCloudUnitOfWork | None = None,
        connector_factory: Callable = create_connector,
        plan_collector_factory: Callable | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._uow = unit_of_work
        self._connector_factory = connector_factory
        self._plan_collector_factory = plan_collector_factory
        self._clock = clock

    def _now(self):
        return _utc(self._clock())

    @contextmanager
    def _transaction(self, project_id, operation, *, before_finalize=None):
        if type(project_id) is not int or not 1 <= project_id <= 2**63 - 1:
            raise CloudContextError("invalid_project_scope")
        if (
            self._uow is None
            or not callable(getattr(self._uow, "session", None))
            or not callable(getattr(self._uow, "check", None))
        ):
            raise CloudContextError("authorization_unavailable")
        finalization_guard = None
        try:
            with self._uow.session(project_id, operation) as session:
                transaction = session.get_transaction()
                if transaction is None or not transaction.is_active:
                    raise CloudContextError("authorization_transaction_required")

                early_commit_attempted = False

                def check():
                    if (
                        early_commit_attempted
                        or session.get_transaction() is not transaction
                        or not transaction.is_active
                    ):
                        raise CloudContextError("authorization_transaction_changed")
                    try:
                        result = self._uow.check(session, project_id, operation)
                        if result is not None:
                            raise CloudContextError("authorization_unavailable")
                    except PermissionError:
                        raise CloudContextError("authorization_denied") from None

                check()
                if get_project(session, project_id) is None:
                    raise CloudContextError("project_not_found")

                def reject_early_commit(_transaction_owner):
                    nonlocal early_commit_attempted
                    early_commit_attempted = True
                    raise CloudContextError("authorization_transaction_changed")

                finalizing = False

                def guard_sql_commit(
                    conn, cursor, statement, parameters, context, executemany
                ):
                    # Consume each SQLite prefix once. A repeated comment regex
                    # can backtrack exponentially when the SQL is not a commit.
                    index = 0
                    while index < len(statement):
                        if statement[index].isspace() or statement[index] in ";\ufeff":
                            index += 1
                        elif statement.startswith("--", index):
                            end = statement.find("\n", index + 2)
                            if end < 0:
                                return
                            index = end + 1
                        elif statement.startswith("/*", index):
                            end = statement.find("*/", index + 2)
                            if end < 0:
                                return
                            index = end + 2
                        else:
                            break
                    # SQLite accepts END as COMMIT; only inspect the first token.
                    if re.match(r"(?:COMMIT|END)\b", statement[index:], re.IGNORECASE):
                        if finalizing:
                            before_finalize()
                        else:
                            reject_early_commit(conn)

                connection = session.connection()
                # Connection.commit() does not dispatch Session.before_commit.
                # Reject it before the DBAPI commit can make publication durable.
                event.listen(session, "before_commit", reject_early_commit)
                event.listen(connection, "commit", reject_early_commit)
                event.listen(connection, "before_cursor_execute", guard_sql_commit)
                try:
                    yield session, check
                    check()
                    finalizing = before_finalize is not None
                finally:
                    if not finalizing:
                        event.remove(
                            connection, "before_cursor_execute", guard_sql_commit
                        )
                    event.remove(connection, "commit", reject_early_commit)
                    event.remove(session, "before_commit", reject_early_commit)
                if finalizing:
                    # The UOW commits after its yield returns. Keep the deadline
                    # fence installed through both the ORM flush and DBAPI commit.
                    def finalization_guard(_owner):
                        before_finalize()

                    event.listen(session, "before_commit", finalization_guard)
                    event.listen(connection, "commit", finalization_guard)
        except CloudContextError:
            raise
        except PermissionError:
            raise CloudContextError("authorization_denied") from None
        except Exception:
            raise CloudContextError("cloud_context_unavailable") from None
        finally:
            if finalization_guard is not None:
                event.remove(connection, "before_cursor_execute", guard_sql_commit)
                event.remove(connection, "commit", finalization_guard)
                event.remove(session, "before_commit", finalization_guard)

    def _configuration(self, session, project_id):
        setting = get_setting(session, f"cloud_context:{project_id}")
        if setting is None:
            return CloudProjectConfiguration(project_id=project_id)
        try:
            config = CloudProjectConfiguration.model_validate_json(setting.value)
            if config.project_id != project_id:
                raise ValueError("scope mismatch")
            if config.enabled and (not config.provider or not config.scope_id):
                raise ValueError("incomplete configuration")
            return config
        except (ValueError, TypeError):
            raise CloudContextError("invalid_configuration") from None

    def configure(
        self,
        project_id,
        *,
        enabled: bool,
        provider: str | None = None,
        mask_accounts: bool = True,
        environment_labels: AwsEnvironmentLabels | None = None,
    ):
        if type(enabled) is not bool or type(mask_accounts) is not bool:
            raise CloudContextError("invalid_configuration")
        if provider is not None and (
            not isinstance(provider, str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,31}", provider) is None
        ):
            raise CloudContextError("invalid_configuration")
        if environment_labels is not None:
            if not enabled or provider != "aws":
                raise CloudContextError("invalid_configuration")
            try:
                environment_labels = AwsEnvironmentLabels.model_validate(
                    environment_labels
                )
            except ValidationError:
                raise CloudContextError("invalid_configuration") from None
        if enabled and provider is None:
            raise CloudContextError("invalid_configuration")
        with self._transaction(project_id, "configure") as (session, check):
            previous = self._configuration(session, project_id)
            config = CloudProjectConfiguration(
                project_id=project_id,
                enabled=enabled,
                provider=provider if enabled else previous.provider,
                scope_id=uuid4().hex if enabled else previous.scope_id,
                mask_accounts=mask_accounts,
                environment_labels=environment_labels,
            )
            check()
            if enabled:
                from cloud.schema import (
                    initialize_snapshot_schema,
                    CloudSnapshotSchemaError,
                )

                try:
                    initialize_snapshot_schema(session)
                except CloudSnapshotSchemaError:
                    raise CloudContextError("snapshot_storage_unavailable") from None
                check()
            from services.cloud_identity_service import clear_scope_key

            clear_scope_key(session, project_id)
            upsert_setting(
                session,
                key=f"cloud_context:{project_id}",
                value=config.model_dump_json(),
                commit=False,
            )
            check()
            return config

    def collect(
        self, project_id, identities: tuple[ResourceIdentity, ...]
    ) -> GroundingOutcome:
        with self._transaction(project_id, "collect") as (session, check):
            config = self._configuration(session, project_id)
            if not config.enabled:
                return GroundingOutcome(state="disabled")
            check()
            from cloud.schema import require_snapshot_schema, CloudSnapshotSchemaError

            try:
                require_snapshot_schema(session)
            except CloudSnapshotSchemaError:
                raise CloudContextError("snapshot_storage_unavailable") from None
            check()
            try:
                identities = tuple(
                    ResourceIdentity.model_validate(i) for i in identities
                )
                if len({i.address for i in identities}) != len(identities):
                    raise ValueError("duplicate identity")
                connector = self._connector_factory(config.provider)
                raw = validate_snapshot(
                    connector.collect(
                        identities, project_id=project_id, scope_id=config.scope_id
                    )
                )
                expected = {i.address: i for i in identities}
                if (
                    raw.provider != config.provider
                    or any(read.masked_selector_proofs for read in raw.resources)
                    or raw.project_id != project_id
                    or raw.scope_id != config.scope_id
                    or {r.identity.address: r.identity for r in raw.resources}
                    != expected
                    or raw.read_window_end > self._now()
                ):
                    raise ValueError("observation binding mismatch")
                snapshot = redact_snapshot(
                    raw,
                    mask_accounts=config.mask_accounts,
                    account_identifiers=(raw.scope,),
                )
            except UnknownProviderError:
                raise CloudContextError("unknown_provider") from None
            except UnimplementedProviderError:
                raise CloudContextError("unimplemented_provider") from None
            except Exception:
                raise CloudContextError("invalid_observation") from None
            check()
            from models.repositories.cloud_snapshots import put_snapshot, get_snapshot

            put_snapshot(
                session, snapshot, mask_accounts=config.mask_accounts, now=self._now()
            )
            check()
            retained = get_snapshot(
                session, project_id=project_id, digest=snapshot.digest, now=self._now()
            )
            if retained is None or retained.digest != snapshot.digest:
                raise CloudContextError("snapshot_unavailable")
            snapshot = retained
            check()
            return GroundingOutcome(
                state="snapshot",
                snapshot=snapshot,
                context=snapshot_context(snapshot, now=self._now()),
            )

    def collect_plan(self, project_id, plan, *, limits=None, cancel=None):
        """Bound the caller's wait and fence work that has not begun committing."""
        started = time.monotonic()
        from cloud.aws.client import ExecutionProgress, Limits
        from cloud.collection import CollectionBudget, PlanGroundingOutcome

        if type(project_id) is not int or not 1 <= project_id <= 2**63 - 1:
            raise CloudContextError("invalid_project_scope")
        limits = Limits.model_validate((limits or Limits()).model_dump())
        deadline = started + limits.total_deadline
        cancel = cancel if cancel is not None else Event()
        initially_cancelled = cancel.is_set()
        stopped = Event()
        progress = ExecutionProgress()
        planned = 0
        future = Future()

        def interruption():
            if cancel.is_set():
                return "collection_cancelled"
            if time.monotonic() >= deadline:
                return "collection_deadline"
            return None

        def prepared(count):
            nonlocal planned
            planned = count

        def guard(*, planning=False):
            if (
                stopped.is_set()
                or time.monotonic() >= deadline
                or (cancel.is_set() and not (planning and initially_cancelled))
            ):
                raise _PlanCollectionStopped()

        def unavailable(reason):
            stopped.set()
            progress.close()
            attempted, actual = progress.counts()
            context = snapshot_context(None, now=datetime.now(timezone.utc))
            context.limitations.append(reason)
            return PlanGroundingOutcome(
                state="unavailable",
                project_id=project_id,
                context=context,
                budget=CollectionBudget(
                    planned_calls=planned,
                    attempted_calls=attempted,
                    actual_call_count=actual,
                    call_budget=limits.call_budget,
                    budget_consumed=attempted,
                    elapsed_seconds=time.monotonic() - started,
                    cancelled=cancel.is_set(),
                ),
            )

        def work():
            try:
                guard(planning=True)
                result = self._collect_plan(
                    project_id,
                    plan,
                    limits=limits,
                    cancel=cancel,
                    deadline=deadline,
                    progress=progress,
                    guard=guard,
                    prepared=prepared,
                )
            except BaseException as error:
                future.set_exception(error)
            else:
                future.set_result(result)
            finally:
                _PLAN_COLLECTION_SLOTS.release()

        if not _PLAN_COLLECTION_SLOTS.acquire(blocking=False):
            return unavailable("collection_capacity")
        try:
            context = copy_context()
            Thread(target=context.run, args=(work,), daemon=True).start()
        except BaseException:
            _PLAN_COLLECTION_SLOTS.release()
            raise

        while not future.done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return unavailable("collection_deadline")
            if cancel.is_set() and not initially_cancelled:
                return unavailable("collection_cancelled")
            wait((future,), timeout=min(0.005, remaining))

        try:
            result = future.result()
        except _PlanCollectionStopped:
            return unavailable(interruption() or "collection_deadline")
        except CloudContextError:
            reason = interruption()
            if reason is not None:
                return unavailable(reason)
            raise
        if result is not None and result.state == "disabled":
            return result
        reason = interruption()
        if reason is not None:
            return unavailable(reason)
        if result is None:
            return unavailable("collector_unavailable")
        return result.model_copy(
            update={
                "budget": result.budget.model_copy(
                    update={"elapsed_seconds": time.monotonic() - started}
                )
            }
        )

    def _collect_plan(
        self, project_id, plan, *, limits, cancel, deadline, progress, guard, prepared
    ):
        """Keep the installed authorization UOW and plan secrets on its worker."""
        from cloud.collection import CollectedPlan, PlanGroundingOutcome
        from cloud.reflection import build_manifest, guard_manifest, prepare_reflection
        from cloud.schema import require_snapshot_schema, CloudSnapshotSchemaError

        publishing = False

        def guard_publication():
            if publishing:
                guard()

        with self._transaction(
            project_id, "collect", before_finalize=guard_publication
        ) as (session, check):
            guard(planning=True)
            config = self._configuration(session, project_id)
            if not config.enabled:
                # No snapshot work or authorization side effects have occurred.
                return PlanGroundingOutcome(state="disabled", project_id=project_id)
            try:
                require_snapshot_schema(session)
            except CloudSnapshotSchemaError:
                raise CloudContextError("snapshot_storage_unavailable") from None
            check()
            guard(planning=True)
            if self._plan_collector_factory is None or config.provider != "aws":
                return None
            try:
                collector = self._plan_collector_factory(
                    config.provider, project_id, config.scope_id
                )
                if collector.provider != config.provider:
                    return None
                target = collector.target
            except Exception:
                return None
            check()
            guard(planning=True)
            try:
                original, sensitive_values = prepare_reflection(plan, target=target)
                guard(planning=True)
                approved = build_manifest(original, target=target)
                approved = guard_manifest(approved, target=target, resources=original)
            except _PlanCollectionStopped:
                raise
            except Exception:
                raise CloudContextError("invalid_reflection_scope") from None
            prepared(approved.planned_calls)
            check()
            guard()
            try:
                # Leave time for aggregation, retention, and the final authority
                # check even when a later provider call hangs.
                provider_cutoff = deadline - min(1.0, limits.total_deadline / 4)
                collected = CollectedPlan.model_validate(
                    collector.collect_manifest(
                        approved,
                        resources=original,
                        project_id=project_id,
                        scope_id=config.scope_id,
                        limits=limits,
                        cancel=cancel,
                        deadline=provider_cutoff,
                        progress=progress,
                        sensitive_values=sensitive_values,
                    )
                )
                guard()
                raw = validate_snapshot(collected.snapshot)
                raw_identities = {r.identity.address: r.identity for r in raw.resources}
                expected_identities = {r.identity.address: r.identity for r in original}
                approved_addresses = {
                    address: address for address in expected_identities
                }
                if raw_identities != expected_identities:
                    # Match the collector's privacy pass against the approved
                    # identities, without trusting a raw address map from it.
                    identity_snapshot = build_snapshot(
                        **raw.model_dump(exclude={"digest", "partial", "resources"}),
                        resources=tuple(
                            ResourceRead(identity=identity, status=ReadStatus.READ)
                            for identity in expected_identities.values()
                        ),
                    )
                    screened_identities = redact_snapshot(
                        identity_snapshot,
                        mask_accounts=False,
                        sensitive_values=sensitive_values,
                        address_map_out=approved_addresses,
                    )
                    expected_identities = {
                        row.identity.address: row.identity
                        for row in screened_identities.resources
                    }
                allowed_denials = {
                    (approved_addresses[entry.address], entry.capability)
                    for entry in approved.entries
                }
                denials = {
                    (item.address, item.capability)
                    for item in collected.permission_denials
                }
                if (
                    raw.provider != config.provider
                    or raw.project_id != project_id
                    or raw.scope_id != config.scope_id
                    or raw.scope != target.account_id
                    or raw.regions != target.regions
                    or raw_identities != expected_identities
                    or raw.read_window_end > self._now()
                    or collected.budget.planned_calls != approved.planned_calls
                    or collected.budget.call_budget != limits.call_budget
                    or (
                        collected.budget.attempted_calls,
                        collected.budget.actual_call_count,
                    )
                    != progress.counts()
                    or not denials <= allowed_denials
                    or len(denials) != len(collected.permission_denials)
                    or len(denials) > collected.budget.actual_call_count
                ):
                    raise ValueError("observation binding mismatch")
                retained_addresses: dict[str, str] = {}
                snapshot = redact_snapshot(
                    raw,
                    mask_accounts=config.mask_accounts,
                    sensitive_values=sensitive_values,
                    account_identifiers=(target.account_id,),
                    address_map_out=retained_addresses,
                )
                if any(read.masked_selector_proofs for read in raw.resources):
                    raise ValueError("provider_supplied_identity_proof")
                if config.mask_accounts:
                    from services.cloud_identity_service import bind_masked_selectors

                    snapshot = bind_masked_selectors(
                        session, raw, snapshot, retained_addresses
                    )
            except _PlanCollectionStopped:
                raise
            except Exception:
                raise CloudContextError("invalid_observation") from None
            check()
            guard()
            from models.repositories.cloud_snapshots import put_snapshot, get_snapshot

            publishing = True
            put_snapshot(
                session, snapshot, mask_accounts=config.mask_accounts, now=self._now()
            )
            check()
            guard()
            retained = get_snapshot(
                session, project_id=project_id, digest=snapshot.digest, now=self._now()
            )
            if retained is None or retained.digest != snapshot.digest:
                raise CloudContextError("snapshot_unavailable")
            check()
            guard()
            return PlanGroundingOutcome(
                state="snapshot",
                project_id=project_id,
                snapshot=retained,
                context=snapshot_context(retained, now=self._now()),
                budget=collected.budget,
                permission_denials=tuple(
                    item.model_copy(
                        update={"address": retained_addresses[item.address]}
                    )
                    for item in collected.permission_denials
                ),
            )

    def get_snapshot(self, project_id, digest):
        with self._transaction(project_id, "read") as (session, check):
            from models.repositories.cloud_snapshots import get_snapshot

            result = get_snapshot(
                session, project_id=project_id, digest=digest, now=self._now()
            )
            check()
            return result

    def purge_expired(self, project_id):
        with self._transaction(project_id, "purge") as (session, check):
            from models.repositories.cloud_snapshots import purge_expired_snapshots

            check()
            return purge_expired_snapshots(
                session, project_id=project_id, now=self._now()
            )

    @contextmanager
    def admit_evidence(
        self,
        project_id,
        digest,
        *,
        before_finalize: Callable[[LiveContextSnapshot], None] | None = None,
    ) -> Iterator[_EvidenceAdmission]:
        def check_finalization():
            before_finalize(snapshot)

        with self._transaction(
            project_id,
            "admit",
            before_finalize=check_finalization if before_finalize is not None else None,
        ) as (session, check):
            config = self._configuration(session, project_id)
            if not config.enabled:
                raise CloudContextError("grounding_disabled")
            from models.repositories.cloud_snapshots import get_snapshot

            snapshot = get_snapshot(
                session, project_id=project_id, digest=digest, now=self._now()
            )
            if snapshot is None:
                raise CloudContextError("snapshot_unavailable")
            if (
                snapshot.scope_id != config.scope_id
                or snapshot.provider != config.provider
            ):
                raise CloudContextError("snapshot_scope_changed")
            check()
            admission = _EvidenceAdmission(self, session, project_id, snapshot, check)
            try:
                yield admission
                admission._verify_publication()
                retained = get_snapshot(
                    session, project_id=project_id, digest=digest, now=self._now()
                )
                if retained is None or retained.digest != snapshot.digest:
                    raise CloudContextError("snapshot_unavailable")
                check()
                if before_finalize is not None:
                    check_finalization()
            finally:
                admission._active = False


# Only direct placement fields can identify the observed resource's network.
# Reverse lookups can contain the placements of other resources.
_NETWORK_PLACEMENT = re.compile(
    r"(?:instance\.Reservations\.0\.Instances\.0|"
    r"eni\.NetworkInterfaces\.0|subnet\.Subnets\.0)\.(?:VpcId|SubnetId)|"
    r"(?:security_group\.SecurityGroups\.0|route_table\.RouteTables\.0|"
    r"vpc\.Vpcs\.0|lb\.LoadBalancers\.0|target_group\.TargetGroups\.0)\.VpcId|"
    r"ecs_service\.services\.0\.networkConfiguration\.awsvpcConfiguration\.subnets\.\d+|"
    r"eks_cluster\.cluster\.resourcesVpcConfig\.subnetIds\.\d+"
)


def _graph_tag_signals(
    read, facts, account_environment=None, network_environments=None
):
    from analysis.divergence import _live_tags
    from services.content_security import REDACTED

    observed = [
        (key, value)
        for key, (_, value) in _live_tags(facts, read.identity.resource_type).items()
    ]
    if read.identity.resource_type == "aws_ecs_cluster":
        for path, key in facts.items():
            if re.fullmatch(r"ecs_cluster\.clusters\.0\.tags\.\d+\.key", path):
                observed.append((key, facts.get(path[:-3] + "value")))

    def select(tags, names):
        return sorted(
            {
                value.strip()
                for key, value in tags
                if isinstance(key, str)
                and key.casefold() in names
                and isinstance(value, str)
                and value.strip()
                and REDACTED not in value
                and "[MASKED_ACCOUNT]" not in value
                and len(value) <= 256
                and all(c.isprintable() for c in value)
            }
        )

    env = {"env", "environment"}
    owner = {"owner", "team"}
    from analysis.grounded_environment import classify_grounded_environment

    live = select(observed, env)
    if account_environment:
        live.append(account_environment)
    if network_environments:
        for name, value in facts.items():
            if isinstance(value, str) and _NETWORK_PLACEMENT.fullmatch(name):
                label = network_environments.get((read.identity.region, value))
                if label:
                    live.append(label)
    return {
        "live_owners": select(observed, owner),
        "environment": classify_grounded_environment((), live),
    }


def liveness_freshness(
    observed_at: datetime, now: datetime, *, complete: bool | None
) -> ContextSourceFreshness:
    age = now - observed_at
    if age < timedelta(0):
        return "unknown"
    if age > DEFAULT_SNAPSHOT_STALE_AFTER:
        return "stale"
    if complete is None:
        return "unknown"
    return "current" if complete else "incomplete"


def _node_liveness(snapshot, read, facts, now):
    source_ref = f"live_state://{snapshot.project_id}/{snapshot.digest}"
    stamps = {stamp.capability: stamp for stamp in read.call_observations}

    def fact(name, value, path):
        capability = path.partition(".")[0]
        stamp = stamps.get(capability)
        # Snapshots retained before call provenance use the enclosing read window.
        observed = stamp.observed_at if stamp else snapshot.read_window_end
        complete = stamp.complete if stamp else read.status == ReadStatus.READ
        return {
            "name": name,
            "value": value,
            "source": f"{source_ref}#{read.identity.address}:{path}",
            "observed_at": observed.isoformat(),
            "observation_complete": complete,
            "freshness_status": liveness_freshness(observed, now, complete=complete)
            if value is not None
            else "missing",
        }

    count_path = "instance.Reservations.0.Instances.0.State.Name"
    instance_state = facts.get(count_path)
    count = None
    if instance_state in {
        "running",
        "pending",
        "shutting-down",
        "terminated",
        "stopping",
        "stopped",
    }:
        count = int(instance_state == "running")
    for path in (
        "ecs_service.services.0.runningCount",
        "ecs_cluster.clusters.0.runningTasksCount",
    ):
        if type(facts.get(path)) is int and facts[path] >= 0:
            count, count_path = facts[path], path
            break
    zones = []
    activity = []
    for path, value in facts.items():
        if not isinstance(value, str):
            continue
        if re.fullmatch(
            r"instance\.Reservations\.0\.Instances\.0\.Placement\.AvailabilityZone|"
            r"lb\.LoadBalancers\.0\.AvailabilityZones\.\d+\.ZoneName|"
            r"asg\.AutoScalingGroups\.0\.Instances\.\d+\.AvailabilityZone|"
            r"db\.DBInstances\.0\.AvailabilityZone|subnet\.Subnets\.0\.AvailabilityZone|"
            r"volume\.Volumes\.0\.AvailabilityZone",
            path,
        ) and re.fullmatch(r"[a-z0-9-]+", value):
            zones.append((path, value))
        elif path == "queue.Attributes.LastModifiedTimestamp" and re.fullmatch(
            r"[0-9]{1,11}", value
        ):
            event = datetime.fromtimestamp(int(value), tz=timezone.utc)
            stamp = stamps.get("queue")
            if event <= (stamp.observed_at if stamp else snapshot.read_window_end):
                activity.append((event, path))
        elif re.fullmatch(
            r"(?:db_snapshots\.DBSnapshots|db_cluster_snapshots\.DBClusterSnapshots)\.\d+\.SnapshotCreateTime|"
            r"(?:snapshot|volume_snapshots)\.Snapshots\.\d+\.StartTime",
            path,
        ):
            try:
                observed_event = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
            stamp = stamps.get(path.partition(".")[0])
            observed = stamp.observed_at if stamp else snapshot.read_window_end
            if observed_event.tzinfo is not None and observed_event <= observed:
                activity.append((observed_event, path))
    latest = max(activity) if activity else None
    return [
        fact(
            "running_count", count, count_path if count is not None else "running_count"
        ),
        fact(
            "availability_zone_spread",
            sorted({value for _, value in zones}) if zones else None,
            re.sub(r"\.\d+\.", ".[].", zones[0][0])
            if zones
            else "availability_zone_spread",
        ),
        fact(
            "last_observed_activity",
            latest[0].isoformat() if latest else None,
            latest[1] if latest else "last_observed_activity",
        ),
    ]


def enrich_graph_services(
    snapshot: LiveContextSnapshot,
    services: list[dict],
    *,
    now: datetime | None = None,
    configuration: CloudProjectConfiguration | None = None,
) -> None:
    """Attach only signals from each observed node's own bounded snapshot read."""
    if snapshot.provider != "aws":
        raise ValueError("AWS node attribution requires an AWS snapshot")
    comparison_time = _utc(now or datetime.now(timezone.utc))
    labels = None
    if configuration is not None:
        if (
            not configuration.enabled
            or configuration.provider != snapshot.provider
            or configuration.project_id != snapshot.project_id
            or configuration.scope_id != snapshot.scope_id
        ):
            raise CloudContextError("snapshot_scope_changed")
        labels = configuration.environment_labels
    network_environments = (
        {(n.region, n.network_id): n.environment for n in labels.networks}
        if labels
        else {}
    )
    by_address = {read.identity.address: read for read in snapshot.resources}
    for service in services:
        read = by_address.get(service["id"])
        if read is None or read.status not in {ReadStatus.READ, ReadStatus.PARTIAL}:
            continue
        facts = {fact.name: fact.value for fact in read.facts}
        service.update(
            _graph_tag_signals(
                read,
                facts,
                labels.account_environment if labels else None,
                network_environments,
            )
        )
        service["liveness"] = _node_liveness(snapshot, read, facts, comparison_time)
