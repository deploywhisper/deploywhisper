"""Synthetic AWS responses replayed through the collector's bounded projection."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest
from unittest.mock import Mock

from cloud.aws.allowlist import _CATALOG
from cloud.aws.graph import build_graph_services
from cloud.aws.projection import project_response
from cloud.base import ResourceIdentity, ResourceRead, build_snapshot
from cloud.redaction import redact_snapshot
from cloud.collection import AwsPlanCollector
from cloud.reflection import (
    BoundCall,
    ReflectionTarget,
    build_manifest,
    extract_resources,
)
from tests.test_cloud.test_reflection import plan

REGION = "us-east-1"
ACCOUNT = "000000000000"
TARGET = ReflectionTarget(account_id=ACCOUNT, regions=(REGION,))
TG = f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:targetgroup/example/0000000000000001"
LB = f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/app/example/0000000000000001"
INSTANCE = "i-0abcdeffedcba1234"


def projected(kind, name, capability, params, body, expected=(), *, scope_resources=()):
    entry = BoundCall(
        address=f"{kind}.fixture",
        capability=capability,
        region=REGION,
        parameters_json=json.dumps(params),
        expected=expected,
        hop=0,
        reason="direct",
        max_results=100,
    )
    scope = (None, TARGET, scope_resources)
    if capability in {"target_health", "function_mappings", "queue_mappings"}:
        fields = {"id": name} if capability == "target_health" else {"arn": name}
        resources = extract_resources(plan(kind, fields), target=TARGET)
        manifest = build_manifest(resources, target=TARGET)
        entry = next(e for e in manifest.entries if e.capability == capability)
        scope = (manifest, TARGET, resources)
    result = project_response(entry, body, scope=scope)
    assert result.facts
    return ResourceRead(
        identity=ResourceIdentity(
            address=f"{kind}.fixture",
            resource_type=kind,
            region=REGION,
            physical_id=name,
        ),
        status="read" if result.complete else "partial",
        cause=None if result.complete else "partial",
        facts=result.facts,
    )


def services(*reads, mask_accounts=False):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    snapshot = build_snapshot(
        provider="aws",
        project_id=1,
        scope_id="fixture",
        scope=ACCOUNT,
        read_window_start=now,
        read_window_end=now,
        resources=reads,
    )
    return build_graph_services(
        redact_snapshot(snapshot) if mask_accounts else snapshot
    )


def graph(*reads, mask_accounts=False):
    nodes = services(*reads, mask_accounts=mask_accounts)
    by_id = {n["id"]: n["label"] for n in nodes}
    result = {}
    for n in nodes:
        result.setdefault(n["label"], set()).update(by_id[d] for d in n["downstream"])
    return result


def collect_nodes(resources, response):
    recorded = {"format_version": "1.2", "resource_changes": []}
    for address, values in resources:
        change = plan(address.split(".")[0], values)["resource_changes"][0]
        change["address"] = address
        recorded["resource_changes"].append(change)
    reflected = extract_resources(recorded, target=TARGET)
    manifest = build_manifest(reflected, target=TARGET)
    sdk = Mock()
    sdk.create_client.return_value._make_api_call.side_effect = response
    collected = AwsPlanCollector(target=TARGET, session=sdk).collect_manifest(
        manifest, resources=reflected, project_id=1, scope_id="fixture"
    )
    retained = redact_snapshot(collected.snapshot)
    assert ACCOUNT not in retained.model_dump_json()
    return {n["id"]: n for n in build_graph_services(retained)}


class GraphTests(unittest.TestCase):
    def test_sg_reference(self):
        read = projected(
            "aws_security_group",
            "sg-aaaaaaaa",
            "security_group",
            {"GroupIds": ["sg-aaaaaaaa"]},
            {
                "SecurityGroups": [
                    {
                        "GroupId": "sg-aaaaaaaa",
                        "IpPermissions": [
                            {"UserIdGroupPairs": [{"GroupId": "sg-bbbbbbbb"}]}
                        ],
                    }
                ]
            },
        )
        self.assertEqual(graph(read)["sg-bbbbbbbb"], {read.identity.address})

    def test_target_group_path(self):
        plan_input = plan("aws_lb", {"id": LB})
        plan_input["resource_changes"][0]["address"] = "aws_lb.fixture"
        resources = extract_resources(plan_input, target=TARGET)
        dns_name = "fixture-123.us-east-1.elb.amazonaws.com"
        lb = projected(
            "aws_lb",
            LB,
            "lb",
            {"LoadBalancerArns": [LB]},
            {
                "LoadBalancers": [
                    {
                        "LoadBalancerArn": LB,
                        "DNSName": dns_name,
                        "CanonicalHostedZoneId": "ZELB1",
                    }
                ]
            },
        )
        dns = projected(
            "aws_route53_record",
            "example",
            "record",
            {
                "HostedZoneId": "Z123",
                "StartRecordName": "example",
                "StartRecordType": "A",
                "MaxItems": "1",
            },
            {
                "ResourceRecordSets": [
                    {
                        "Name": "example.",
                        "Type": "A",
                        "AliasTarget": {
                            "DNSName": "dualstack." + dns_name + ".",
                            "HostedZoneId": "ZELB1",
                        },
                    }
                ]
            },
            (("Name", "example"), ("Type", "A"), ("SetIdentifier", None)),
        )
        group = projected(
            "aws_lb_target_group",
            TG,
            "target_group",
            {"TargetGroupArns": [TG]},
            {"TargetGroups": [{"TargetGroupArn": TG, "LoadBalancerArns": [LB]}]},
            scope_resources=resources,
        )
        health = projected(
            "aws_lb_target_group",
            TG,
            "target_health",
            {"TargetGroupArn": TG},
            {
                "TargetHealthDescriptions": [
                    {"Target": {"Id": INSTANCE}, "TargetHealth": {"State": "healthy"}}
                ]
            },
        )
        group = group.model_copy(update={"facts": group.facts + health.facts})
        instance = projected(
            "aws_instance",
            INSTANCE,
            "instance",
            {"InstanceIds": [INSTANCE]},
            {"Reservations": [{"Instances": [{"InstanceId": INSTANCE}]}]},
        )
        edges = graph(group, instance)
        self.assertEqual(edges[instance.identity.address], {group.identity.address})
        self.assertEqual(edges[group.identity.address], {LB})
        nodes = services(instance, group, lb, dns, mask_accounts=True)
        downstream = {n["id"]: n["downstream"] for n in nodes}
        self.assertEqual(
            downstream,
            {
                instance.identity.address: [group.identity.address],
                group.identity.address: [lb.identity.address],
                lb.identity.address: [dns.identity.address],
                dns.identity.address: [],
            },
        )
        self.assertNotIn(ACCOUNT, json.dumps(nodes))
        wrong_zone = dns.model_copy(
            update={
                "facts": tuple(
                    fact.model_copy(update={"value": "ZOTHER"})
                    if fact.name.endswith(".HostedZoneId")
                    else fact
                    for fact in dns.facts
                )
            }
        )
        self.assertEqual(
            graph(wrong_zone, lb, mask_accounts=True)[lb.identity.address], set()
        )
        # A foreign account's ARN has the same display after masking but
        # cannot create a correlation with the plan address.
        foreign = projected(
            "aws_lb_target_group",
            TG,
            "target_group",
            {"TargetGroupArns": [TG]},
            {
                "TargetGroups": [
                    {
                        "TargetGroupArn": TG,
                        "LoadBalancerArns": [LB.replace(ACCOUNT, "111111111111")],
                    }
                ]
            },
            scope_resources=resources,
        )
        self.assertNotIn(
            lb.identity.address,
            graph(foreign, lb, mask_accounts=True)[group.identity.address],
        )

    def test_bounded_collector_correlates_lb_groups_before_redaction(self):
        source = plan("aws_lb", {"id": LB})
        source["resource_changes"].extend(
            plan("aws_lb_target_group", {"id": TG})["resource_changes"]
        )
        # The peer hint carries an exact Terraform address through account masking.
        peer_address = 'aws_lb_target_group.example["*"]'
        source["resource_changes"][1]["address"] = peer_address
        resources = extract_resources(source, target=TARGET)
        manifest = build_manifest(resources, target=TARGET)
        sdk = Mock()

        def response(operation, parameters):
            if operation == "DescribeLoadBalancers":
                return {"LoadBalancers": [{"LoadBalancerArn": LB}]}
            if operation == "DescribeLoadBalancerAttributes":
                return {"Attributes": []}
            if operation == "DescribeTargetGroups":
                # The reverse call is the only response that supplies this edge.
                group = {"TargetGroupArn": TG}
                if parameters.get("LoadBalancerArn") == LB:
                    group["LoadBalancerArns"] = [LB]
                return {"TargetGroups": [group]}
            if operation == "DescribeTargetHealth":
                return {"TargetHealthDescriptions": []}
            self.fail(f"Unexpected operation {operation}")

        sdk.create_client.return_value._make_api_call.side_effect = response
        result = AwsPlanCollector(target=TARGET, session=sdk).collect_manifest(
            manifest, resources=resources, project_id=1, scope_id="fixture"
        )
        retained = redact_snapshot(result.snapshot)
        nodes = build_graph_services(retained)
        self.assertEqual(
            {n["id"]: n["downstream"] for n in nodes},
            {"aws_lb.example": [], peer_address: ["aws_lb.example"]},
        )
        self.assertNotIn(ACCOUNT, retained.model_dump_json())

    def test_dns_alias_to_elb_endpoint(self):
        dns = "fixture-123.us-east-1.elb.amazonaws.com"
        read = projected(
            "aws_route53_record",
            "fixture",
            "record",
            {
                "HostedZoneId": "Z123",
                "StartRecordName": "example",
                "StartRecordType": "A",
                "MaxItems": "1",
            },
            {
                "ResourceRecordSets": [
                    {
                        "Name": "example.",
                        "Type": "A",
                        "AliasTarget": {"DNSName": dns + "."},
                    }
                ]
            },
            (("Name", "example"), ("Type", "A"), ("SetIdentifier", None)),
        )
        self.assertEqual(graph(read)[dns], {read.identity.address})

    def test_trust_uses_allowed_assume_role_statement(self):
        arn = f"arn:aws:iam::{ACCOUNT}:role/source"
        policy = {
            "Statement": [
                {
                    "Effect": effect,
                    "Action": "sTs:AsSuMe?o*",
                    "Principal": {"AWS": principal},
                }
                for effect, principal in (("Allow", arn), ("Deny", arn + "-denied"))
            ]
        }
        policy["Statement"].append(
            {
                "Effect": "Allow",
                "Action": "sts:AssumeRoleWith*",
                "Principal": {"AWS": arn + "-other-action"},
            }
        )
        read = projected(
            "aws_iam_role",
            "app",
            "role",
            {"RoleName": "app"},
            {"Role": {"RoleName": "app", "AssumeRolePolicyDocument": policy}},
        )
        edges = graph(read)
        self.assertEqual(edges[arn], {read.identity.address})
        self.assertNotIn(arn + "-denied", edges)
        self.assertNotIn(arn + "-other-action", edges)

    def test_mapping_connects_source_to_function(self):
        fn = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:fixture"
        queue = f"arn:aws:sqs:{REGION}:{ACCOUNT}:queue"
        row = {"UUID": "fixture-id", "FunctionArn": fn, "EventSourceArn": queue}
        read = projected(
            "aws_lambda_event_source_mapping",
            "fixture-id",
            "event_mapping",
            {"FunctionName": fn, "EventSourceArn": queue, "MaxItems": 100},
            {"EventSourceMappings": [row]},
            tuple(row.items()),
        )
        edges = graph(read)
        self.assertEqual(edges[queue], {read.identity.address})
        self.assertEqual(edges[read.identity.address], {fn})

    def test_replica_downstream_of_source(self):
        read = projected(
            "aws_db_instance",
            "db",
            "db",
            {"DBInstanceIdentifier": "db"},
            {
                "DBInstances": [
                    {
                        "DBInstanceIdentifier": "db",
                        "ReadReplicaDBInstanceIdentifiers": ["replica"],
                    }
                ]
            },
        )
        self.assertEqual(graph(read)[read.identity.address], {"replica"})

    def test_verified_masked_iam_role_link_uses_observed_account_and_full_path(self):
        source = "aws_iam_role.source"
        dest = "aws_iam_role.dest"
        prefix = f"arn:aws:iam::{ACCOUNT}:role/teams/"
        resources = [(source, {"name": "source"}), (dest, {"name": "dest"})]

        def collect(principal, selected):
            def response(operation, params):
                self.assertEqual(operation, "GetRole")
                name = params["RoleName"]
                statements = []
                if name == "dest":
                    statements.append(
                        {
                            "Effect": "Allow",
                            "Action": "sts:AssumeRole",
                            "Principal": {"AWS": [principal]},
                        }
                    )
                return {
                    "Role": {
                        "RoleName": name,
                        "Arn": prefix + name,
                        "AssumeRolePolicyDocument": {"Statement": statements},
                    }
                }

            return collect_nodes(selected, response)

        nodes = collect(prefix + "source", resources)
        self.assertEqual(nodes[source]["downstream"], [dest])
        self.assertEqual(len(nodes), 2)
        from analysis.blast_radius import compute_blast_radius
        from parsers.terraform_parser import parse_terraform

        source_proposal = plan("aws_iam_role", {"name": "source"})
        source_proposal["resource_changes"][0]["address"] = source
        changes = parse_terraform("plan.json", json.dumps(source_proposal).encode())
        impact = compute_blast_radius(
            changes,
            {
                "services": list(nodes.values()),
                "metadata": {"import": {"source_type": "aws", "source_ref": "fixture"}},
            },
        )
        self.assertEqual(
            [(node.service_id, node.depth) for node in impact.affected],
            [(source, 0), (dest, 1)],
        )
        self.assertEqual(impact.unmatched_resources, [])
        for principal, selected in (
            (prefix.replace(ACCOUNT, "111111111111") + "source", resources),
            (prefix.replace("teams", "other") + "source", resources),
            (prefix + "unknown", resources),
            (
                prefix + "source",
                resources + [("aws_iam_role.duplicate", {"name": "source"})],
            ),
        ):
            with self.subTest(principal=principal, count=len(selected)):
                nodes = collect(principal, selected)
                self.assertEqual(nodes[source]["downstream"], [])
                self.assertTrue(
                    any(
                        n["downstream"] == [dest]
                        for k, n in nodes.items()
                        if k.startswith("aws-ref:")
                    )
                )

    def test_verified_lambda_and_alb_target_health_peers_survive_masking(self):
        function = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:example"
        group = "aws_lb_target_group.example"
        for target_type, address, arn in (
            ("lambda", "aws_lambda_function.example", function),
            ("alb", "aws_lb.example", LB),
        ):

            def collect(selected_type, target_id, *, duplicate=False):
                def response(operation, params):
                    if operation == "DescribeTargetGroups":
                        return (
                            {
                                "TargetGroups": [
                                    {"TargetGroupArn": TG, "TargetType": selected_type}
                                ]
                            }
                            if params.get("TargetGroupArns")
                            else {"TargetGroups": []}
                        )
                    if operation == "DescribeTargetHealth":
                        return {
                            "TargetHealthDescriptions": [
                                {
                                    "Target": {"Id": target_id},
                                    "TargetHealth": {"State": "healthy"},
                                }
                            ]
                        }
                    if operation == "DescribeLoadBalancers":
                        return {"LoadBalancers": [{"LoadBalancerArn": LB}]}
                    if operation == "DescribeLoadBalancerAttributes":
                        return {"Attributes": []}
                    if operation == "ListEventSourceMappings":
                        return {"EventSourceMappings": []}
                    if operation == "ListTags":
                        return {"Tags": {"Owner": "fixture"}}
                    if operation == "GetFunctionConcurrency":
                        return {"ReservedConcurrentExecutions": 1}
                    self.fail(operation)

                selected = [(group, {"id": TG}), (address, {"arn": arn})]
                if duplicate:
                    selected.append((address + "_duplicate", {"arn": arn}))
                return collect_nodes(selected, response)

            for selected_type, target_id, duplicate, joins in (
                (target_type, arn, False, True),
                (target_type, arn.replace(ACCOUNT, "111111111111"), False, False),
                (target_type, arn, True, False),
                ("ip", arn, False, False),
                ("ip", "192.0.2.1", False, False),
                (target_type, arn + "-unknown", False, False),
            ):
                with self.subTest(
                    type=selected_type, target=target_id, duplicate=duplicate
                ):
                    nodes = collect(selected_type, target_id, duplicate=duplicate)
                    self.assertEqual(
                        nodes[address]["downstream"], [group] if joins else []
                    )
                    if not joins:
                        self.assertTrue(
                            any(
                                n["downstream"] == [group]
                                for k, n in nodes.items()
                                if k.startswith("aws-ref:")
                            )
                        )

    def test_masked_principal_cannot_join_same_named_local_role(self):
        def role(name, trust_account):
            arn = f"arn:aws:iam::{ACCOUNT}:role/{name}"
            principal = f"arn:aws:iam::{trust_account}:role/source"
            read = projected(
                "aws_iam_role",
                name,
                "role",
                {"RoleName": name},
                {
                    "Role": {
                        "RoleName": name,
                        "Arn": arn,
                        "AssumeRolePolicyDocument": {
                            "Statement": [
                                {
                                    "Effect": "Allow",
                                    "Action": "sts:AssumeRole",
                                    "Principal": {"AWS": principal},
                                }
                            ]
                        },
                    }
                },
            )
            return read.model_copy(
                update={
                    "identity": read.identity.model_copy(
                        update={"address": f"aws_iam_role.{name}"}
                    )
                }
            )

        local = role("source", ACCOUNT)
        external = role("app", "999999999999")
        edges = graph(local, external, mask_accounts=True)
        self.assertEqual(edges[local.identity.address], set())
        self.assertIn(
            external.identity.address,
            edges["arn:aws:iam::[MASKED_ACCOUNT]:role/source"],
        )

    def test_filtered_reverse_mapping_anchors_masked_source_and_function(self):
        fn = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:fixture"
        queue = f"arn:aws:sqs:{REGION}:{ACCOUNT}:queue"
        body = {
            "EventSourceMappings": [
                {"UUID": "fixture-id", "FunctionArn": fn, "EventSourceArn": queue}
            ]
        }
        function = projected(
            "aws_lambda_function",
            fn,
            "function_mappings",
            {"FunctionName": fn, "MaxItems": 100},
            body,
        )
        source = projected(
            "aws_sqs_queue",
            queue,
            "queue_mappings",
            {"EventSourceArn": queue, "MaxItems": 100},
            body,
        )
        # Redaction can make a row partial. Include its separately collected
        # direct evidence, as the production graph requires.
        direct_function = projected(
            "aws_lambda_function",
            fn,
            "function_tags",
            {"Resource": fn},
            {"Tags": {"Owner": "team"}},
        )
        direct_queue = projected(
            "aws_sqs_queue",
            queue,
            "queue",
            {
                **_CATALOG["operations"]["queue"]["params"],
                "QueueUrl": f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/queue",
            },
            {"Attributes": {"QueueArn": queue}},
        )
        function = function.model_copy(
            update={"facts": function.facts + direct_function.facts}
        )
        source = source.model_copy(update={"facts": source.facts + direct_queue.facts})
        nodes = services(function, source, mask_accounts=True)
        self.assertEqual(len(nodes), 3)
        by_id = {n["id"]: n for n in nodes}
        (mapping_id,) = by_id[source.identity.address]["downstream"]
        self.assertEqual(by_id[mapping_id]["downstream"], [function.identity.address])
        self.assertIn(
            function.identity.address, graph(function, mask_accounts=True)["fixture-id"]
        )
        self.assertEqual(
            graph(source, mask_accounts=True)[source.identity.address], {"fixture-id"}
        )
