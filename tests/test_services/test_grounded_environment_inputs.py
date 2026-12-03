"""Environment inputs from the authorized account, observed placement and current plan."""

from __future__ import annotations

import json
import unittest

from analysis.grounded_environment import planned_environment_labels
from parsers.terraform_parser import parse_terraform
from services.cloud_context_service import CloudContextError
from services.content_security import sensitive_submission_values
from services.topology_service import import_topology_source, load_topology
from tests.test_cloud.test_reflection import plan
from tests.test_services.test_analysis_cloud_grounding import CloudBudgetFixture


class PlannedEnvironmentTests(unittest.TestCase):
    def test_only_known_safe_after_environment_is_admitted(self):
        for value, extras, expected in (
            ("qa", {}, ["qa"]),
            ("new", {"after_unknown": {"tags": {"Env": True}}}, []),
            ("hidden", {"after_sensitive": {"tags": {"Env": True}}}, []),
            ("account-[MASKED_ACCOUNT]", {}, []),
            ("000000000000", {}, []),
        ):
            with self.subTest(value=value):
                recorded = plan(
                    values={"id": "i-abcdef12345678901", "tags": {"Env": "old"}}
                )
                change = recorded["resource_changes"][0]["change"]
                change["after"] = {"tags": {"Env": value}, "tags_all": {"Env": value}}
                change.update(extras)
                raw = json.dumps(recorded).encode()
                changes = parse_terraform("plan.json", raw)
                found = planned_environment_labels(
                    changes,
                    {"plan.json": raw},
                    sensitive_submission_values([("plan.json", raw)]),
                )
                self.assertEqual(found[changes[0].change_id], expected)

    def test_secret_from_another_upload_cannot_be_emitted_as_a_label(self):
        recorded = plan()
        recorded["resource_changes"][0]["change"]["after"] = {
            "tags": {"Environment": "private-name"}
        }
        raw = json.dumps(recorded).encode()
        changes = parse_terraform("plan.json", raw)
        found = planned_environment_labels(
            changes, {"plan.json": raw}, ("private-name",)
        )
        self.assertEqual(found[changes[0].change_id], [])


class AuthorizedPlacementEnvironmentTests(CloudBudgetFixture):
    def test_only_exact_observed_network_in_configured_region_contributes(self):
        labels = {
            "account_environment": "prod",
            "networks": [
                {
                    "region": "us-east-1",
                    "network_id": "subnet-aaaaaaaa",
                    "environment": "stage",
                },
                {
                    "region": "us-west-2",
                    "network_id": "subnet-aaaaaaaa",
                    "environment": "wrong-region",
                },
                {
                    "region": "us-east-1",
                    "network_id": "vpc-bbbbbbbb",
                    "environment": "wrong-network",
                },
            ],
        }
        self.cloud.configure(
            self.project.id, enabled=True, provider="aws", environment_labels=labels
        )

        def respond(operation, parameters):
            result = self.response(operation, parameters)
            if operation == "DescribeInstances":
                row = result["Reservations"][0]["Instances"][0]
                row.update(
                    SubnetId="subnet-aaaaaaaa",
                    VpcId="vpc-cccccccc",
                    Tags=[{"Key": "Environment", "Value": "111111111111"}],
                )
            return result

        self.sdk.create_client.return_value._make_api_call.side_effect = respond
        snapshot = self.cloud.collect_plan(self.project.id, plan()).snapshot
        self.assertEqual(snapshot.scope, "[MASKED_ACCOUNT]")
        result = import_topology_source(
            "aws", snapshot.digest, project_id=self.project.id
        )
        self.assertTrue(result.applied, result.warnings)
        topology, _ = load_topology(project_id=self.project.id)
        env = topology["services"][0]["environment"]
        self.assertEqual(
            env,
            {"declared": [], "live": ["production", "stage"], "state": "conflicting"},
        )

    def test_configuration_rejects_ambiguous_network_and_account_number_labels(self):
        network = {
            "region": "us-east-1",
            "network_id": "vpc-aaaaaaaa",
            "environment": "prod",
        }
        for labels in (
            {"account_environment": "env-000000000000"},
            {"networks": [network, {**network, "environment": "dev"}]},
            {"networks": [{**network, "network_id": "vpc-*"}]},
        ):
            with self.subTest(labels=labels), self.assertRaises(CloudContextError):
                self.cloud.configure(
                    self.project.id,
                    enabled=True,
                    provider="aws",
                    environment_labels=labels,
                )
