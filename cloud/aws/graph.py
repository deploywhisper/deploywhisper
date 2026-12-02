"""Derive downstream impact from bounded AWS observations without further reads."""

from __future__ import annotations

from collections import defaultdict
from fnmatch import fnmatchcase
from hashlib import sha256
import json
import re
from typing import TypeGuard

from cloud.aws.allowlist import _CATALOG
from cloud.aws.graph_identity import verified_selectors
from cloud.base import LiveContextSnapshot, ReadStatus
from parsers.terraform_identity import observed_aws_identity
from services.content_security import REDACTED


def _identifier(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and REDACTED not in value
        and "*" not in value
    )


def _unambiguous(value):
    return _identifier(value) and "[MASKED_ACCOUNT]" not in value


def _exact_address(value: object) -> TypeGuard[str]:
    """An asterisk inside a quoted Terraform index is literal address data."""
    if not isinstance(value, str) or not value.strip():
        return False
    if REDACTED in value or "[MASKED_ACCOUNT]" in value:
        return False
    if "*" not in value:
        return True
    # Strip complete quoted indices only for this check. The original address
    # remains the dictionary key, including any escaped characters in an index.
    return "*" not in re.sub(r'\["(?:[^"\\]|\\.)*"\]', "", value)


def _lb_dns(value):
    if not _unambiguous(value):
        return None
    hostname = value.lower().rstrip(".").removeprefix("dualstack.")
    if re.fullmatch(
        r"(?:[a-z0-9-]+\.)+(?:elb\.[a-z0-9-]+|[a-z0-9-]+\.elb)\.amazonaws\.com",
        hostname,
    ):
        return hostname
    return None


def _rds_peer(kind, value, local):
    # Only the account component may have lost information. An identifier
    # containing another masking marker cannot prove a unique peer.
    if local is True and re.fullmatch(
        r"arn:aws:rds:[a-z0-9-]+:\[MASKED_ACCOUNT\]:(db|cluster):[A-Za-z0-9-]+", value
    ):
        return ("aws_local_rds_arn", value)
    return (kind, value)


