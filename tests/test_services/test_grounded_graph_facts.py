"""Per-node evidence and paired tag attribution for retained graph observations."""

from datetime import datetime, timedelta, timezone
import unittest

from cloud.base import ResourceIdentity, ResourceRead, SnapshotFact, build_snapshot
from services.cloud_context_service import enrich_graph_services


class GroundedGraphFactTests(unittest.TestCase):
    def setUp(self):
        self.observed = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def enrich(self, kind, facts, *, declared=(), delay=0, additional=()):
        address = kind + ".fixture"
        read = ResourceRead(
            identity=ResourceIdentity(
                address=address, resource_type=kind, tags=declared
            ),
            status="read",
            facts=tuple(SnapshotFact(name=k, value=v) for k, v in facts.items()),
        )
        snapshot = build_snapshot(
            provider="aws",
            project_id=1,
            scope_id="fixture",
            scope="recorded",
            read_window_start=self.observed,
            read_window_end=self.observed,
            resources=(read, *additional),
        )
        nodes = [{"id": address}, {"id": "edge-endpoint"}]
        enrich_graph_services(
            snapshot, nodes, now=self.observed + timedelta(hours=delay)
        )
        self.assertEqual({"id": "edge-endpoint"}, nodes[1])
        return nodes[0]

    def test_own_freshness_sources_and_missing_activity(self):
        prefix = "instance.Reservations.0.Instances.0."
        other = ResourceRead(
            identity=ResourceIdentity(address="other", resource_type="unknown"),
            status="partial",
            cause="read capped",
        )
        node = self.enrich(
            "aws_instance",
            {
                prefix + "Placement.AvailabilityZone": "us-east-1a",
                prefix + "State.Name": "running",
            },
            additional=(other,),
        )
        facts = {f["name"]: f for f in node["liveness"]}
        self.assertEqual(1, facts["running_count"]["value"])
        self.assertEqual("current", facts["running_count"]["freshness_status"])
        self.assertEqual(["us-east-1a"], facts["availability_zone_spread"]["value"])
        self.assertEqual("missing", facts["last_observed_activity"]["freshness_status"])
        self.assertIsNone(facts["last_observed_activity"]["value"])
        self.assertEqual(3, len({f["source"] for f in facts.values()}))
        self.assertTrue(
            all(f["observed_at"] == self.observed.isoformat() for f in facts.values())
        )

    def test_latest_recorded_activity_has_original_source_and_stales(self):
        path = "db_snapshots.DBSnapshots.0.SnapshotCreateTime"
        timestamp = "2025-12-31T12:00:00+00:00"
        node = self.enrich("aws_db_instance", {path: timestamp}, delay=2)
        activity = next(
            f for f in node["liveness"] if f["name"] == "last_observed_activity"
        )
        self.assertEqual(timestamp, activity["value"])
        self.assertTrue(activity["source"].endswith(path))
        self.assertEqual("stale", activity["freshness_status"])

    def test_queue_activity_uses_observed_modification_time(self):
        path = "queue.Attributes.LastModifiedTimestamp"
        epoch = int(self.observed.timestamp()) - 360
        node = self.enrich("aws_sqs_queue", {path: str(epoch)})
        activity = next(
            f for f in node["liveness"] if f["name"] == "last_observed_activity"
        )
        self.assertEqual(
            datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(),
            activity["value"],
        )
        self.assertTrue(activity["source"].endswith(path))

    def test_tags_only_paired_within_the_same_row(self):
        prefix = "instance.Reservations.0.Instances.0.Tags."
        node = self.enrich(
            "aws_instance",
            {
                prefix + "0.Key": "Environment",
                prefix + "0.Value": "dev",
                prefix + "1.Key": "Owner",
                prefix + "1.Value": "@cloud",
                prefix + "2.Key": "Team",
                prefix + "3.Value": "@unrelated",
            },
            declared=(("Env", "PROD"), ("Owner", "@declared")),
        )
        self.assertEqual(["@cloud"], node["live_owners"])
        self.assertNotIn("declared_owners", node)
        self.assertEqual(
            {
                "declared": [],
                "live": ["development"],
                "state": "incomplete",
            },
            node["environment"],
        )
