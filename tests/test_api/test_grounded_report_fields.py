"""Analysis submissions and retained reports serialize grounded impact nodes."""

import json
import subprocess
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import create_app
from services.topology_service import import_topology_source
from tests.test_cloud.test_reflection import plan
from tests.test_services.test_analysis_cloud_grounding import CloudBudgetFixture

from analysis.blast_radius import BlastRadiusResult, ImpactNode
from api.schemas import AnalysisDetailData, AnalysisRunData


class GroundedReportFieldTests(unittest.TestCase):
    def test_analysis_and_report_preserve_each_grounded_node_field(self):
        legacy = {"service_id": "db", "label": "Database", "depth": 0}
        grounded = {
            **legacy,
            "liveness": [
                {
                    "name": "running_count",
                    "value": 1,
                    "source": "live_state://1/synthetic#db:instance.state",
                    "observed_at": "2026-12-01T00:00:00Z",
                    "freshness_status": "current",
                },
                {
                    "name": "last_observed_activity",
                    "value": None,
                    "source": "live_state://1/synthetic#db:last_observed_activity",
                    "observed_at": "2026-12-01T00:00:00Z",
                    "freshness_status": "missing",
                },
            ],
            "environment": {
                "declared": ["development"],
                "live": ["production"],
                "state": "conflicting",
            },
        }
        for public_model in (AnalysisRunData, AnalysisDetailData):
            for node in (legacy, grounded):
                with self.subTest(
                    model=public_model.__name__, grounded="liveness" in node
                ):
                    core = BlastRadiusResult(
                        affected=[ImpactNode.model_validate(node)],
                        direct_count=1,
                        transitive_count=0,
                    )
                    schema = public_model.model_fields["blast_radius"].annotation
                    result = schema.model_validate_json(core.model_dump_json())
                    wire = json.loads(result.model_dump_json())["affected"][0]
                    self.assertEqual(wire, {**node, "dependencies": [], "owners": []})


