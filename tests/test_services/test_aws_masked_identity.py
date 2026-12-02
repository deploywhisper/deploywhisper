"""Retained, scope-bound comparisons for provider selectors hidden by account masking."""

from __future__ import annotations

import json
from unittest.mock import patch

from cloud.aws.graph import build_graph_services
from cloud.base import build_snapshot
from models.repositories.settings import list_settings
from parsers.terraform_parser import parse_terraform
from services.cloud_context_service import CloudContextError
from services.cloud_identity_service import read_scope_key
from tests.test_cloud.test_reflection import plan
from tests.test_services.test_analysis_cloud_grounding import CloudBudgetFixture


class MaskedIdentityTests(CloudBudgetFixture):
    def collect_instance(self):
        instance = "i-abcdef12345678901"
        prior = {
            "id": instance,
            "arn": f"arn:aws:ec2:us-east-1:000000000000:instance/{instance}",
        }
        source = plan("aws_instance", prior)

        def response(operation, parameters):
            result = self.response(operation, parameters)
            if operation == "DescribeInstances":
                result["Reservations"][0]["OwnerId"] = "000000000000"
                result["Reservations"][0]["Instances"][0]["Tags"] = [
                    {"Key": "Owner", "Value": "@observed"}
                ]
            return result

        self.sdk.create_client.return_value._make_api_call.side_effect = response
        return prior, self.cloud.collect_plan(self.project.id, source).snapshot

    def key_for(self, scope):
        from models.database import SessionLocal

        with SessionLocal() as session:
            return read_scope_key(session, self.project.id, scope)

    def test_comparison_key_stays_private_and_survives_reopening_database(self):
        from models import database
        from services.project_service import authorized_session
        from services.topology_service import (
            import_topology_source,
            get_topology_status,
        )

        prior, snapshot = self.collect_instance()
        (read,) = snapshot.resources
        self.assertEqual(read.status.value, "read")
        self.assertTrue(all(stamp.complete for stamp in read.call_observations))
        self.assertEqual(
            [field for field, _ in read.masked_selector_proofs],
            ["arn"],
        )
        database.engine.dispose()
        key = self.key_for(snapshot.scope_id)
        self.assertEqual(len(key), 32)
        self.assertTrue(
            import_topology_source(
                "aws", snapshot.digest, project_id=self.project.id
            ).applied
        )
        status = get_topology_status(project_id=self.project.id)
        with authorized_session() as session:
            listed = [row.value for row in list_settings(session)]
        for public in (snapshot.model_dump_json(), status.model_dump_json(), *listed):
            self.assertNotIn(key.hex(), public)
            self.assertNotIn(prior["arn"], public)

        (node,) = build_graph_services(snapshot)
        for account, expected in (("000000000000", True), ("999999999999", False)):
            changed = {**prior, "arn": prior["arn"].replace("000000000000", account)}
            (item,) = parse_terraform(
                "plan.json", json.dumps(plan("aws_instance", changed)).encode()
            )
            self.assertFalse(item.matches_aws_service(node))
            item.bind_aws_scope_key(key)
            self.assertEqual(item.matches_aws_service(node), expected)
            self.assertNotIn(key, item.__pydantic_private__.values())

        other = self.cloud.configure(self.project.id, enabled=True, provider="aws")
        self.assertNotEqual(other.scope_id, snapshot.scope_id)
        self.assertIsNone(self.key_for(snapshot.scope_id))
        _, second = self.collect_instance()
        self.assertNotEqual(self.key_for(second.scope_id), key)
        self.assertNotEqual(
            second.resources[0].masked_selector_proofs,
            snapshot.resources[0].masked_selector_proofs,
        )
        self.cloud.configure(self.project.id, enabled=False)
        self.assertIsNone(self.key_for(second.scope_id))

    def test_standalone_context_uses_the_authorized_observation_for_masked_ownership(
        self,
    ):
        from services.analysis_service import build_context_completeness
        from services.intake_service import build_parse_batch
        from services.topology_service import import_topology_source

        prior, snapshot = self.collect_instance()
        self.assertTrue(
            import_topology_source(
                "aws", snapshot.digest, project_id=self.project.id
            ).applied
        )
        batch = build_parse_batch(
            [("plan.json", json.dumps(plan("aws_instance", prior)).encode())]
        )
        context = build_context_completeness(
            batch,
            project_id=self.project.id,
            include_incident_context=False,
            topology={
                "metadata": {"import": {"source_type": "aws", "source_ref": "older"}},
                "services": [],
            },
        )
        observed = [s for s in context.owner_signals if s.source == "aws_live_tags"]
        self.assertEqual(
            [(s.owners, s.source_ref) for s in observed],
            [(["@observed"], snapshot.digest)],
        )

    def test_collector_cannot_supply_its_own_scope_proof(self):
        from cloud.collection import AwsPlanCollector

        original = AwsPlanCollector.collect_manifest

        def untrusted(collector, *args, **kwargs):
            result = original(collector, *args, **kwargs)
            observation = result.snapshot
            rows = tuple(
                read.model_copy(update={"masked_selector_proofs": (("arn", "a" * 64),)})
                for read in observation.resources
            )
            forged = build_snapshot(
                **observation.model_dump(exclude={"digest", "resources"}),
                resources=rows,
            )
            return result.model_copy(update={"snapshot": forged})

        with patch.object(AwsPlanCollector, "collect_manifest", new=untrusted):
            with self.assertRaisesRegex(CloudContextError, "invalid_observation"):
                self.collect_instance()

    def test_identity_masking_preserves_sibling_freshness_only_for_verified_account(
        self,
    ):
        from cloud.base import ResourceIdentity, ResourceRead, SnapshotFact
        from cloud.redaction import redact_snapshot
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        for account, expected in [
            ("000000000000", "read"),
            ("999999999999", "partial"),
        ]:
            with self.subTest(account=account):
                row = ResourceRead(
                    identity=ResourceIdentity(
                        address="aws_db_instance.db", resource_type="aws_db_instance"
                    ),
                    status="read",
                    facts=(
                        SnapshotFact(
                            name="db.DBInstances.0.DBInstanceArn",
                            value=f"arn:aws:rds:us-east-1:{account}:db:fixture",
                        ),
                    ),
                )
                source = build_snapshot(
                    provider="aws",
                    project_id=1,
                    scope_id="fixture",
                    scope="000000000000",
                    read_window_start=now,
                    read_window_end=now,
                    resources=(row,),
                )
                self.assertEqual(
                    redact_snapshot(source).resources[0].status.value, expected
                )

    def test_event_mapping_matches_returned_arn_and_rejects_other_accounts(self):
        from services.topology_service import import_topology_source

        uuid = "aaaaaaaa-bbbb-cccc-dddd-000000001111"
        prefix = "arn:aws:lambda:us-east-1:000000000000:"
        arn = prefix + "event-source-mapping:" + uuid
        other_uuid = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
        other_arn = prefix + "event-source-mapping:" + other_uuid
        function = prefix + "function:consumer"
        queue = "arn:aws:sqs:us-east-1:000000000000:inbox"
        prior = {
            "id": uuid,
            "uuid": uuid,
            "arn": arn,
            "function_name": function,
            "event_source_arn": queue,
        }
        family = "aws_lambda_event_source_mapping"

        def respond(operation, parameters):
            self.assertEqual(operation, "ListEventSourceMappings")
            self.assertEqual(parameters["FunctionName"], function)
            self.assertEqual(parameters["EventSourceArn"], queue)
            return {
                "EventSourceMappings": [
                    {
                        "UUID": other_uuid,
                        "FunctionArn": function,
                        "EventSourceArn": queue,
                        "EventSourceMappingArn": other_arn,
                    },
                    {
                        "UUID": uuid,
                        "FunctionArn": function,
                        "EventSourceArn": queue,
                        "EventSourceMappingArn": arn,
                        "State": "Enabled",
                    },
                ]
            }

        self.sdk.create_client.return_value._make_api_call.side_effect = respond
        snapshot = self.cloud.collect_plan(
            self.project.id, plan(family, prior)
        ).snapshot
        self.assertTrue(
            import_topology_source(
                "aws", snapshot.digest, project_id=self.project.id
            ).applied
        )
        self.assertNotIn(arn, snapshot.model_dump_json())
        self.assertNotIn(other_uuid, snapshot.model_dump_json())
        for submitted, expected in (
            (prior, True),
            ({k: v for k, v in prior.items() if k != "arn"}, True),
            ({**prior, "arn": arn.replace("000000000000", "111111111111")}, False),
            ({**prior, "arn": other_arn}, False),
        ):
            with self.subTest(submitted=submitted.get("arn")):
                report = self.real_build(
                    [("plan.json", json.dumps(plan(family, submitted)).encode())],
                    project_id=self.project.id,
                    include_narrative=False,
                    allow_llm_assistance=False,
                    include_incident_context=False,
                )
                self.assertEqual(report.blast_radius.direct_count, int(expected))
                self.assertEqual(
                    report.blast_radius.unmatched_resources,
                    [] if expected else [family + ".example"],
                )
