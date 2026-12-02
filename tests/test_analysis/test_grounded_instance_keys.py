"""Literal Terraform instance keys survive AWS graph construction and matching."""

import json
import unittest

from analysis.blast_radius import compute_blast_radius
from cloud.aws.graph import build_graph_services
from cloud.redaction import redact_snapshot
from parsers.terraform_parser import parse_terraform
from tests.test_analysis.test_grounded_resource_identity import collect_graph
from tests.test_cloud.test_reflection import plan


class GroundedInstanceKeyTests(unittest.TestCase):
    def test_literal_wildcard_keys_match_exactly(self):
        first = 'module.platform["*"].aws_iam_role.policy["pre*post"]'
        second = 'module.platform["*"].aws_iam_role.policy["pre-other-post"]'
        source = plan("aws_iam_role", {"name": "first"})
        source["resource_changes"][0]["address"] = first
        sibling = plan("aws_iam_role", {"name": "second"})["resource_changes"][0]
        sibling["address"] = second
        source["resource_changes"].append(sibling)

        def response(operation, params):
            self.assertEqual(operation, "GetRole")
            name = params["RoleName"]
            return {
                "Role": {
                    "RoleName": name,
                    "Arn": f"arn:aws:iam::000000000000:role/{name}",
                }
            }

        snapshot, topology = collect_graph(source, response)
        topology["services"] = build_graph_services(redact_snapshot(snapshot))
        self.assertCountEqual([n["id"] for n in topology["services"]], [first, second])
        changes = parse_terraform("plan.json", json.dumps(source).encode())
        for change in changes:
            with self.subTest(address=change.resource_id):
                impact = compute_blast_radius([change], topology)
                self.assertEqual(
                    [n.service_id for n in impact.affected], [change.resource_id]
                )
                self.assertFalse(impact.unmatched_resources)