class GroundedReportHttpTests(CloudBudgetFixture):
    def test_submission_and_retained_report_preserve_imported_node(self):
        arn = "arn:aws:ec2:us-east-1:000000000000:instance/i-abcdef12345678901"
        recorded = plan(
            values={
                "id": "i-abcdef12345678901",
                "arn": arn,
                "tags": {"Environment": "dev", "Owner": "@old"},
            }
        )

        def respond(operation, parameters):
            result = self.response(operation, parameters)
            if operation == "DescribeInstances":
                result["Reservations"][0]["OwnerId"] = "000000000000"
                result["Reservations"][0]["Instances"][0]["Tags"] = [
                    {"Key": "Environment", "Value": "dev"},
                    {"Key": "Owner", "Value": "@old"},
                ]
            return result

        self.sdk.create_client.return_value._make_api_call.side_effect = respond
        snapshot = self.cloud.collect_plan(self.project.id, recorded).snapshot
        imported = import_topology_source(
            "aws", snapshot.digest, project_id=self.project.id
        )
        self.assertTrue(imported.applied, imported.warnings)

        # The retained read agrees with the previous declaration. The new
        # submission changes the label after collection and must conflict.
        recorded["resource_changes"][0]["change"]["after"]["tags"] = {
            "Env": "prod",
            "Owner": "@new",
        }

        def build(files, **kwargs):
            return self.real_build(
                files,
                include_narrative=False,
                allow_llm_assistance=False,
                include_incident_context=False,
                **kwargs,
            )

        with (
            TestClient(create_app()) as client,
            patch(
                "services.analysis_service.build_analysis_artifacts", side_effect=build
            ),
        ):
            response = client.post(
                "/api/v1/analyses",
                data={"project_id": str(self.project.id)},
                files={
                    "files": (
                        "plan.json",
                        json.dumps(recorded).encode(),
                        "application/json",
                    )
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            run = response.json()["data"]
            report = client.get(f"/api/v1/analyses/{run['persisted_report']['id']}")
            self.assertEqual(report.status_code, 200, report.text)

            # A later plan can reuse this address for an unrelated physical object.
            # Neither that object nor a fresh create inherits the old live owner.
            for actions, before in [
                (["update"], {"id": "i-11111111111111111"}),
                (
                    ["update"],
                    {
                        "id": "i-abcdef12345678901",
                        "arn": arn.replace("000000000000", "111111111111"),
                    },
                ),
                (["create"], None),
            ]:
                with self.subTest(actions=actions, before=before):
                    revision = plan(values=before, actions=actions)
                    revision["resource_changes"][0]["change"]["before"] = before
                    submitted = client.post(
                        "/api/v1/analyses",
                        data={"project_id": str(self.project.id)},
                        files={
                            "files": (
                                "plan.json",
                                json.dumps(revision).encode(),
                                "application/json",
                            )
                        },
                    )
                    self.assertEqual(submitted.status_code, 200, submitted.text)
                    data = submitted.json()["data"]
                    self.assertEqual(
                        data["blast_radius"]["unmatched_resources"],
                        ["aws_instance.example"],
                    )
                    self.assertEqual(data["blast_radius"]["affected"], [])
                    signals = data["assessment"]["context_completeness"][
                        "owner_signals"
                    ]
                    self.assertFalse(
                        any(x["source"] == "aws_live_tags" for x in signals)
                    )
        context = run["assessment"]["context_completeness"]
        signals = {x["source"]: x["owners"] for x in context["owner_signals"]}
        self.assertEqual(signals.get("declared_tags"), ["@new"])
        self.assertEqual(signals.get("aws_live_tags"), ["@old"])
        self.assertTrue(
            any("Ownership conflict" in hint for hint in context["escalation_hints"])
        )
        self.assertEqual(
            context["owner_signals"],
            report.json()["data"]["context_completeness"]["owner_signals"],
        )
        nodes = run["blast_radius"]["affected"]
        self.assertEqual(nodes, report.json()["data"]["blast_radius"]["affected"])
        self.assertEqual(len(nodes), 1)
        node = nodes[0]
        self.assertEqual(node["service_id"], "aws_instance.example")
        self.assertEqual(
            node["environment"],
            {
                "declared": ["production"],
                "live": ["development"],
                "state": "conflicting",
            },
        )
        count = next(f for f in node["liveness"] if f["name"] == "running_count")
        self.assertEqual(count["value"], 1)
        self.assertEqual(count["freshness_status"], "current")
        self.assertIn(snapshot.digest, count["source"])

    def test_masked_replay_in_an_independent_analysis_process(self):
        address = 'aws_iam_role.policy["*"]'
        prefix = "arn:aws:iam::000000000000:role/"
        captured = plan(
            "aws_iam_role", {"id": "app", "name": "app", "arn": prefix + "retired/app"}
        )
        captured["resource_changes"][0]["address"] = address

        def respond(operation, params):
            self.assertEqual((operation, params["RoleName"]), ("GetRole", "app"))
            return {"Role": {"RoleName": "app", "Arn": prefix + "current/app"}}

        self.sdk.create_client.return_value._make_api_call.side_effect = respond
        snapshot = self.cloud.collect_plan(self.project.id, captured).snapshot
        self.assertNotIn("000000000000", snapshot.model_dump_json())
        result = import_topology_source(
            "aws", snapshot.digest, project_id=self.project.id
        )
        self.assertTrue(result.applied, result.warnings)
        # The analysis process opens the same project database and has no access
        # to the in-memory collector, original unmasked response, or mock SDK.
        script = """
import json, sys
from services.analysis_service import build_analysis_artifacts
project, proposals = json.load(sys.stdin)
outcomes = []
for proposal in proposals:
    artifacts = build_analysis_artifacts(
        [("plan.json", json.dumps(proposal).encode())], project_id=project,
        allow_llm_assistance=False, include_narrative=False, include_incident_context=False,
    )
    impact = artifacts.blast_radius
    outcomes.append(([node.service_id for node in impact.affected], impact.unmatched_resources))
print(json.dumps(outcomes))
"""
        proposals = []
        for arn in (
            prefix + "current/app",
            prefix + "retired/app",
            prefix.replace("000000000000", "111111111111") + "current/app",
        ):
            proposal = plan("aws_iam_role", {"id": "app", "name": "app", "arn": arn})
            proposal["resource_changes"][0]["address"] = address
            proposals.append(proposal)
        run = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[2],
            input=json.dumps([self.project.id, proposals]),
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(run.stdout), [[[address], []], [[], [address]], [[], [address]]]
        )
