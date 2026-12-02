"""Scope-local comparison of provider identities that require account masking."""

from __future__ import annotations

import re
import secrets

from sqlalchemy.orm import Session

from cloud.base import LiveContextSnapshot, ReadStatus, build_snapshot
from cloud.redaction import mask_account_text
from models.repositories.settings import (
    PRIVATE_IDENTITY_KEY_PREFIX,
    delete_setting,
    get_setting,
    upsert_setting,
)
from parsers.terraform_identity import masked_selector_proof, _proof


def clear_scope_key(session: Session, project_id: int) -> None:
    """Invalidate the old secret inside the project configuration transaction."""
    delete_setting(session, f"{PRIVATE_IDENTITY_KEY_PREFIX}{project_id}", commit=False)


def read_scope_key(session: Session, project_id: int, scope_id: str) -> bytes | None:
    """Internal lookup after the caller has authorized the retained import and scope."""
    row = get_setting(session, f"{PRIVATE_IDENTITY_KEY_PREFIX}{project_id}")
    if row is None:
        return None
    scope, _, encoded = row.value.partition(":")
    if scope != scope_id:
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", encoded):
        raise ValueError("invalid_cloud_identity_key")
    return bytes.fromhex(encoded)


def _collection_key(session: Session, snapshot: LiveContextSnapshot) -> bytes:
    key = read_scope_key(session, snapshot.project_id, snapshot.scope_id)
    if key is None:
        # The collection transaction reserves the writer before doing any reads.
        key = secrets.token_bytes(32)
        upsert_setting(
            session,
            key=f"{PRIVATE_IDENTITY_KEY_PREFIX}{snapshot.project_id}",
            value=f"{snapshot.scope_id}:{key.hex()}",
            commit=False,
        )
    return key


def _local_selector(field, value, selectors, identity, account):
    if value.startswith("arn:"):
        return value.split(":", 5)[4:5] == [account]
    # Numeric runs in provider-issued IDs can resemble account numbers. The
    # ARN returned in the same selected row can corroborate their local scope.
    if field == "unique_id" and identity.resource_type == "aws_iam_role":
        return selectors.get("arn", "").startswith(f"arn:aws:iam::{account}:role/")
    if field == "id" and identity.resource_type == "aws_lambda_event_source_mapping":
        return (
            selectors.get("arn")
            == (
                f"arn:aws:lambda:{identity.region}:{account}:event-source-mapping:{value}"
            )
            or account in value
        )
    return account in value


def bind_masked_selectors(
    session: Session,
    raw: LiveContextSnapshot,
    screened: LiveContextSnapshot,
    address_map: dict[str, str],
) -> LiveContextSnapshot:
    """Mint proofs only for verified facts changed exclusively by account masking."""
    from cloud.aws.graph_identity import verified_selectors

    raw_by_address = {
        address_map[read.identity.address]: read for read in raw.resources
    }
    key = None
    rows = []
    for read in screened.resources:
        if read.masked_selector_proofs:
            raise ValueError("provider_supplied_identity_proof")
        tokens = []
        if read.status in {ReadStatus.READ, ReadStatus.PARTIAL}:
            before = verified_selectors(
                raw_by_address[read.identity.address], account=raw.scope
            )
            after = verified_selectors(read, account=screened.scope)
            for field in ("arn", "id", "name", "unique_id"):
                value = before.get(field)
                if not value or value == after.get(field):
                    continue
                if not _local_selector(field, value, before, read.identity, raw.scope):
                    continue
                if mask_account_text(value, (raw.scope,)) != after.get(field):
                    continue
                digest = _proof(value)
                if digest is None:
                    continue
                if key is None:
                    key = _collection_key(session, screened)
                tokens.append(
                    (
                        field,
                        masked_selector_proof(
                            key,
                            read.identity.address,
                            read.identity.resource_type,
                            field,
                            digest,
                        ),
                    )
                )
        rows.append(
            read.model_copy(update={"masked_selector_proofs": tuple(tokens)})
            if tokens
            else read
        )
    if key is None:
        return screened
    return build_snapshot(
        **screened.model_dump(exclude={"resources", "digest"}), resources=tuple(rows)
    )
