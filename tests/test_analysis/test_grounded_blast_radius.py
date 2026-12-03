"""Grounded and legacy topology contracts through the shared blast-radius entry point."""

from __future__ import annotations

from datetime import datetime, timezone
import unittest
import json

from analysis.blast_radius import BlastRadiusResult, compute_blast_radius
from cloud.aws.graph import build_graph_services
from cloud.base import ResourceIdentity, ResourceRead, SnapshotFact, build_snapshot
from parsers.terraform_parser import parse_terraform
from tests.test_cloud.test_reflection import plan
from parsers.terraform_identity import observed_aws_identity


NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def change(resource, action="update"):
    source = plan("aws_instance", {"id": "i-11111111"}, actions=[action])
    source["resource_changes"][0]["address"] = resource
    return parse_terraform("plan.json", json.dumps(source).encode())[0]


def topology(services, source="aws"):
    return {
        "updated_at": NOW.isoformat(),
        "services": services,
        "metadata": {"import": {"source_type": source, "source_ref": "example"}},
    }


class GroundedBlastRadiusTests(unittest.TestCase):
    def test_matches_observed_leaves_unreadable_and_missing_explicit(self):
        reads = [
            ResourceRead(
                identity=ResourceIdentity(
                    address="aws_instance.web",
                    resource_type="aws_instance",
                    physical_id="i-11111111",
                ),
                status="read",
                facts=(
                    SnapshotFact(
                        name="instance.Reservations.0.Instances.0.InstanceId",
                        value="i-11111111",
                    ),
                ),
            ),
            ResourceRead(
                identity=ResourceIdentity(
                    address="aws_instance.unreadable", resource_type="aws_instance"
                ),
                status="unreadable",
                cause="denied",
            ),
        ]
        snapshot = build_snapshot(
            provider="aws",
            project_id=1,
            scope_id="fixture",
            scope="example",
            read_window_start=NOW,
            read_window_end=NOW,
            resources=tuple(reads),
        )
        result = compute_blast_radius(
            [
                change("aws_instance.web"),
                change("aws_instance.unreadable"),
                change("aws_instance.missing"),
            ],
            topology(build_graph_services(snapshot)),
            now=NOW,
        )
        self.assertEqual(
            [node.service_id for node in result.affected], ["aws_instance.web"]
        )
        self.assertEqual(
            result.unmatched_resources,
            ["aws_instance.missing", "aws_instance.unreadable"],
        )
        self.assertIn(
            "no topology mapping found for: aws_instance.missing, aws_instance.unreadable.",
            result.warning,
        )

    def test_empty_grounded_graph_lists_only_mutating_unmatched_resources(self):
        result = compute_blast_radius(
            [change("absent"), change("unused", "read")],
            topology([]),
            "Some reads failed.",
            now=NOW,
        )
        self.assertEqual(result.unmatched_resources, ["absent"])
        self.assertIn("missing_resource_mapping", result.context_limitations)
        self.assertIn("Some reads failed.", result.warning)

    def test_fact_freshness_recomputed_independently_at_analysis_time(self):
        service = {
            "id": "web",
            "aws_identity": observed_aws_identity(
                resource_type="aws_instance",
                physical_id="i-11111111",
                arn=None,
                name=None,
                region=None,
            ),
            "resource_keys": ["web"],
            "environment": {
                "state": "conflicting",
                "declared": ["dev"],
                "live": ["prod"],
            },
        }
        samples = [
            ("running_count", 0, "11:59", "current"),
            ("availability_zone_spread", ["eu-west-1a"], "09:00", "stale"),
            ("last_observed_activity", "2026-01-01T10:00Z", "12:01", "unknown"),
        ]
        service["liveness"] = [
            {
                "name": name,
                "value": value,
                "source": f"fixture/{name}",
                "observed_at": f"2026-01-01T{clock}:00Z",
                "freshness_status": "current",
            }
            for name, value, clock, _ in samples
        ]
        result = compute_blast_radius([change("web")], topology([service]), now=NOW)
        saved = BlastRadiusResult.model_validate_json(
            result.model_dump_json()
        ).affected[0]
        self.assertEqual(saved.environment.state, "conflicting")
        self.assertEqual(
            [(f.name, f.value, f.source, f.freshness_status) for f in saved.liveness],
            [
                (name, value, f"fixture/{name}", expected)
                for name, value, _, expected in samples
            ],
        )
        legacy = compute_blast_radius(
            [change("web")], topology([service], "custom"), now=NOW
        )
        self.assertNotIn("liveness", legacy.affected[0].model_dump())
        self.assertNotIn("environment", legacy.affected[0].model_dump())
