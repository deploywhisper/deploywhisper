"""Grounded matches through recorded plan parsing, collection and graph traversal."""

from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import Mock

from analysis.blast_radius import compute_blast_radius
from cloud.aws.graph import build_graph_services
from cloud.collection import AwsPlanCollector
from cloud.reflection import ReflectionTarget, build_manifest, extract_resources
from parsers.base import ParsedFileResult, ParseBatchResult, UnifiedChange
from parsers.terraform_parser import parse_terraform
from services.ownership_service import build_ownership_context
from tests.test_cloud.test_reflection import plan


def collect_graph(source, response):
    target = ReflectionTarget(account_id="000000000000", regions=("us-east-1",))
    resources = extract_resources(source, target=target)
    sdk = Mock()
    sdk.create_client.return_value._make_api_call.side_effect = response
    snapshot = (
        AwsPlanCollector(target=target, session=sdk)
        .collect_manifest(
            build_manifest(resources, target=target),
            resources=resources,
            project_id=1,
            scope_id="fixture",
        )
        .snapshot
    )
    topology = {
        "metadata": {"import": {"source_type": "aws", "source_ref": snapshot.digest}},
        "updated_at": snapshot.read_window_end.isoformat(),
        "services": build_graph_services(snapshot),
    }
    return snapshot, topology


