"""AWS change sets preserve projection completeness and the import contract."""

from datetime import datetime, timedelta, timezone
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_services.test_analysis_cloud_grounding import CloudBudgetFixture

from cloud.base import ResourceIdentity, ResourceRead, SnapshotFact, build_snapshot
from services.topology_service import (
    TOPOLOGY_SOURCE_REGISTRY,
    _build_payload_from_change_set,
    _build_topology_status,
    import_topology_source,
    load_topology,
)


class AwsTopologySourceTests(unittest.TestCase):
    def test_partial_import_exposes_each_resource_outcome(self):
        now = datetime.now(timezone.utc)
        resources = tuple(
            ResourceRead(
                identity=ResourceIdentity(
                    address=f"aws_instance.{status}",
                    resource_type="aws_instance",
                    physical_id=f"i-{index:017x}",
                ),
                status=status,
                cause=None if status == "read" else "limited",
                facts=()
                if status == "unknown"
                else (
                    SnapshotFact(
                        name="instance.Reservations.0.Instances.0.InstanceId",
                        value=f"i-{index:017x}",
                    ),
                    SnapshotFact(
                        name="instance.Reservations.0.Instances.0.State.Name",
                        value="running",
                    ),
                ),
            )
            for index, status in enumerate(("read", "partial", "unknown"), start=1)
        )
        snapshot = build_snapshot(
            provider="aws",
            project_id=1,
            scope="fixture",
            scope_id="fixture",
            resources=resources,
            read_window_start=now,
            read_window_end=now,
        )
        result = TOPOLOGY_SOURCE_REGISTRY["aws"](snapshot)
        self.assertEqual(result.operation, "replace")
        payload = _build_payload_from_change_set(
            change_set=result,
            source_type="aws",
            source_ref=snapshot.digest,
        )
        status = _build_topology_status(
            payload, path=Path("synthetic.json"), exists=False
        )
        self.assertFalse(status.blocking_errors)
        payload = status.payload
        self.assertIsNotNone(payload)
        observed = next(
            node for node in payload["services"] if node["id"] == "aws_instance.read"
        )
        running = next(
            fact for fact in observed["liveness"] if fact["name"] == "running_count"
        )
        self.assertEqual(running["value"], 1)
        self.assertIn(snapshot.digest, running["source"])
        metadata = payload["metadata"]["import"]
        self.assertEqual(metadata["source_ref"], snapshot.digest)
        self.assertEqual(metadata["source_type"], "aws")
        for outcome, address in (
            ("accepted_resources", "aws_instance.read"),
            ("partially_parsed_resources", "aws_instance.partial"),
            ("skipped_resources", "aws_instance.unknown"),
        ):
            self.assertEqual(
                [row["resource_ref"] for row in metadata[outcome]], [address]
            )
        self.assertTrue(metadata["warnings"])
        self.assertCountEqual(
            [s["id"] for s in payload["services"]],
            ["aws_instance.read", "aws_instance.partial"],
        )

    def test_unbound_reference_cannot_read_a_snapshot(self):
        result = TOPOLOGY_SOURCE_REGISTRY["aws"]("0" * 64)
        self.assertEqual(result.operation, "noop")
        self.assertTrue(result.warnings)


