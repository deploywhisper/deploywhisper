"""AWS tags supplement declared ownership in report context."""

import unittest
import json
from datetime import UTC, datetime

from cloud.aws.graph import build_graph_services
from cloud.base import ResourceIdentity, ResourceRead, SnapshotFact, build_snapshot
from parsers.terraform_parser import parse_terraform
from tests.test_cloud.test_reflection import plan

from parsers.base import ParseBatchResult, ParsedFileResult
from services.ownership_service import CodeownersSource, build_ownership_context


class AwsOwnershipTests(unittest.TestCase):
    def inputs(
        self,
        source="aws",
        declared=(),
        codeowners=(),
        live=("@operations",),
        *,
        actions=None,
        mask=None,
        sensitive=(),
    ):
        name = "plan.json"
        values = {"id": "i-aaaaaaaa", "tags": {"Owner": "@old"}}
        proposal = plan(values=values, actions=actions)
        row = proposal["resource_changes"][0]
        resource = row["address"]
        tags = dict(zip(("Owner", "Team"), declared))
        change = row["change"]
        change["after"] = (
            None
            if actions == ["delete"]
            else {
                "id": values["id"],
                "tags": tags,
                "tags_all": tags,
            }
        )
        if mask:
            change.update(mask)
        raw = json.dumps(proposal).encode()
        changes = parse_terraform(name, raw)
        now = datetime.now(UTC)
        read = ResourceRead(
            identity=ResourceIdentity(
                address=resource,
                resource_type="aws_instance",
                physical_id=values["id"],
                region="us-east-1",
            ),
            status="read",
            facts=(
                SnapshotFact(
                    name="instance.Reservations.0.Instances.0.InstanceId",
                    value=values["id"],
                ),
            ),
        )
        snapshot = build_snapshot(
            provider="aws",
            project_id=1,
            scope_id="fixture",
            scope="fixture",
            resources=(read,),
            read_window_start=now,
            read_window_end=now,
        )
        services = build_graph_services(snapshot)
        # Older imports may still contain a declaration from the collection plan.
        services[0].update(live_owners=list(live), declared_owners=["@old"])
        return dict(
            parse_batch=ParseBatchResult(
                files=[
                    ParsedFileResult(
                        file_name=name,
                        tool="terraform",
                        status="parsed",
                        changes=changes,
                    )
                ]
            ),
            topology={
                "metadata": {
                    "import": {"source_type": source, "source_ref": "fixture"}
                },
                "services": services,
            },
            raw_files={name: raw},
            sensitive_values=sensitive,
            codeowners_sources=codeowners,
        )

    def context(self, *args, **kwargs):
        return build_ownership_context(**self.inputs(*args, **kwargs))

    def test_tag_only_owner(self):
        result = self.context()
        self.assertEqual(
            [(s.source, s.owners) for s in result.owner_signals],
            [("aws_live_tags", ["@operations"])],
        )
        self.assertFalse(result.unmapped_subjects)

    def test_authoritative_owners_preserved_and_conflicts_reported(self):
        result = self.context(
            declared=("@platform",),
            codeowners=(
                CodeownersSource(source_ref="CODEOWNERS", content="*.json @reviewers"),
            ),
        )
        self.assertEqual(
            [(s.source, s.owners) for s in result.owner_signals],
            [
                ("CODEOWNERS", ["@reviewers"]),
                ("declared_tags", ["@platform"]),
                ("aws_live_tags", ["@operations"]),
            ],
        )
        self.assertEqual(
            sum("Ownership conflict" in hint for hint in result.escalation_hints), 2
        )

    def test_agreement_and_unattributed_tags(self):
        self.assertFalse(
            any(
                "conflict" in h
                for h in self.context(declared=("@operations",)).escalation_hints
            )
        )
        self.assertFalse(self.context("custom").owner_signals)
        self.assertFalse(self.context(live=("[REDACTED]",)).owner_signals)

    def test_owner_transfer_uses_current_proposal_and_submission_provenance(self):
        result = self.context(declared=("@new", "@team"), live=("@old",))
        self.assertEqual(
            [(s.source, s.owners, s.source_ref) for s in result.owner_signals],
            [
                ("declared_tags", ["@new", "@team"], "plan.json"),
                ("aws_live_tags", ["@old"], "fixture"),
            ],
        )
        self.assertEqual(len(result.live_tag_conflicts), 1)

    def test_absent_unknown_sensitive_and_deleted_proposals_ignore_old_owner(self):
        for declared, extras in (
            ((), {}),
            (("@old",), {"actions": ["delete"]}),
            (("@private",), {"mask": {"after_sensitive": {"tags": {"Owner": True}}}}),
            (("@future",), {"mask": {"after_unknown": {"tags_all": {"Owner": True}}}}),
            (("@private",), {"sensitive": ("@private",)}),
            (("[MASKED_ACCOUNT]",), {}),
            (("000000000000",), {}),
        ):
            with self.subTest(declared=declared, extras=extras):
                result = self.context(declared=declared, live=("@old",), **extras)
                self.assertEqual(
                    [(s.source, s.owners) for s in result.owner_signals],
                    [("aws_live_tags", ["@old"])],
                )
                self.assertFalse(result.live_tag_conflicts)
        inputs = self.inputs(declared=("@new",))
        inputs.pop("raw_files")
        result = build_ownership_context(**inputs)
        self.assertEqual([s.source for s in result.owner_signals], ["aws_live_tags"])

    def test_report_sources_carry_tag_age_and_conflict_without_downgrading_codeowners(
        self,
    ):
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace
        from unittest.mock import patch
        from services.analysis_service import build_context_completeness

        inputs = self.inputs(
            declared=("@platform",),
            codeowners=(
                CodeownersSource(source_ref="CODEOWNERS", content="*.json @reviewers"),
            ),
        )
        for hours, state in [(0, "conflicting"), (2, "stale")]:
            with self.subTest(hours=hours):
                observed = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
                status = SimpleNamespace(
                    updated_at=observed, payload=inputs["topology"]
                )
                with patch(
                    "services.analysis_service.get_topology_status", return_value=status
                ):
                    context = build_context_completeness(
                        **inputs, include_incident_context=False
                    )
                sources = context.context_sources
                aws = next(x for x in sources if "aws_live_tags" in x.source_id)
                files = next(x for x in sources if "CODEOWNERS" in x.source_id)
                self.assertEqual(aws.freshness_status, state)
                self.assertEqual(aws.last_observed_at, observed)
                self.assertLess(aws.confidence, 1)
                self.assertTrue(set(aws.conflicts).issubset(context.escalation_hints))
                self.assertEqual(len(aws.conflicts), 2)
                self.assertEqual(
                    (files.freshness_status, files.confidence, files.conflicts),
                    ("current", 1, []),
                )
