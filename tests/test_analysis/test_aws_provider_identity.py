"""Grounded selectors and peer aliases reconcile returned AWS identity facts."""

from __future__ import annotations

import json
import unittest

from analysis.blast_radius import compute_blast_radius
from parsers.base import ParseBatchResult, ParsedFileResult
from parsers.terraform_parser import parse_terraform
from services.ownership_service import build_ownership_context
from tests.test_analysis.test_grounded_resource_identity import collect_graph
from tests.test_cloud.test_reflection import plan


class ProviderIdentityTests(unittest.TestCase):
    def test_iam_path_comes_from_get_role_for_impact_ownership_and_trust(self):
        prefix = "arn:aws:iam::000000000000:role/"
        prior = {"id": "app", "name": "app", "arn": prefix + "retired/app"}
        captured = plan("aws_iam_role", prior)
        for name in ("current_trust", "retired_trust"):
            row = plan("aws_iam_role", {"name": name})["resource_changes"][0]
            row["address"] = "aws_iam_role." + name
            captured["resource_changes"].append(row)

        def response(operation, params):
            self.assertEqual(operation, "GetRole")
            name = params["RoleName"]
            role = {"RoleName": name, "Arn": prefix + "current/" + name}
            if name.endswith("_trust"):
                role["AssumeRolePolicyDocument"] = {
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": "sts:AssumeRole",
                            "Principal": {"AWS": prefix + name.split("_")[0] + "/app"},
                        }
                    ]
                }
            return {"Role": role}

        snapshot, topology = collect_graph(captured, response)
        self.assertTrue(all(r.status.value == "read" for r in snapshot.resources))
        nodes = {n["id"]: n for n in topology["services"]}
        target = "aws_iam_role.example"
        nodes[target]["live_owners"] = ["@platform"]
        self.assertEqual(nodes[target]["downstream"], ["aws_iam_role.current_trust"])
        for path, matches in (("retired/app", False), ("current/app", True)):
            with self.subTest(path=path):
                raw = json.dumps(
                    plan("aws_iam_role", {**prior, "arn": prefix + path})
                ).encode()
                changes = parse_terraform("plan.json", raw)
                impact = compute_blast_radius(changes, topology)
                self.assertEqual(
                    impact.unmatched_resources, [] if matches else [target]
                )
                self.assertEqual(impact.direct_count, int(matches))
                batch = ParseBatchResult(
                    files=[
                        ParsedFileResult(
                            file_name="plan.json",
                            tool="terraform",
                            status="parsed",
                            changes=changes,
                        )
                    ]
                )
                owners = build_ownership_context(batch, topology=topology).owner_signals
                self.assertEqual(
                    [s.owners for s in owners], [["@platform"]] if matches else []
                )

    def test_rds_physical_id_is_the_returned_resource_id(self):
        current = {
            "id": "db-CURRENT",
            "identifier": "payments",
            "arn": "arn:aws:rds:us-east-1:000000000000:db:payments",
        }
        retired = {**current, "id": "db-RETIRED"}

        def response(operation, params):
            if operation == "DescribeDBSnapshots":
                return {"DBSnapshots": []}
            self.assertEqual(operation, "DescribeDBInstances")
            return {
                "DBInstances": [
                    {
                        "DBInstanceIdentifier": "payments",
                        "DBInstanceArn": current["arn"],
                        "DbiResourceId": current["id"],
                    }
                ]
            }

        _, topology = collect_graph(plan("aws_db_instance", retired), response)
        for before, matches in ((current, True), (retired, False)):
            with self.subTest(before=before):
                changes = parse_terraform(
                    "p.json", json.dumps(plan("aws_db_instance", before)).encode()
                )
                result = compute_blast_radius(changes, topology)
                self.assertEqual(result.direct_count, int(matches))
                self.assertEqual(
                    result.unmatched_resources,
                    [] if matches else [changes[0].resource_id],
                )

    def test_record_identity_uses_queried_zone_and_selected_record(self):
        current = {
            "id": "Z123_example.test_A",
            "zone_id": "Z123",
            "name": "example.test",
            "type": "A",
        }
        retired = {**current, "id": "Z456_example.test_A"}

        def response(operation, params):
            self.assertEqual(operation, "ListResourceRecordSets")
            self.assertEqual(params["HostedZoneId"], current["zone_id"])
            return {"ResourceRecordSets": [{"Name": "example.test.", "Type": "A"}]}

        snapshot, topology = collect_graph(
            plan("aws_route53_record", retired), response
        )
        self.assertEqual(snapshot.resources[0].status.value, "read")
        for before, matches in ((current, True), (retired, False)):
            with self.subTest(before=before):
                changes = parse_terraform(
                    "p.json", json.dumps(plan("aws_route53_record", before)).encode()
                )
                self.assertEqual(
                    compute_blast_radius(changes, topology).direct_count, int(matches)
                )

    def test_shared_vpc_arn_uses_observed_owner(self):
        from cloud.aws.graph_identity import verified_selectors
        from cloud.base import ResourceIdentity, ResourceRead, SnapshotFact

        ident = ResourceIdentity(
            address="aws_vpc.example",
            region="us-east-1",
            resource_type="aws_vpc",
            physical_id="vpc-aaaaaaaa",
            arn="arn:aws:ec2:us-east-1:000000000000:vpc/vpc-aaaaaaaa",
        )
        facts = (SnapshotFact(name="vpc.Vpcs.0.VpcId", value="vpc-aaaaaaaa"),)
        read = ResourceRead(identity=ident, status="read", facts=facts)
        self.assertNotIn("arn", verified_selectors(read, account="000000000000"))
        owner = SnapshotFact(name="vpc.Vpcs.0.OwnerId", value="111111111111")
        read = read.model_copy(update={"facts": (*facts, owner)})
        self.assertEqual(
            verified_selectors(read, account="000000000000")["arn"],
            "arn:aws:ec2:us-east-1:111111111111:vpc/vpc-aaaaaaaa",
        )