class AuthorizedAwsImportTests(CloudBudgetFixture):
    def test_retained_snapshot_reaches_the_shared_report_without_new_reads(self):
        from api.schemas import BlastRadiusData
        from analysis.blast_radius import compute_blast_radius
        from services.intake_service import build_parse_batch

        snapshot = self.collect().snapshot
        self.sdk.reset_mock()
        result = import_topology_source(
            "aws", snapshot.digest, project_id=self.project.id
        )
        self.assertTrue(result.applied, result.warnings)
        payload, warning = load_topology(project_id=self.project.id)
        self.assertEqual(payload["metadata"]["import"]["source_ref"], snapshot.digest)
        self.assertEqual(
            datetime.fromisoformat(payload["updated_at"].replace("Z", "+00:00")),
            snapshot.read_window_end,
        )
        changes = build_parse_batch(self.files).files[0].changes
        blast = compute_blast_radius(changes, payload, warning)
        public = BlastRadiusData.model_validate(blast.model_dump()).model_dump(
            mode="json"
        )
        self.assertEqual(public["unmatched_resources"], [])
        (node,) = public["affected"]
        self.assertEqual(node["service_id"], snapshot.resources[0].identity.address)
        running = next(
            fact for fact in node["liveness"] if fact["name"] == "running_count"
        )
        self.assertEqual(running["value"], 1)
        self.assertIn(snapshot.digest, running["source"])
        self.assertIn("environment", node)
        self.sdk.create_client.assert_not_called()

    def test_missing_and_foreign_imports_preserve_active_graph_but_disabling_hides_it(
        self,
    ):
        from services.project_service import create_project

        snapshot = self.collect().snapshot

        def apply(ref):
            return import_topology_source("aws", ref, project_id=self.project.id)

        self.assertTrue(apply(snapshot.digest).applied)
        before, _ = load_topology(project_id=self.project.id)
        other = create_project(project_key="other", display_name="Other")
        self.assertFalse(
            import_topology_source("aws", snapshot.digest, project_id=other.id).applied
        )
        for ref in ("invalid", "f" * 64):
            self.assertFalse(apply(ref).applied)
        self.assertEqual(load_topology(project_id=self.project.id)[0], before)
        self.cloud.configure(self.project.id, enabled=False)
        self.assertFalse(apply(snapshot.digest).applied)
        payload, warning = load_topology(project_id=self.project.id)
        self.assertIsNone(payload)
        self.assertIn("scope", warning)

    def test_workspace_grant_alone_cannot_resolve_project_snapshot(self):
        from services.project_service import (
            TrustedAuthorizationError,
            create_workspace,
            guard_project,
        )

        snapshot = self.collect().snapshot
        workspace = create_workspace(
            project_key="budget", workspace_key="west", display_name="West"
        )

        def workspace_only(
            session, project_id, workspace_id=None, capability="report.read", **kwargs
        ):
            if workspace_id is None and capability == "report.read":
                raise TrustedAuthorizationError()
            return guard_project(
                session, project_id, workspace_id, capability, **kwargs
            )

        with (
            patch(
                "services.topology_service.guard_project", side_effect=workspace_only
            ),
            patch("models.repositories.cloud_snapshots.get_snapshot") as read,
        ):
            with self.assertRaises(TrustedAuthorizationError):
                import_topology_source(
                    "aws",
                    snapshot.digest,
                    project_id=self.project.id,
                    workspace_id=workspace.id,
                )
            read.assert_not_called()

    def test_reciprocal_security_groups_import_and_traverse_once(self):
        from analysis.blast_radius import compute_blast_radius
        from models.repositories.cloud_snapshots import put_snapshot
        from services.project_service import authorized_session
        import json
        from parsers.terraform_parser import parse_terraform
        from tests.test_cloud.test_reflection import plan

        original = self.collect().snapshot
        groups = ("sg-aaaaaaaa", "sg-bbbbbbbb")
        reads = tuple(
            ResourceRead(
                identity=ResourceIdentity(
                    address=f"aws_security_group.{idx}",
                    resource_type="aws_security_group",
                    physical_id=group,
                    region="us-east-1",
                ),
                status="read",
                facts=(
                    SnapshotFact(
                        name="security_group.SecurityGroups.0.IpPermissions.0.UserIdGroupPairs.0.GroupId",
                        value=groups[1 - idx],
                    ),
                ),
            )
            for idx, group in enumerate(groups)
        )
        snapshot = build_snapshot(
            provider="aws",
            project_id=self.project.id,
            scope=original.scope,
            scope_id=original.scope_id,
            read_window_start=original.read_window_start,
            read_window_end=original.read_window_end,
            resources=reads,
        )
        with authorized_session() as session:
            put_snapshot(session, snapshot, mask_accounts=True)
        imported = import_topology_source(
            "aws", snapshot.digest, project_id=self.project.id
        )
        self.assertTrue(imported.applied, imported.warnings)
        payload, warning = load_topology(project_id=self.project.id)
        raw = plan("aws_security_group", {"id": groups[0]})
        raw["resource_changes"][0]["address"] = reads[0].identity.address
        change = parse_terraform("plan.json", json.dumps(raw).encode())[0]
        impact = compute_blast_radius([change], payload, warning)
        self.assertEqual((impact.direct_count, impact.transitive_count), (1, 1))
        self.assertEqual(impact.unmatched_resources, [])

    def test_reconfiguring_scope_hides_old_graph_until_new_authorized_import(self):
        original = self.collect().snapshot
        self.assertTrue(
            import_topology_source(
                "aws", original.digest, project_id=self.project.id
            ).applied
        )
        new_config = self.cloud.configure(self.project.id, enabled=True, provider="aws")
        self.assertNotEqual(original.scope_id, new_config.scope_id)
        self.assertIsNone(load_topology(project_id=self.project.id)[0])
        self.assertFalse(
            import_topology_source(
                "aws", original.digest, project_id=self.project.id
            ).applied
        )
        replacement = self.collect().snapshot
        self.assertTrue(
            import_topology_source(
                "aws", replacement.digest, project_id=self.project.id
            ).applied
        )
        payload, _ = load_topology(project_id=self.project.id)
        self.assertEqual(
            payload["metadata"]["import"]["source_ref"], replacement.digest
        )

    def test_all_skipped_snapshot_reports_changes_unmatched_on_initial_and_subsequent_import(
        self,
    ):
        from analysis.blast_radius import compute_blast_radius
        from services.intake_service import build_parse_batch

        changes = build_parse_batch(self.files).files[0].changes
        unavailable = self.collect(failed=True).snapshot
        active = self.collect().snapshot
        for digest in (unavailable.digest, active.digest, unavailable.digest):
            result = import_topology_source("aws", digest, project_id=self.project.id)
            self.assertTrue(result.applied, result.warnings)
            payload, warning = load_topology(project_id=self.project.id)
            self.assertEqual(payload["metadata"]["import"]["source_ref"], digest)
            impact = compute_blast_radius(changes, payload, warning)
            if digest == unavailable.digest:
                self.assertEqual(
                    [change.resource_id for change in changes],
                    impact.unmatched_resources,
                )
                self.assertEqual(impact.direct_count, 0)
                self.assertIn("no topology mapping", impact.warning)
                self.assertTrue(result.skipped_resources)
            else:
                self.assertEqual(impact.direct_count, 1)

    def _submit(self, client):
        def build(files, **kwargs):
            return self.real_build(
                files,
                include_narrative=False,
                allow_llm_assistance=False,
                include_incident_context=False,
                **kwargs,
            )

        with patch(
            "services.analysis_service.build_analysis_artifacts", side_effect=build
        ):
            result = client.post(
                "/api/v1/analyses",
                data={"project_id": str(self.project.id)},
                files={"files": ("plan.json", self.raw_plan, "application/json")},
            )
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["data"]

    def test_rotation_only_affects_new_analyses(self):
        from fastapi.testclient import TestClient
        from app import create_app

        snapshot = self.collect().snapshot
        self.assertTrue(
            import_topology_source(
                "aws", snapshot.digest, project_id=self.project.id
            ).applied
        )
        with TestClient(create_app()) as client:
            previous = self._submit(client)
            before = previous["blast_radius"]["affected"]
            self.assertEqual(len(before), 1)
            self.cloud.configure(self.project.id, enabled=True, provider="aws")
            self.assertEqual(self._submit(client)["blast_radius"]["affected"], [])
            history = client.get(
                f"/api/v1/analyses/{previous['persisted_report']['id']}"
            )
            self.assertEqual(history.status_code, 200, history.text)
            self.assertEqual(history.json()["data"]["blast_radius"]["affected"], before)

    def test_expired_and_purged_unheld_imports_degrade_without_failing_new_reports(
        self,
    ):
        from fastapi.testclient import TestClient
        from app import create_app
        from models.repositories.cloud_snapshots import put_snapshot
        from services.project_service import authorized_session

        current = self.collect().snapshot
        at = current.read_window_end - timedelta(days=8)
        old = build_snapshot(
            provider="aws",
            project_id=self.project.id,
            scope=current.scope,
            scope_id=current.scope_id,
            regions=current.regions,
            resources=tuple(
                read.model_copy(update={"call_observations": ()})
                for read in current.resources
            ),
            read_window_start=at,
            read_window_end=at,
        )
        with authorized_session() as session:
            put_snapshot(session, old, mask_accounts=True)
        with patch("models.repositories.cloud_snapshots._wall_now", return_value=at):
            self.assertTrue(
                import_topology_source(
                    "aws", old.digest, project_id=self.project.id
                ).applied
            )
            self.assertIsNotNone(load_topology(project_id=self.project.id)[0])

        with TestClient(create_app()) as client:
            self.assertIsNone(load_topology(project_id=self.project.id)[0])
            expired = self._submit(client)
            self.assertEqual(expired["blast_radius"]["affected"], [])
            self.assertEqual(self.cloud.purge_expired(self.project.id), 1)
            purged = self._submit(client)
            self.assertEqual(purged["blast_radius"]["affected"], [])
