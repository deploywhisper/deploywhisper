"""An IAM role's verified generation constrains impact and ownership on replay."""

import json

from services.topology_service import import_topology_source
from tests.test_cloud.test_reflection import plan
from tests.test_services.test_analysis_cloud_grounding import CloudBudgetFixture


class IamRoleGenerationTests(CloudBudgetFixture):
    def test_recreation_under_the_same_name_and_arn(self):
        for retired_id, current_id in (
            ("AROA" + "A" * 17, "AROA" + "B" * 17),
            ("AROA123456789012ABCDE", "AROA987654321098ABCDE"),
        ):
            with self.subTest(retired_id=retired_id):
                self.check_role_generation(retired_id, current_id)

    def check_role_generation(self, retired_id, current_id):
        arn = "arn:aws:iam::000000000000:role/app"
        recorded = {"id": "app", "name": "app", "arn": arn, "unique_id": retired_id}
        captured = plan("aws_iam_role", recorded)
        dependent = plan("aws_iam_role", {"name": "dependent"})["resource_changes"][0]
        dependent["address"] = "aws_iam_role.dependent"
        captured["resource_changes"].append(dependent)

        def response(operation, parameters):
            self.assertEqual(operation, "GetRole")
            name = parameters["RoleName"]
            if name == "app":
                return {
                    "Role": {
                        "RoleName": name,
                        "RoleId": current_id,
                        "Arn": arn,
                        "Tags": [{"Key": "Owner", "Value": "@current"}],
                    }
                }
            return {
                "Role": {
                    "RoleName": name,
                    "RoleId": "AROA" + "C" * 17,
                    "Arn": arn.replace("/app", "/dependent"),
                    "AssumeRolePolicyDocument": {
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Action": "sts:AssumeRole",
                                "Principal": {"AWS": arn},
                            }
                        ]
                    },
                }
            }

        self.sdk.create_client.return_value._make_api_call.side_effect = response
        snapshot = self.cloud.collect_plan(self.project.id, captured).snapshot
        imported = import_topology_source(
            "aws", snapshot.digest, project_id=self.project.id
        )
        self.assertTrue(imported.applied, imported.warnings)

        for supplied, matches in (
            (current_id, True),
            (retired_id, False),
            (None, True),
        ):
            with self.subTest(unique_id=supplied):
                before = dict(recorded)
                if supplied is None:
                    before.pop("unique_id")
                else:
                    before["unique_id"] = supplied
                artifacts = self.real_build(
                    [("plan.json", json.dumps(plan("aws_iam_role", before)).encode())],
                    project_id=self.project.id,
                    include_incident_context=False,
                    include_narrative=False,
                    allow_llm_assistance=False,
                )
                impact = artifacts.blast_radius
                self.assertEqual(
                    [(node.service_id, node.depth) for node in impact.affected],
                    [("aws_iam_role.example", 0), ("aws_iam_role.dependent", 1)]
                    if matches
                    else [],
                )
                self.assertEqual(
                    impact.unmatched_resources,
                    [] if matches else ["aws_iam_role.example"],
                )
                owners = artifacts.assessment.context_completeness.owner_signals
                self.assertEqual(
                    [s.owners for s in owners if s.source == "aws_live_tags"],
                    [["@current"]] if matches else [],
                )

    def test_role_id_is_never_inferred_from_collection_plan(self):
        from tests.test_analysis.test_grounded_resource_identity import collect_graph
        from parsers.terraform_parser import parse_terraform
        from analysis.blast_radius import compute_blast_radius

        prior = {"id": "app", "name": "app", "unique_id": "AROA" + "A" * 17}
        source = plan("aws_iam_role", prior)
        _, graph = collect_graph(source, lambda *_: {"Role": {"RoleName": "app"}})
        changes = parse_terraform("plan.json", json.dumps(source).encode())
        impact = compute_blast_radius(changes, graph)
        self.assertEqual(impact.affected, [])
        self.assertEqual(impact.unmatched_resources, ["aws_iam_role.example"])
