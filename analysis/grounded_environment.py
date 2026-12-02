"""Classify declared and observed environment tags on the same resource."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
import re

from parsers.base import UnifiedChange, build_change_id, normalize_change_action


_UNUSABLE_LABEL = re.compile(
    r"\[(?:masked_account|redacted|blocked)|(?<!\d)\d{12}(?!\d)", re.IGNORECASE
)

_ENV_ALIASES = {
    "prod": "production",
    "dev": "development",
    "stg": "staging",
    "preprod": "preproduction",
    "pre-prod": "preproduction",
    "pre-production": "preproduction",
}


def classify_grounded_environment(declared: Iterable[str], live: Iterable[str]) -> dict:
    def normalized(values):
        labels = {
            value.strip().casefold()
            for value in values
            if value.strip() and not _UNUSABLE_LABEL.search(value)
        }
        return sorted({_ENV_ALIASES.get(label, label) for label in labels})

    declared_labels, live_labels = normalized(declared), normalized(live)
    if len(set(declared_labels + live_labels)) > 1:
        state = "conflicting"
    elif declared_labels and live_labels:
        state = "current"
    elif declared_labels or live_labels:
        state = "incomplete"
    else:
        state = "missing"
    return {"declared": declared_labels, "live": live_labels, "state": state}


def planned_environment_labels(
    changes: Iterable[UnifiedChange],
    raw_files: Mapping[str, bytes | None],
    sensitive_values: tuple[str, ...],
) -> dict[str, list[str]]:
    return planned_tag_labels(
        changes, raw_files, sensitive_values, {"env", "environment"}
    )


def planned_tag_labels(
    changes: Iterable[UnifiedChange],
    raw_files: Mapping[str, bytes | None],
    sensitive_values: tuple[str, ...],
    tag_names: set[str],
) -> dict[str, list[str]]:
    """Select known, screened after-state tags from the exact submitted plan entry."""
    from analysis.divergence import _PlanScreen, _blocked

    changes = tuple(changes)
    selected_files = {
        change.source_file
        for change in changes
        if change.metadata.get("source_format") == "terraform_plan_json"
    }
    ids = {change.change_id for change in changes}
    screen = _PlanScreen(sensitive_values, mask_accounts=True)
    labels = {}
    for name in selected_files:
        raw = raw_files.get(name)
        if not raw:
            continue
        # The shared Terraform parser already validated these files. Unknown
        # fields and sensitivity masks are still authoritative for every tag.
        plan = json.loads(raw)
        for index, resource in enumerate(plan["resource_changes"]):
            address = resource["address"].strip()
            change = resource["change"]
            action = normalize_change_action(change["actions"])
            key = build_change_id(name, "terraform", address, action, index)
            if key not in ids:
                continue
            after = change.get("after")
            if not isinstance(after, dict):
                continue
            declared = set()
            for field in ("tags", "tags_all"):
                tags = after.get(field)
                if not isinstance(tags, dict):
                    continue
                for tag, value in tags.items():
                    if tag.casefold() not in tag_names:
                        continue
                    # Providers commonly repeat explicit tags in tags_all. A
                    # mask on either view also protects the duplicate value.
                    if any(
                        _blocked(change.get(mask), container, tag)
                        for mask in ("after_sensitive", "after_unknown")
                        for container in ("tags", "tags_all")
                    ):
                        continue
                    if screen.text(value, maximum=256):
                        declared.add(value)
            labels[key] = sorted(declared)
    return labels
