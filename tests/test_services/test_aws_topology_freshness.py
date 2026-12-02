"""Observation age is shared by report confidence, blast radius and stale limitations."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from analysis.blast_radius import compute_blast_radius
from services.analysis_service import _topology_context_source
from services.topology_service import import_topology_source
from tests.test_cloud.test_reflection import plan
from tests.test_services.test_analysis_cloud_grounding import CloudBudgetFixture


class AwsTopologyFreshnessTests(CloudBudgetFixture):
    def test_two_hour_old_observation_lowers_report_confidence_and_impact_state(self):
        proposal = plan(values={"id": "i-abcdef12345678901"})
        files = [("plan.json", json.dumps(proposal).encode())]
        observed = self.cloud.collect_plan(self.project.id, proposal).snapshot
        self.assertTrue(
            import_topology_source(
                "aws", observed.digest, project_id=self.project.id
            ).applied
        )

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
            current = self.real_analyze(files, project_id=self.project.id)

            class TwoHoursLater(datetime):
                @classmethod
                def now(cls, tz=None):
                    return (observed.read_window_end + timedelta(hours=2)).astimezone(
                        tz
                    )

            with patch("services.analysis_service.datetime", TwoHoursLater):
                aged = self.real_analyze(files, project_id=self.project.id)

        fresh = current.assessment.context_completeness
        stale = aged.assessment.context_completeness
        source = next(s for s in stale.context_sources if s.source_type == "topology")
        self.assertEqual(
            current.blast_radius.context_state,
            "current",
            current.blast_radius.model_dump(),
        )
        self.assertEqual(aged.blast_radius.context_state, "stale")
        self.assertIn("stale_topology", aged.blast_radius.context_limitations)
        self.assertEqual(source.freshness_status, "stale")
        self.assertEqual(source.confidence, 0.5)
        self.assertLess(stale.context_score, fresh.context_score)
        self.assertIn("topology context is stale", stale.uncertainty)
        self.assertTrue(any("stale topology" in todo for todo in stale.context_todos))

    def test_future_and_partial_observation_states_agree(self):
        now = datetime.now(UTC)
        for updated, partial, state in (
            (now + timedelta(hours=2), False, "unknown"),
            (now, True, "incomplete"),
            (now - timedelta(hours=2), True, "stale"),
        ):
            with self.subTest(state=state):
                timestamp = updated.isoformat()
                payload = {
                    "updated_at": timestamp,
                    "metadata": {
                        "import": {
                            "source_type": "aws",
                            "source_ref": "fixture",
                            "skipped_resources": ["unknown"] if partial else [],
                        }
                    },
                }
                source = _topology_context_source(
                    topology_status=SimpleNamespace(
                        payload=payload, updated_at=timestamp
                    ),
                    topology_freshness_days=0,
                    topology_warnings=[],
                    topology_score=1.0,
                    scope="project",
                )
                impact = compute_blast_radius([], payload, now=now)
                self.assertEqual(
                    (source.freshness_status, impact.context_state), (state, state)
                )
                self.assertLess(source.confidence, 1)

    def test_old_kubernetes_degradation_and_conflicts_keep_independent_age_limit(self):
        status = SimpleNamespace(
            payload={"metadata": {"import": {"source_type": "kubernetes"}}},
            updated_at=(datetime.now(UTC) - timedelta(days=45)).isoformat(),
        )
        for warning, state in (
            ("Kubernetes live-state import partially parsed", "incomplete"),
            ("Topology conflict", "conflicting"),
        ):
            with self.subTest(warning=warning):
                source = _topology_context_source(
                    topology_status=status,
                    topology_freshness_days=45,
                    topology_warnings=[warning],
                    topology_score=0.5,
                    scope="project",
                )
                self.assertEqual(source.freshness_status, state)
                self.assertIn("stale_topology", source.limitations)
