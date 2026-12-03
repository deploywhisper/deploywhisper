"""Stable resource-generation keys and exact Terraform-to-AWS identity comparisons."""

from hashlib import sha256
import hmac
import json


def deposed_resource_address(address: str, deposed: str) -> str:
    digest = sha256(json.dumps([address, deposed]).encode()).hexdigest()
    suffix = f"#deposed:{digest}"
    return address[: 2048 - len(suffix)] + suffix


# These are resource selectors accepted by the bounded AWS collector. A Route 53
# record name alone cannot distinguish record sets in different hosted zones.
AWS_NAME_SELECTORS = {
    "aws_autoscaling_group": ("name", "id"),
    "aws_db_instance": ("identifier", "id"),
    "aws_rds_cluster": ("cluster_identifier", "id"),
    "aws_s3_bucket": ("bucket", "id", "name"),
    "aws_iam_role": ("name", "id"),
    "aws_iam_instance_profile": ("name", "id"),
    "aws_eks_cluster": ("name", "id"),
    "aws_dynamodb_table": ("name", "id"),
    "aws_sqs_queue": ("name", "queue_name"),
    "aws_route53_record": ("name",),
}


def _proof(value: object) -> str | None:
    """Only exact, unmasked scalar identifiers can contribute equality evidence."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or (len(value) == 12 and value.isdecimal())
        or any(
            marker in value.casefold()
            for marker in ("[masked", "[redacted", "[blocked")
        )
    ):
        return None
    return sha256(value.encode("utf-8")).hexdigest()


def observed_aws_identity(
    *, resource_type, physical_id, arn, name, region, unique_id=None
):
    """Build comparisons from the screened observation. Omit masked identifiers."""
    if physical_id is None and "id" in AWS_NAME_SELECTORS.get(resource_type, ()):
        physical_id = name
    if not arn and isinstance(physical_id, str) and physical_id.startswith("arn:"):
        arn = physical_id
    return {
        "type": resource_type,
        **{
            key: digest
            for key, value in (
                ("id", physical_id),
                ("arn", arn),
                ("name", name),
                ("region", region),
                ("unique_id", unique_id),
            )
            if (digest := _proof(value))
        },
    }


def prior_aws_identity(resource_type, before, sensitive):
    """Transient comparisons; public parsed changes continue to omit prior selectors."""
    if (
        not isinstance(before, dict)
        or sensitive is True
        or not isinstance(resource_type, str)
        or not resource_type.startswith("aws_")
    ):
        return {}
    selectors = {"id": "id", "uuid": "id", "arn": "arn", "region": "region"}
    if resource_type == "aws_iam_role":
        selectors["unique_id"] = "unique_id"
    if resource_type != "aws_route53_record":
        for field in AWS_NAME_SELECTORS.get(resource_type, ()):
            if before.get(field):
                if field != "id":
                    selectors[field] = "name"
                break
    result = {"type": resource_type}
    for field, key in selectors.items():
        value = before.get(field)
        if value is None or value == "":
            continue
        if sensitive and (not isinstance(sensitive, dict) or sensitive.get(field)):
            return {}
        # Terraform providers may expose the same ARN through id, arn or both.
        if key == "id" and isinstance(value, str) and value.startswith("arn:"):
            key = "arn"
        digest = _proof(value)
        if digest is None or (key in result and result[key] != digest):
            return {}
        result[key] = digest
    if before.get("account_id"):
        arn = before.get("arn") or before.get("id")
        if (
            not isinstance(arn, str)
            or not arn.startswith("arn:")
            or arn.split(":", 5)[4:5] != [before["account_id"]]
        ):
            return {}
    return result if result.keys() & {"id", "arn", "name", "unique_id"} else {}


def masked_selector_proof(
    key: bytes, address: str, resource_type: str, field: str, selector_digest: str
) -> str:
    """Compare one selector inside its authorized scope, resource and generation."""
    message = json.dumps(
        ["aws-selector-v1", address, resource_type, field, selector_digest],
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    return hmac.digest(key, message, "sha256").hex()