class GroundedResourceIdentityTests(unittest.TestCase):
    def test_backup_only_partial_read_cannot_prove_a_live_database(self):
        source = plan("aws_db_instance", {"id": "payments", "identifier": "payments"})

        def response(operation, params):
            if operation == "DescribeDBSnapshots":
                return {
                    "DBSnapshots": [
                        {
                            "DBSnapshotIdentifier": "manual-copy",
                            "DBInstanceIdentifier": "payments",
                        }
                    ]
                }
            self.assertEqual(operation, "DescribeDBInstances")
            return {"DBInstances": []}

        snapshot, topology = collect_graph(source, response)
        (read,) = snapshot.resources
        self.assertEqual(read.status.value, "partial")
        self.assertTrue(any(f.value == "manual-copy" for f in read.facts))
        changes = parse_terraform("plan.json", json.dumps(source).encode())
        impact = compute_blast_radius(changes, topology)
        self.assertFalse(impact.affected)
        self.assertEqual(impact.unmatched_resources, [changes[0].resource_id])

    def test_generation_scoped_matching_and_ownership(self):
        source = plan("aws_instance", {"id": "i-aaaaaaaa"})
        deposed = copy.deepcopy(source["resource_changes"][0])
        deposed.update(
            deposed="test-generation",
            change={
                "before": {"id": "i-bbbbbbbb"},
                "after": None,
                "actions": ["delete"],
            },
        )
        source["resource_changes"].append(deposed)

        def response(operation, params):
            if operation == "DescribeInstances":
                return {
                    "Reservations": [
                        {"Instances": [{"InstanceId": params["InstanceIds"][0]}]}
                    ]
                }
            self.assertEqual(operation, "DescribeInstanceAttribute")
            return {
                "InstanceId": params["InstanceId"],
                "DisableApiTermination": {"Value": True},
            }

        snapshot, topology = collect_graph(source, response)
        current, retired = parse_terraform("plan.json", json.dumps(source).encode())
        key = next(
            r.identity.address
            for r in snapshot.resources
            if r.identity.physical_id == "i-bbbbbbbb"
        )
        self.assertEqual(retired.resource_id, current.resource_id)
        self.assertEqual(retired.aws_topology_resource_id, key)
        self.assertNotIn("test-generation", retired.model_dump_json())
        for node in topology["services"]:
            node["live_owners"] = ["@retiring" if node["id"] == key else "@current"]

        def verify(change, expected_key):
            result = compute_blast_radius([change], topology)
            batch = ParseBatchResult(
                files=[
                    ParsedFileResult(
                        file_name="plan.json",
                        tool="terraform",
                        status="parsed",
                        changes=[change],
                    )
                ]
            )
            owners = build_ownership_context(batch, topology=topology).owner_signals
            if expected_key is None:
                self.assertEqual(result.affected, [])
                self.assertTrue(result.unmatched_resources)
                self.assertFalse(owners)
            else:
                self.assertEqual(
                    [node.service_id for node in result.affected], [expected_key]
                )
                self.assertEqual(
                    [s.owners for s in owners],
                    [["@retiring"] if expected_key == key else ["@current"]],
                )

        verify(retired, key)
        verify(current, current.resource_id)
        # Retained internal keys survive a caller dropping ancillary metadata;
        # arbitrary parser metadata must not make current generation lookup fail.
        stripped = retired.model_copy(update={"metadata": {}})
        verify(stripped, key)
        current.metadata["unsupported_fields"] = 42
        verify(current, current.resource_id)
        # A persisted legacy change with no exact generation cannot select the
        # current object's dependencies even if a legacy alias would match.
        unknown = UnifiedChange.model_validate(retired.model_dump())
        unknown.metadata["resource_aliases"] = [current.resource_id]
        verify(unknown, None)
        topology["services"] = [n for n in topology["services"] if n["id"] != key]
        verify(retired, None)
        self.assertEqual(
            compute_blast_radius([retired], topology).unmatched_resources, [key]
        )
        topology["metadata"]["import"]["source_type"] = "custom"
        self.assertEqual(
            compute_blast_radius([retired], topology).affected[0].service_id,
            current.resource_id,
        )

    def test_new_plan_must_match_screened_observed_identity(self):
        from cloud.redaction import redact_snapshot

        prior = {"id": "i-aaaaaaaa", "region": "us-east-1"}
        captured = plan("aws_instance", prior)

        def response(operation, params):
            if operation == "DescribeInstances":
                return {
                    "Reservations": [
                        {"Instances": [{"InstanceId": params["InstanceIds"][0]}]}
                    ]
                }
            return {
                "InstanceId": params["InstanceId"],
                "DisableApiTermination": {"Value": False},
            }

        snapshot, topology = collect_graph(captured, response)
        observed = redact_snapshot(snapshot)
        topology["services"] = build_graph_services(observed)
        (node,) = topology["services"]
        node["live_owners"] = ["@instance-owner"]
        self.assertNotIn("i-aaaaaaaa", json.dumps(node["aws_identity"]))
        for expected, action, before in (
            (True, "update", prior),
            (True, "delete", {"id": "i-aaaaaaaa"}),
            (False, "create", None),
            (False, "create", prior),
            (False, "update", {"id": "i-bbbbbbbb"}),
            (False, "update", {"id": "i-aaaaaaaa", "region": "us-west-2"}),
            (False, "update", {}),
            (False, "update", None),
        ):
            with self.subTest(action=action, before=before):
                next_plan = plan("aws_instance", prior, actions=[action])
                next_plan["resource_changes"][0]["change"]["before"] = before
                changes = parse_terraform("plan.json", json.dumps(next_plan).encode())
                (change,) = changes
                result = compute_blast_radius(changes, topology)
                self.assertEqual(bool(result.direct_count), expected)
                self.assertEqual(
                    result.unmatched_resources, [] if expected else [change.resource_id]
                )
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
                owners = build_ownership_context(batch, topology=topology)
                self.assertEqual(
                    [s.owners for s in owners.owner_signals],
                    [["@instance-owner"]] if expected else [],
                )

    def test_complete_arn_and_name_do_not_hide_conflicting_explicit_selectors(self):
        from cloud.redaction import redact_snapshot

        arn = "arn:aws:iam::000000000000:role/team/source"
        recorded = {"id": "source", "name": "source", "arn": arn}
        snapshot, topology = collect_graph(
            plan("aws_iam_role", recorded),
            lambda *_: {"Role": {"RoleName": "source", "Arn": arn}},
        )

        def impact(before):
            changes = parse_terraform(
                "proposal.json", json.dumps(plan("aws_iam_role", before)).encode()
            )
            return compute_blast_radius(changes, topology)

        self.assertEqual(impact(recorded).direct_count, 1)
        self.assertEqual(impact({"id": arn}).direct_count, 1)
        self.assertEqual(impact({"arn": arn}).direct_count, 1)
        for mismatch in (
            {"id": "another"},
            {"arn": arn.replace("000000000000", "111111111111")},
            {"region": "eu-west-1"},
            {"name": "another"},
        ):
            with self.subTest(mismatch=mismatch):
                self.assertEqual(
                    impact({**recorded, **mismatch}).unmatched_resources,
                    ["aws_iam_role.example"],
                )
        topology["services"] = build_graph_services(redact_snapshot(snapshot))
        # No full ARN survives default account masking. Neither same-shaped
        # account can be verified from the remaining name and address.
        self.assertEqual(impact(recorded).direct_count, 0)
        self.assertEqual(
            impact(
                {**recorded, "arn": arn.replace("000000000000", "111111111111")}
            ).direct_count,
            0,
        )
        self.assertEqual(impact({"id": "source", "name": "source"}).direct_count, 1)
        # A topology persisted before identity evidence existed cannot affirm
        # an explicit match. Re-importing its retained snapshot restores proof.
        topology["services"][0].pop("aws_identity")
        self.assertEqual(impact({"id": "source", "name": "source"}).direct_count, 0)
