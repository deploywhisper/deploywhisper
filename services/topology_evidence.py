"""Admit the retained source of an imported topology during report publication."""

from __future__ import annotations

from contextlib import contextmanager
from uuid import uuid4

from evidence.models import Finding
from services.cloud_context_service import (
    CloudContextService,
    _EvidenceAdmission,
)
from services.project_service import (
    authorized_session,
    guard_project,
    resolve_workspace_reference,
)


@contextmanager
def topology_publication(
    project_id, workspace_id, workspace_key, digest, admission=None
):
    """Bind only the workspace's imported digest, without exposing project observations."""
    with authorized_session() as session:
        workspace = resolve_workspace_reference(
            project_id=project_id,
            workspace_id=workspace_id,
            workspace_key=workspace_key,
        )
        workspace_id = workspace.id if workspace else None

        def check():
            guard_project(
                session, project_id, workspace_id, "topology.read", mutation=False
            )
            guard_project(
                session, project_id, workspace_id, "analysis.submit", mutation=True
            )

        check()
        # A simultaneous divergence comparison may reference a different digest.
        # Both sets of live evidence must be verified by the one outer admission.
        owns_admission = admission is None
        if owns_admission:
            admission = _EvidenceAdmission(
                CloudContextService(), session, project_id, None, check
            )
        try:
            finding_id = f"topology-{uuid4().hex}"
            evidence = admission._topology_reference(
                digest, workspace_id, finding_id, session
            )
            finding = Finding(
                finding_id=finding_id,
                analysis_id=0,
                title="AWS topology observation",
                description="The blast-radius analysis used this retained AWS observation.",
                category="topology_provenance",
                severity="low",
                deterministic=True,
                confidence=1,
                evidence_refs=[evidence.evidence_id],
            )
            yield admission, finding, evidence
            if owns_admission:
                admission._verify_publication()
            check()
        finally:
            if owns_admission:
                admission._active = False
