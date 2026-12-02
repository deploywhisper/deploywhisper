"""Select the identity a bounded AWS request actually read."""

from __future__ import annotations

import re
from typing import TypeGuard

from cloud.aws.allowlist import _CATALOG
from cloud.aws.response_status import _DIRECT
from cloud.base import ReadStatus, ResourceRead


# These returned identifiers are independent of the API's lookup parameter.
# For example, GetRole verifies the role name and returns its current ARN/path.
_RETURNED_IDENTIFIERS = {
    "aws_security_group": {"arn": "security_group.SecurityGroups.0.SecurityGroupArn"},
    "aws_subnet": {"arn": "subnet.Subnets.0.SubnetArn"},
    "aws_ebs_volume": {"arn": "volume.Volumes.0.VolumeArn"},
    "aws_iam_role": {"arn": "role.Role.Arn", "unique_id": "role.Role.RoleId"},
    "aws_iam_instance_profile": {"arn": "instance_profile.InstanceProfile.Arn"},
    "aws_eks_cluster": {"arn": "eks_cluster.cluster.arn"},
    "aws_dynamodb_table": {"arn": "table.Table.TableArn"},
    "aws_db_instance": {
        "arn": "db.DBInstances.0.DBInstanceArn",
        "id": "db.DBInstances.0.DbiResourceId",
    },
    "aws_rds_cluster": {"arn": "db_cluster.DBClusters.0.DBClusterArn"},
    "aws_autoscaling_group": {"arn": "asg.AutoScalingGroups.0.AutoScalingGroupARN"},
    "aws_sqs_queue": {"arn": "queue.Attributes.QueueArn"},
    "aws_lambda_event_source_mapping": {
        "id": "event_mapping.EventSourceMappings.0.UUID",
        "arn": "event_mapping.EventSourceMappings.0.EventSourceMappingArn",
    },
}


# EC2 Describe responses for these types identify the resource owner and ID
# separately. A shared VPC, ENI or route table can belong to a different
# account, so only use the returned owner for those ARNs.
_EC2_OWNER = {
    "aws_instance": ("instance.Reservations.0.OwnerId", "instance"),
    "aws_network_interface": ("eni.NetworkInterfaces.0.OwnerId", "network-interface"),
    "aws_vpc": ("vpc.Vpcs.0.OwnerId", "vpc"),
    "aws_route_table": ("route_table.RouteTables.0.OwnerId", "route-table"),
}


def _text(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and bool(value)
        and not any(marker in value.casefold() for marker in ("[redacted", "[blocked"))
    )


def verified_selectors(
    read: ResourceRead, account: str | None = None
) -> dict[str, str]:
    """Use checked request parameters and returned identity fields, never idle plan hints."""
    identity = read.identity
    kind = identity.resource_type
    family = _CATALOG["families"].get(kind)
    if not family or read.status not in (ReadStatus.READ, ReadStatus.PARTIAL):
        return {}
    facts = {fact.name: fact.value for fact in read.facts}
    observed_operations = {path.split(".", 1)[0] for path in facts}
    request = {"id": identity.physical_id, "name": identity.name, "arn": identity.arn}
    result: dict[str, str] = {}
    for capability in family["operations"]:
        operation = _CATALOG["operations"][capability]
        if operation["relation"] != "direct" or (
            read.status == ReadStatus.PARTIAL and capability not in observed_operations
        ):
            continue
        # Only exact resource-valued parameters prove selectors. Unrelated
        # hints (for example an ARN provided alongside an IAM RoleName) do not.
        for parameter, template in operation["params"].items():
            if isinstance(template, list) and len(template) == 1:
                template = template[0]
            if not isinstance(template, str) or template not in (
                "${id}",
                "${name}",
                "${arn}",
                "${canonical_queue_url}",
            ):
                continue
            selector = template[2:-1]
            selector = "id" if selector == "canonical_queue_url" else selector
            value: object = request[selector]
            direct = _DIRECT.get(capability)
            if direct and parameter == direct[2]:
                container, field, _ = direct
                parts = [capability, container.replace("[]", ".0"), field]
                path = ".".join(part for part in parts if part)
                if path in facts:
                    value = facts[path]
            if _text(value):
                result[selector] = value

    for selector, path in _RETURNED_IDENTIFIERS.get(kind, {}).items():
        if path in facts:
            returned = facts[path]
            if _text(returned):
                result[selector] = returned
            else:
                result.pop(selector, None)

    if identity.region:
        result["region"] = identity.region
    if kind in _EC2_OWNER and "id" in result and identity.region:
        path, resource = _EC2_OWNER[kind]
        # DescribeInstances by ID is account-local; older snapshots might
        # lack reservation OwnerId. Shared resource lookups need owner proof.
        owner = facts.get(path, account if kind == "aws_instance" else None)
        if isinstance(owner, str) and re.fullmatch(
            r"[0-9]{12}|\[MASKED_ACCOUNT\]", owner
        ):
            result["arn"] = (
                f"arn:aws:ec2:{identity.region}:{owner}:{resource}/{result['id']}"
            )
    if kind == "aws_lambda_function" and "arn" in result:
        _, marker, function = result["arn"].partition(":function:")
        if marker and function:
            result["id"] = function.split(":", 1)[0]
    if kind == "aws_s3_bucket" and "name" in result:
        result["arn"] = "arn:aws:s3:::" + result["name"]
    if kind == "aws_sqs_queue" and "arn" in result:
        result["name"] = result["arn"].rsplit(":", 1)[-1]
    if kind == "aws_route53_record":
        # Terraform's composite record ID includes the exact queried zone.
        # Snapshots lacking that parameter cannot prove it from the name alone.
        zone = facts.get("record.query.HostedZoneId")
        name = facts.get("record.ResourceRecordSets.0.Name")
        record_type = facts.get("record.ResourceRecordSets.0.Type")
        variant = facts.get("record.ResourceRecordSets.0.SetIdentifier")
        if _text(zone) and _text(name) and _text(record_type):
            parts = [zone, name.rstrip(".").lower().replace("\\052", "*"), record_type]
            if _text(variant):
                parts.append(variant)
            result["id"] = "_".join(parts)
    return result
