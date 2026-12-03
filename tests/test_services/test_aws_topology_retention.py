"""Atomic provenance holds for reports generated from an imported AWS topology."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cloud.base import build_snapshot
from models.repositories.cloud_snapshots import put_snapshot
from services.project_service import authorized_session
from services.report_service import fetch_analysis_report, remove_analysis_report
from services.topology_service import import_topology_source
from tests.test_services.test_analysis_cloud_grounding import CloudBudgetFixture


class TopologyRetentionTests(CloudBudgetFixture):
    def submit(self, *, during_build=None, digest=None):
        def build(files, **kwargs):
            artifacts = self.real_build(
                files,
                include_narrative=False,
                allow_llm_assistance=False,
                include_incident_context=False,
                **kwargs,
            )
            if during_build:
                during_build()
            return artifacts

        with patch(
            "services.analysis_service.build_analysis_artifacts", side_effect=build
        ):
            return self.real_analyze(
                [("plan.json", self.artifact.read_bytes())],
                project_id=self.project.id,
                snapshot_digest=digest,
            )

    def test_hold_survives_expiration_and_is_released_on_report_deletion(self):
        source = self.collect().snapshot
        old = datetime.now(timezone.utc) - timedelta(days=8)
        snapshot = build_snapshot(
            **{
                **source.model_dump(
                    exclude={"digest", "read_window_start", "read_window_end"}
                ),
                "resources": tuple(
                    read.model_copy(update={"call_observations": ()})
                    for read in source.resources
                ),
                "read_window_start": old,
                "read_window_end": old,
            }
        )
        with authorized_session() as session:
            put_snapshot(session, snapshot, mask_accounts=True)
        # Publish as of the original observation's valid retention window. The
        # actual database clock already permits a purge after the hold is released.
        with patch(
            "models.repositories.cloud_snapshots._wall_now",
            return_value=old + timedelta(seconds=1),
        ):
            self.assertTrue(
                import_topology_source(
                    "aws", snapshot.digest, project_id=self.project.id
                ).applied
            )
            result = self.submit()
        report_id = result.persisted_report["id"]
        self.assertEqual(self.cloud.purge_expired(self.project.id), 0)
        self.assertEqual(
            self.cloud.get_snapshot(self.project.id, snapshot.digest), snapshot
        )
        record = fetch_analysis_report(report_id, project_id=self.project.id)
        (pin,) = [
            e for e in record["evidence_items"] if e["source_type"] == "live_state"
        ]
        self.assertEqual(
            pin["source_ref"], f"live_state://{self.project.id}/{snapshot.digest}"
        )
        self.assertTrue(
            any(
                pin["evidence_id"] in f["evidence_refs"]
                for f in record["findings"]
                if f["category"] == "topology_provenance"
            )
        )
        self.assertTrue(remove_analysis_report(report_id))
        self.assertEqual(self.cloud.purge_expired(self.project.id), 1)
        self.assertIsNone(self.cloud.get_snapshot(self.project.id, snapshot.digest))

    def test_source_or_scope_changes_before_publication_roll_back(self):
        from models.database import SessionLocal
        from models.tables import AnalysisReport
        from services.analysis_service import AnalysisPersistenceError

        for change in ("reimport", "rotate", "disable"):
            with self.subTest(change=change):
                snapshot = self.collect().snapshot
                self.assertTrue(
                    import_topology_source(
                        "aws", snapshot.digest, project_id=self.project.id
                    ).applied
                )

                def replace_import():
                    digest = self.collect().snapshot.digest
                    self.assertTrue(
                        import_topology_source(
                            "aws", digest, project_id=self.project.id
                        ).applied
                    )

                during_build = (
                    replace_import
                    if change == "reimport"
                    else lambda: self.cloud.configure(
                        self.project.id,
                        enabled=change == "rotate",
                        provider="aws" if change == "rotate" else None,
                    )
                )
                with self.assertRaises(AnalysisPersistenceError):
                    self.submit(during_build=during_build)
                with SessionLocal() as session:
                    self.assertEqual(session.query(AnalysisReport).count(), 0)

    def test_topology_and_comparison_admit_same_or_distinct_observations(self):
        from tests.test_services.test_plan_reality_divergence import (
            PlanRealityDivergenceTests,
        )

        for same in (False, True):
            with self.subTest(same=same):
                comparison = PlanRealityDivergenceTests.observation(self)
                topology = comparison if same else self.collect().snapshot.digest
                self.assertTrue(
                    import_topology_source(
                        "aws", topology, project_id=self.project.id
                    ).applied
                )
                result = self.submit(digest=comparison)
                live = [
                    item
                    for item in result.persisted_report["evidence_items"]
                    if item["source_type"] == "live_state"
                ]
                reference = f"live_state://{self.project.id}/"
                self.assertTrue(
                    any(e["source_ref"] == reference + topology for e in live)
                )
                self.assertTrue(
                    any(
                        e["source_ref"].startswith(reference + comparison + "#")
                        for e in live
                    )
                )

    def test_unimported_digest_cannot_mint_a_topology_hold(self):
        from services.cloud_context_service import CloudContextError
        from services.divergence_service import divergence_admission

        imported = self.collect().snapshot.digest
        unimported = self.collect().snapshot.digest
        self.assertNotEqual(imported, unimported)
        self.assertTrue(
            import_topology_source("aws", imported, project_id=self.project.id).applied
        )
        with divergence_admission(self.project.id, unimported) as admission:
            with self.assertRaisesRegex(CloudContextError, "topology_source_changed"):
                admission._topology_reference(
                    unimported, None, "wrong-source", admission.session
                )
            self.assertEqual(
                admission.claim_ids_for_publication([]), (frozenset(), frozenset())
            )

    def test_direct_persistence_requires_topology_admission(self):
        from services.cloud_context_service import CloudContextError
        from services.report_service import persist_analysis_report

        imported = self.collect().snapshot.digest
        self.assertTrue(
            import_topology_source("aws", imported, project_id=self.project.id).applied
        )
        artifacts = self.real_build(
            self.files,
            project_id=self.project.id,
            include_narrative=False,
            allow_llm_assistance=False,
            include_incident_context=False,
        )
        with self.assertRaisesRegex(CloudContextError, "invalid_topology_publication"):
            persist_analysis_report(
                artifacts.parse_batch,
                artifacts.assessment,
                artifacts.narrative,
                blast_radius=artifacts.blast_radius,
                project_id=self.project.id,
            )

    def test_expiry_before_publication_does_not_resurrect_unheld_snapshot(self):
        from models.database import SessionLocal
        from models.tables import AnalysisReport
        from services.analysis_service import AnalysisPersistenceError

        snapshot = self.collect().snapshot
        self.assertTrue(
            import_topology_source(
                "aws", snapshot.digest, project_id=self.project.id
            ).applied
        )
        clock = [snapshot.read_window_end + timedelta(seconds=1)]

        def expire():
            clock[0] += timedelta(days=8)

        with patch(
            "models.repositories.cloud_snapshots._wall_now",
            side_effect=lambda now=None: clock[0],
        ):
            with self.assertRaises(AnalysisPersistenceError):
                self.submit(during_build=expire)
            self.assertIsNone(self.cloud.get_snapshot(self.project.id, snapshot.digest))
        with SessionLocal() as session:
            self.assertEqual(session.query(AnalysisReport).count(), 0)

    def test_mismatched_node_fact_reference_rolls_back_admitted_publication(self):
        from models.database import SessionLocal
        from models.tables import AnalysisReport
        from services.analysis_service import AnalysisPersistenceError

        snapshot = self.collect().snapshot
        import_topology_source("aws", snapshot.digest, project_id=self.project.id)

        def build(files, **kwargs):
            artifacts = self.real_build(
                files,
                include_narrative=False,
                allow_llm_assistance=False,
                include_incident_context=False,
                **kwargs,
            )
            fact = artifacts.blast_radius.affected[0].liveness[0]
            fact.source = fact.source.replace(snapshot.digest, "0" * 64)
            return artifacts

        with patch(
            "services.analysis_service.build_analysis_artifacts", side_effect=build
        ):
            with self.assertRaises(AnalysisPersistenceError):
                self.real_analyze(self.files, project_id=self.project.id)
        with SessionLocal() as session:
            self.assertEqual(session.query(AnalysisReport).count(), 0)

    def test_import_during_scoring_preserves_one_topology_observation(self):
        from services import analysis_service

        snapshot = self.collect().snapshot
        evaluate = analysis_service.evaluate_parse_batch

        def import_then_score(*args, **kwargs):
            imported = import_topology_source(
                "aws", snapshot.digest, project_id=self.project.id
            )
            self.assertTrue(imported.applied)
            return evaluate(*args, **kwargs)

        with patch.object(
            analysis_service, "evaluate_parse_batch", side_effect=import_then_score
        ):
            first = self.submit()
        second = self.submit()
        for result, expected in ((first, False), (second, True)):
            with self.subTest(used_aws=expected):
                report = fetch_analysis_report(
                    result.persisted_report["id"], project_id=self.project.id
                )
                radius = report["blast_radius"]
                self.assertEqual(radius["context_source"]["type"] == "aws", expected)
                sources = result.assessment.context_completeness.context_sources
                self.assertEqual(
                    any(s.source_id.startswith("topology:aws:") for s in sources),
                    expected,
                )
                self.assertEqual(
                    any(
                        e["source_type"] == "live_state"
                        for e in report["evidence_items"]
                    ),
                    expected,
                )
                if expected:
                    self.assertEqual(radius["context_source"]["ref"], snapshot.digest)
