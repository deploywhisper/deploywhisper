"""Provider completion times survive screening and determine freshness per fact."""

from datetime import datetime, timedelta, timezone
import threading
import json
import unittest
from unittest.mock import Mock

from analysis.blast_radius import compute_blast_radius
from cloud.base import (
    ResourceIdentity,
    ResourceRead,
    SnapshotFact,
    build_snapshot,
    canonical_snapshot_json,
    validate_snapshot,
)
from cloud.collection import AwsPlanCollector
from cloud.redaction import redact_snapshot
from cloud.reflection import ReflectionTarget, build_manifest, extract_resources
from parsers.terraform_parser import parse_terraform
from cloud.aws.graph import build_graph_services
from services.cloud_context_service import enrich_graph_services
from tests.test_cloud.test_reflection import plan


class CallFreshnessTests(unittest.TestCase):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def collect(self, *, fail_snapshots):
        target = ReflectionTarget(account_id="000000000000", regions=("us-east-1",))
        local = threading.local()
        sdk = Mock()

        def respond(operation, parameters):
            if operation == "DescribeDBInstances":
                local.seconds = 1
                return {
                    "DBInstances": [
                        {
                            "DBInstanceIdentifier": "example",
                            "AvailabilityZone": "us-east-1a",
                        }
                    ]
                }
            self.assertEqual(operation, "DescribeDBSnapshots")
            if fail_snapshots:
                raise PermissionError("synthetic denied sibling")
            local.seconds = 2
            return {
                "Marker": "another-page",
                "DBSnapshots": [
                    {
                        "DBInstanceIdentifier": "example",
                        "DBSnapshotIdentifier": "backup",
                        "SnapshotCreateTime": self.start.isoformat(),
                    }
                ],
            }

        window_times = iter((self.start, self.start + timedelta(seconds=3)))

        def clock():
            if hasattr(local, "seconds"):
                return self.start + timedelta(seconds=local.seconds)
            return next(window_times)

        sdk.create_client.return_value._make_api_call.side_effect = respond
        collector = AwsPlanCollector(target=target, session=sdk, clock=clock)
        resources = extract_resources(
            plan("aws_db_instance", {"identifier": "example"}), target=target
        )
        result = collector.collect_manifest(
            build_manifest(resources, target=target),
            resources=resources,
            project_id=1,
            scope_id="test-scope",
        )
        self.assertEqual(result.budget.actual_call_count, 2)
        snapshot = redact_snapshot(result.snapshot)
        # Report construction consumes the digested retained representation.
        return validate_snapshot(snapshot.model_dump(mode="json"))

    def report_facts(self, snapshot, now, *, imported_at=None):
        nodes = build_graph_services(snapshot)
        enrich_graph_services(
            snapshot, nodes, now=imported_at or snapshot.read_window_end
        )
        topology = {
            "services": nodes,
            "updated_at": snapshot.read_window_end.isoformat(),
            "metadata": {
                "import": {"source_type": "aws", "source_ref": snapshot.digest}
            },
        }
        result = compute_blast_radius(
            parse_terraform(
                "plan.json",
                json.dumps(plan("aws_db_instance", {"identifier": "example"})).encode(),
            ),
            topology,
            now=now,
        )
        return {fact.name: fact for fact in result.affected[0].liveness}

    def test_failed_sibling_does_not_invalidate_observed_zone(self):
        snapshot = self.collect(fail_snapshots=True)
        self.assertTrue(snapshot.partial)
        facts = self.report_facts(
            snapshot, snapshot.read_window_end, imported_at=self.start
        )
        zone = facts["availability_zone_spread"]
        self.assertEqual(zone.freshness_status, "current")
        self.assertEqual(zone.observed_at, self.start + timedelta(seconds=1))
        self.assertEqual(facts["last_observed_activity"].freshness_status, "missing")

    def test_each_call_expires_at_its_own_boundary(self):
        snapshot = self.collect(fail_snapshots=False)
        zone_time = self.start + timedelta(seconds=1)
        activity_time = self.start + timedelta(seconds=2)
        fresh = self.report_facts(snapshot, zone_time + timedelta(hours=1))
        self.assertEqual(fresh["availability_zone_spread"].freshness_status, "current")
        activity = fresh["last_observed_activity"]
        self.assertEqual(activity.observed_at, activity_time)
        self.assertTrue(
            activity.source.endswith("db_snapshots.DBSnapshots.0.SnapshotCreateTime")
        )
        self.assertEqual(activity.freshness_status, "incomplete")
        boundary = self.report_facts(snapshot, activity_time + timedelta(hours=1))
        self.assertEqual(boundary["availability_zone_spread"].freshness_status, "stale")
        self.assertEqual(
            boundary["last_observed_activity"].freshness_status, "incomplete"
        )
        expired = self.report_facts(
            snapshot, activity_time + timedelta(hours=1, microseconds=1)
        )
        self.assertEqual(expired["last_observed_activity"].freshness_status, "stale")

    def test_legacy_snapshot_retains_digest_and_partial_facts_age(self):
        read = ResourceRead(
            identity=ResourceIdentity(
                address="aws_db_instance.example", resource_type="aws_db_instance"
            ),
            status="partial",
            cause="limited",
            facts=(
                SnapshotFact(
                    name="db.DBInstances.0.AvailabilityZone", value="us-east-1a"
                ),
            ),
        )
        snapshot = build_snapshot(
            provider="aws",
            project_id=1,
            scope="synthetic",
            scope_id="fixture",
            read_window_start=self.start,
            read_window_end=self.start,
            resources=(read,),
        )
        canonical = canonical_snapshot_json(snapshot, include_digest=False)
        self.assertNotIn("call_observations", canonical)
        self.assertEqual(
            snapshot.digest,
            "ec165cc3c49ccaac936e77f1867ec90f9d744805c2ff8f79b048db4d36871143",
        )
        validate_snapshot(snapshot.model_dump(mode="json"))
        restored = build_snapshot(
            **snapshot.model_dump(exclude={"digest", "resources"}),
            resources=(
                read.model_copy(
                    update={
                        "identity": read.identity.model_copy(update={"name": "example"})
                    }
                ),
            ),
        )
        self.assertEqual(
            self.report_facts(restored, self.start)[
                "availability_zone_spread"
            ].freshness_status,
            "incomplete",
        )
        later = self.start + timedelta(hours=2)
        self.assertEqual(
            self.report_facts(restored, later)[
                "availability_zone_spread"
            ].freshness_status,
            "stale",
        )