def _relationships(read, mapping_anchors):
    """Yield (dependent, dependency) pairs. None denotes the observed resource."""
    facts = {f.name: f.value for f in read.facts}
    for path, value in facts.items():
        if not _identifier(value):
            continue
        key = re.sub(r"\.\d+(?=\.|$)", ".#", path)
        if key in {
            "security_group.SecurityGroups.#.IpPermissions.#.UserIdGroupPairs.#.GroupId",
            "security_group.SecurityGroups.#.IpPermissionsEgress.#.UserIdGroupPairs.#.GroupId",
            "instance.Reservations.#.Instances.#.SecurityGroups.#.GroupId",
            "lb.LoadBalancers.#.SecurityGroups.#",
        }:
            yield None, ("aws_security_group", value)
        elif key in {
            "sg_reverse_in.SecurityGroups.#.GroupId",
            "sg_reverse_out.SecurityGroups.#.GroupId",
        }:
            yield ("aws_security_group", value), None
        elif key == "lb_groups.TargetGroups.#.TargetGroupArn":
            yield None, ("aws_lb_target_group", value, facts.get("peer." + path))
        elif key == "target_group.TargetGroups.#.LoadBalancerArns.#":
            yield ("aws_lb", value, facts.get("peer." + path)), None
        elif key == "target_health.TargetHealthDescriptions.#.Target.Id":
            target_type = facts.get("target_group.TargetGroups.0.TargetType")
            if target_type in (None, "instance") and re.fullmatch(
                r"i-[a-f0-9]{8}(?:[a-f0-9]{9})?", value
            ):
                kind = "aws_instance"
            elif (
                target_type == "lambda"
                and value.startswith("arn:aws:lambda:")
                and ":function:" in value
            ):
                kind = "aws_lambda_function"
            elif (
                target_type == "alb"
                and value.startswith("arn:aws:elasticloadbalancing:")
                and ":loadbalancer/app/" in value
            ):
                kind = "aws_lb"
            else:
                kind = "aws_target_endpoint"
            yield None, (kind, value, facts.get("peer." + path))
        elif key == "record.ResourceRecordSets.#.AliasTarget.DNSName":
            dns = _lb_dns(value)
            if dns:
                zone = facts.get(path.rsplit(".", 1)[0] + ".HostedZoneId")
                yield None, ("aws_lb_dns", dns, zone)
        elif key in {
            "db.DBInstances.#.ReadReplicaDBInstanceIdentifiers.#",
            "db_cluster.DBClusters.#.ReadReplicaIdentifiers.#",
        }:
            yield (
                _rds_peer(
                    read.identity.resource_type, value, facts.get("local." + path)
                ),
                None,
            )
        elif key == "db.DBInstances.#.ReadReplicaSourceDBInstanceIdentifier":
            yield None, _rds_peer("aws_db_instance", value, facts.get("local." + path))
        elif key in {
            "event_mapping.EventSourceMappings.#.UUID",
            "function_mappings.EventSourceMappings.#.UUID",
            "queue_mappings.EventSourceMappings.#.UUID",
        }:
            prefix = path.rsplit(".", 1)[0]
            mapping = (
                None
                if path.startswith("event_mapping.")
                else ("aws_lambda_event_source_mapping", value)
            )
            function = facts.get(prefix + ".FunctionArn")
            source = facts.get(prefix + ".EventSourceArn")
            # The reverse query verifies its filtered ARN before projection.
            # Keep that endpoint anchored even when the account is masked later.
            if path.startswith("function_mappings."):
                yield None, mapping
            elif _identifier(function):
                anchored = (
                    read.identity.region,
                    value,
                    "FunctionArn",
                    function,
                ) in mapping_anchors
                if not anchored:
                    yield ("aws_lambda_function", function), mapping
            if path.startswith("queue_mappings."):
                yield mapping, None
            elif _identifier(source):
                kind = (
                    "aws_sqs_queue"
                    if source.startswith("arn:aws:sqs:")
                    else "aws_event_source"
                )
                anchored = (
                    read.identity.region,
                    value,
                    "EventSourceArn",
                    source,
                ) in mapping_anchors
                if not anchored:
                    yield mapping, (kind, source)
        elif re.fullmatch(
            r"role\.Role\.AssumeRolePolicyDocument\.Statement(?:\.#)?\.Principal\.(AWS|Service)(?:\.#)?",
            key,
        ):
            # Describe the principal reference in an Allow statement. The compact
            # policy projection cannot establish effective permission.
            stmt = path.split(".Principal.", 1)[0]
            if facts.get(stmt + ".Effect") == "Allow" and any(
                isinstance(action, str)
                and "[" not in action
                and fnmatchcase("sts:assumerole", action.lower())
                for field, action in facts.items()
                if field == stmt + ".Action" or field.startswith(stmt + ".Action.")
            ):
                kind = "aws_iam_role" if ":role/" in value else "aws_iam_principal"
                if (
                    kind == "aws_iam_role"
                    and "[MASKED_ACCOUNT]" in value
                    and facts.get("local." + path) is True
                ):
                    yield None, ("aws_local_iam_role", value)
                else:
                    yield None, (kind, value)


def _partial_read_proves_existence(read):
    """Only selected facts from an identity-verified read of this family count."""
    family = _CATALOG["families"].get(read.identity.resource_type, {})
    for fact in read.facts:
        operation, _, field = fact.name.partition(".")
        if operation not in family.get("operations", ()) or field.startswith(
            "expansion."
        ):
            continue
        # The projected mapping list is narrowed to the requested UUID before
        # facts are emitted. Parent-filtered backup and reverse lists cannot
        # independently establish existence of the parent.
        if (
            (
                _CATALOG["operations"][operation]["relation"] == "direct"
                or operation == "event_mapping"
            )
            and fact.value is not None
            and REDACTED not in str(fact.value)
        ):
            return True
    return False


