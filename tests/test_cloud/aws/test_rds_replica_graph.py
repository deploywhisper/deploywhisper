"""RDS replica traversal using masked, bounded provider observations."""

import json
import unittest
from unittest.mock import Mock

from analysis.blast_radius import compute_blast_radius
from cloud.aws.graph import build_graph_services
from cloud.collection import AwsPlanCollector
from cloud.redaction import redact_snapshot
from cloud.reflection import ReflectionTarget, build_manifest, extract_resources
from parsers.terraform_parser import parse_terraform
from services.cloud_context_service import enrich_graph_services
from tests.test_cloud.test_reflection import plan


class RdsReplicaGraphTests(unittest.TestCase):
    account = "000000000000"
    east = "us-east-1"
    west = "us-west-2"

    def observe(
        self,
        family,
        *,
        reverse=False,
        peer_account=None,
        peer_name=None,
        peer_region=None,
        peer_kind=None,
        incorrect_returned_region=False,
        duplicate=False,
    ):
        cluster = family == "aws_rds_cluster"
        kind = "cluster" if cluster else "db"
        key = "DBCluster" if cluster else "DBInstance"
        names = ("primary", "replica")
        entries = []
        for name, region in zip(names, (self.east, self.west)):
            values = {
                "cluster_identifier" if cluster else "identifier": name,
                "region": region,
            }
            entry = plan(family, values)["resource_changes"][0]
            entry["address"] = f"{family}.{name}"
            entries.append(entry)
        if duplicate:
            entries.append({**entries[1], "address": family + ".copy"})
        recorded = {"format_version": "1.2", "resource_changes": entries}
        target = ReflectionTarget(
            account_id=self.account, regions=(self.east, self.west)
        )
        reflected = extract_resources(recorded, target=target)

        def arn(name, *, account=None, region=None, resource=None):
            region = region or (self.east if name == "primary" else self.west)
            return f"arn:aws:rds:{region}:{account or self.account}:{resource or kind}:{name}"

        def response(operation, parameters):
            name = parameters[key + "Identifier"]
            if operation == f"Describe{key}s":
                row = {key + "Identifier": name, key + "Arn": arn(name)}
                if incorrect_returned_region and name == "replica":
                    row[key + "Arn"] = arn(name, region=self.east)
                if not reverse and name == "primary":
                    field = (
                        "ReadReplicaIdentifiers"
                        if cluster
                        else "ReadReplicaDBInstanceIdentifiers"
                    )
                    row[field] = [
                        arn(
                            peer_name or "replica",
                            account=peer_account,
                            region=peer_region,
                            resource=peer_kind,
                        )
                    ]
                if reverse and name == "replica":
                    row["ReadReplicaSourceDBInstanceIdentifier"] = arn(
                        "primary", account=peer_account
                    )
                return {key + "s": [row]}
            self.assertEqual(
                operation,
                "DescribeDBClusterSnapshots" if cluster else "DescribeDBSnapshots",
            )
            snapshot_kind = "DBClusterSnapshot" if cluster else "DBSnapshot"
            return {
                snapshot_kind + "s": [
                    {
                        snapshot_kind + "Identifier": name + "-backup",
                        key + "Identifier": name,
                        "SnapshotCreateTime": "2026-01-01T00:00:00+00:00",
                        "Status": "available",
                    }
                ]
            }

        sdk = Mock()
        sdk.create_client.return_value._make_api_call.side_effect = response
        result = AwsPlanCollector(target=target, session=sdk).collect_manifest(
            build_manifest(reflected, target=target),
            resources=reflected,
            project_id=1,
            scope_id="fixture",
        )
        snapshot = redact_snapshot(result.snapshot)
        self.assertNotIn(self.account, snapshot.model_dump_json())
        graph = build_graph_services(snapshot)
        enrich_graph_services(snapshot, graph)
        changes = parse_terraform(
            "plan.json",
            json.dumps({**recorded, "resource_changes": [entries[0]]}).encode(),
        )
        impact = compute_blast_radius(
            changes,
            {
                "updated_at": snapshot.read_window_end.isoformat(),
                "services": graph,
                "metadata": {
                    "import": {"source_type": "aws", "source_ref": snapshot.digest}
                },
            },
        )
        return graph, impact

    def test_cross_region_replica_is_the_observed_node_with_its_own_facts(self):
        for family, reverse in (
            ("aws_rds_cluster", False),
            ("aws_db_instance", False),
            ("aws_db_instance", True),
        ):
            with self.subTest(family=family, reverse=reverse):
                graph, impact = self.observe(family, reverse=reverse)
                self.assertEqual(len(graph), 2)
                self.assertEqual(
                    [(n.service_id, n.depth) for n in impact.affected],
                    [(family + ".primary", 0), (family + ".replica", 1)],
                )
                self.assertEqual(impact.unmatched_resources, [])
                activity = next(
                    f
                    for f in impact.affected[1].liveness
                    if f.name == "last_observed_activity"
                )
                self.assertEqual(activity.value, "2026-01-01T00:00:00+00:00")
                self.assertIn("#" + family + ".replica:", activity.source)

    def test_foreign_unobserved_and_ambiguous_replica_arns_remain_external(self):
        for options in (
            {"peer_account": "111111111111"},
            {"peer_name": "unseen"},
            {"peer_region": "eu-west-1"},
            {"peer_region": self.east, "incorrect_returned_region": True},
            {"peer_kind": "db"},
            {"duplicate": True},
        ):
            with self.subTest(options=options):
                graph, impact = self.observe("aws_rds_cluster", **options)
                primary = next(
                    node for node in graph if node["id"] == "aws_rds_cluster.primary"
                )
                self.assertEqual(len(primary["downstream"]), 1)
                self.assertTrue(primary["downstream"][0].startswith("aws-ref:"))
                self.assertEqual(impact.affected[1].liveness, [])