def build_graph_services(snapshot: LiveContextSnapshot) -> list[dict]:
    """Use plan addresses only for observed nodes and isolate external endpoints."""
    if snapshot.provider != "aws":
        raise ValueError("AWS graph requires an AWS snapshot")
    nodes = {}
    aliases = defaultdict(set)
    observed = []
    downstream = defaultdict(set)
    mapping_anchors = set()
    observed_by_address = {}

    def alias(kind, value, region):
        # ARNs contain their own region/account. IAM and ELB DNS are global keys.
        scope = (
            ""
            if value.startswith("arn:")
            or kind in {"aws_iam_principal", "aws_iam_role", "aws_lb_dns"}
            else region
        )
        return kind, scope, value

    for read in snapshot.resources:
        identity = read.identity
        if read.status not in {
            ReadStatus.READ,
            ReadStatus.PARTIAL,
        } or not _exact_address(identity.address):
            continue
        if read.status == ReadStatus.PARTIAL and not _partial_read_proves_existence(
            read
        ):
            continue
        address = identity.address
        observed.append(read)
        selectors = verified_selectors(read, account=snapshot.scope)
        observed_by_address[address] = (identity.resource_type, selectors)
        nodes[address] = {
            "id": address,
            "label": address,
            "resource_keys": [address],
            "aws_identity": observed_aws_identity(
                resource_type=identity.resource_type,
                physical_id=selectors.get("id"),
                arn=selectors.get("arn"),
                name=selectors.get("name"),
                region=selectors.get("region"),
                unique_id=selectors.get("unique_id"),
            ),
        }
        if read.masked_selector_proofs:
            nodes[address]["aws_masked_identity"] = dict(read.masked_selector_proofs)
        for value in (selectors.get("id"), selectors.get("arn"), selectors.get("name")):
            if _unambiguous(value):
                aliases[alias(identity.resource_type, value, identity.region)].add(
                    address
                )
        facts = {f.name: f.value for f in read.facts}
        for fact in read.facts:
            if fact.name == "lb.LoadBalancers.0.DNSName" and (
                dns := _lb_dns(fact.value)
            ):
                zone = facts.get("lb.LoadBalancers.0.CanonicalHostedZoneId")
                if _unambiguous(zone):
                    aliases[("aws_lb_dns", zone, dns)].add(address)
            # A list filtered on the function or event source confirms that side
            # of this UUID. Other reads of that mapping need no phantom peer.
            if re.fullmatch(
                r"(?:queue_mappings|function_mappings)\.EventSourceMappings\.\d+\.UUID",
                fact.name,
            ) and _identifier(fact.value):
                field = (
                    "FunctionArn"
                    if fact.name.startswith("function_mappings.")
                    else "EventSourceArn"
                )
                arn = facts.get(fact.name.rsplit(".", 1)[0] + "." + field)
                if _identifier(arn):
                    mapping_anchors.add((identity.region, fact.value, field, arn))
            if fact.name in {
                "db.DBInstances.0.DBInstanceArn",
                "db_cluster.DBClusters.0.DBClusterArn",
            } and _identifier(fact.value):
                endpoint = _rds_peer(
                    identity.resource_type, fact.value, facts.get("local." + fact.name)
                )
                if endpoint[0] == "aws_local_rds_arn":
                    aliases[("aws_local_rds_arn", "", fact.value)].add(address)
            if fact.name == "role.Role.Arn" and _identifier(fact.value):
                if _unambiguous(fact.value):
                    aliases[alias("aws_iam_role", fact.value, identity.region)].add(
                        address
                    )
                role_path = fact.value.partition(":role/")[2]
                if facts.get("local.role.Role.Arn") is True and _unambiguous(role_path):
                    aliases[("aws_local_iam_role", "", fact.value)].add(address)

    def resolve(endpoint, identity):
        if endpoint is None:
            return identity.address
        kind, value, *peer = endpoint
        if kind != "aws_lb_dns" and peer and _exact_address(peer[0]):
            target = observed_by_address.get(peer[0])
            if (
                target
                and target[0] == kind
                and value in (target[1].get("arn"), target[1].get("id"))
            ):
                return peer[0]
        key = (
            (kind, peer[0], value)
            if kind == "aws_lb_dns"
            else alias(kind, value, identity.region)
        )
        # A masked ARN identifies a relationship within its read, but cannot
        # identify a particular account or join endpoints across observations.
        if (
            not _unambiguous(value)
            and kind != "aws_local_rds_arn"
            and not (
                kind == "aws_local_iam_role"
                and _unambiguous(value.partition(":role/")[2])
            )
        ):
            key = (*key, identity.address)
        matches = aliases.get(key, ())
        if len(matches) == 1:
            return next(iter(matches))
        digest = sha256(json.dumps((snapshot.scope_id, *key)).encode()).hexdigest()
        node_id = f"aws-ref:{kind}:{digest}"
        nodes.setdefault(node_id, {"id": node_id, "label": value, "resource_keys": []})
        return node_id

    for read in observed:
        for dependent, dependency in _relationships(read, mapping_anchors):
            source = resolve(dependency, read.identity)
            target = resolve(dependent, read.identity)
            if source != target:
                downstream[source].add(target)
    return [
        {**nodes[key], "downstream": sorted(downstream[key])} for key in sorted(nodes)
    ]
