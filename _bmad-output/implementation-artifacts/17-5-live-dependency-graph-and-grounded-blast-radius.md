# Story 17.5: Live Dependency Graph and Grounded Blast Radius

Status: done
Preparation: refined
Release: v1.6.0 (independent release train) | Priority: P0 within the independent Epic 17 lane

## Story

As a reviewer, I want blast radius computed from real dependency edges in my account, so that I learn what this change actually touches instead of reading a "no topology mapping" warning.

## Implementation gates

- Blocked until 17.3 lands plan-directed reflection and bounded collection.
- Hard earlier dependencies: **17.3**. **No Epic 16 dependency.**
- This slice proves graph construction and blast-radius integration against **recorded provider fixtures per family**. Live-account breadth is owned by 17.9.
- Grounding must reduce the unmatched set with evidence. It must never make an unmatched resource disappear from the report.

## Acceptance Criteria

1. **AC1:** Given live reads for supported families, when the graph is built, then real edges are produced for security-group references, load-balancer to target-group to instance paths, DNS to load-balancer paths, IAM trust relationships, event-source mappings and database replica topology.
2. **AC2:** Given the `aws` handler registered in `TOPOLOGY_SOURCE_REGISTRY`, when import runs, then it produces a change set compatible with the existing topology payload contract and import metadata.
3. **AC3:** Given grounded resources, when `compute_blast_radius` runs, then they match, and genuinely unmatched resources remain explicitly reported; grounding never conceals an unmatched resource.
4. **AC4:** Given live tags, when ownership signals are derived, then they supplement `ownership_service` without overriding CODEOWNERS, and conflicts are surfaced rather than silently resolved.
5. **AC5:** Given affected nodes, when the result is rendered, then liveness facts such as running count, availability-zone spread and last observed activity each carry their own freshness and source.
6. **AC6:** Given declared and live environment classification disagreeing, when classification runs, then the state is `conflicting` rather than silently preferring one source.

### Requirement Traceability

Coverage intent: delta over the current released baseline. Mapping is an acceptance obligation, not implementation evidence.

| Requirement | Canonical requirement text | Required proof |
| --- | --- | --- |
| LEG-FR-022 | Build real dependency edges from live reads for the supported resource families. | Per-family edge tests over recorded fixtures |
| LEG-FR-023 | Register an `aws` topology source handler producing a change set compatible with the existing topology payload contract and import metadata. | Topology payload and import-metadata contract tests |
| LEG-FR-024 | Match grounded resources in blast-radius computation while still reporting genuinely unmatched resources explicitly. | Blast-radius tests including a deliberately unmatched resource |
| LEG-FR-025 | Derive ownership signals from live tags that supplement but never override CODEOWNERS, surfacing conflicts. | Ownership precedence and conflict-surfacing tests |
| LEG-FR-026 | Attach liveness facts to affected nodes, each carrying its own freshness and source. | Node freshness and source attribution tests |
| LEG-FR-031 | Classify environment from declared and live signals, reporting `conflicting` on disagreement. | Declared-versus-live disagreement tests |

## Tasks / Subtasks and bounded ownership

Execute one bounded packet at a time on `feature/17-5-live-graph-and-blast-radius`. Each packet owns the named paths.

- [x] **Packet 5.1: Per-family edge builders — owner: core implementer.**
  - Owned write paths: `cloud/aws/graph.py`, `tests/test_cloud/aws/`.
  - Output: edge construction for security-group references, load-balancer to target-group to instance paths, DNS to load-balancer paths, IAM trust relationships, event-source mappings and database replica topology.
  - Acceptance proof: AC1 — per-family edge tests over recorded fixtures.
- [x] **Packet 5.2: `aws` topology source handler — owner: services implementer.**
  - Owned write paths: `services/topology_service.py` **additive registry entry only**, `tests/test_services/`.
  - Output: an `aws` entry in `TOPOLOGY_SOURCE_REGISTRY` producing a change set compatible with the existing topology payload contract and import metadata.
  - Acceptance proof: AC2 — payload and import-metadata contract tests.
  - **Shared-file rule:** register additively. Do not alter `custom`, `terraform`, `kubernetes`, `cloudformation` or `ansible` handlers.
- [x] **Packet 5.3: Blast-radius integration — owner: analysis implementer.**
  - Owned write paths: `analysis/blast_radius.py` **additive grounded-match path only**, `tests/test_analysis/`.
  - Output: grounded resources match; `unmatched_resources` continues to report genuinely unmatched resources with the existing warning.
  - Acceptance proof: AC3 — blast-radius tests including a deliberately unmatched resource.
  - **Shared-file rule:** do not change existing unmatched-resource reporting semantics.
- [x] **Packet 5.4: Tag-derived ownership — owner: services implementer.**
  - Owned write paths: `services/ownership_service.py` **additive supplementary signal only**, `tests/test_services/`.
  - Output: live tag ownership signals that supplement CODEOWNERS and surface conflicts.
  - Acceptance proof: AC4 — precedence and conflict-surfacing tests.
- [x] **Packet 5.5: Liveness facts and freshness attribution — owner: core implementer.**
  - Owned write paths: `cloud/aws/graph.py`, `services/cloud_context_service.py`, `tests/test_services/`.
  - Output: running count, availability-zone spread and last observed activity, each with its own freshness and source.
  - Acceptance proof: AC5.
- [x] **Packet 5.6: Grounded environment classification — owner: analysis implementer.**
  - Owned write paths: `analysis/`, `tests/test_analysis/`.
  - Output: declared-versus-live classification producing `conflicting` on disagreement.
  - Acceptance proof: AC6 — disagreement tests.

### Review Findings

Initial independent review, 2026-12-01. All three review layers completed. The original 27 story tests and 10 subtests passed but missed the following cases. The follow-up regression coverage is recorded below.

- [x] [Review][Patch][P1] **Preserve verified LB and target-group identity through default masking.** With both resources observed, the target group reaches the observed LB without masking and a synthetic ARN node with masking. Keep a collision-safe scoped correlation key from before masking. [cloud/aws/graph.py:164]
- [x] [Review][Patch][P1] **Require evidence that the addressed resource exists before matching a partial read.** An RDS instance lookup can fail while a snapshot retained after deletion still supplies facts. Mapping the instance address from that sibling read removes a genuinely unmatched resource from the warning. [cloud/aws/graph.py:138]
- [x] [Review][Patch][P1] **Match the Terraform generation as well as its address.** Reflection uses an address suffix for a deposed generation. The parser supplies the ordinary address. A delete can resolve to the current generation or miss the observed deposed generation completely. [cloud/aws/graph.py:147]
- [x] [Review][Patch][P1] **Recheck active scope when using AWS topology for a new analysis.** Import verifies enablement and scope only once. After disablement or scope rotation, a new report can still use the old account’s graph for identically named resources. Preserve historical reports separately. [services/topology_service.py:887]
- [x] [Review][Patch][P1] **Bind published grounded claims to retained evidence.** An imported topology stores a digest, but snapshot retention checks report-linked live_state evidence rows. A report built from topology alone can outlive the only observation supporting its claims. Verify report readback after retention expiry and purge. [services/topology_service.py:3141]
- [x] [Review][Patch][P1] **Preserve unmatched resources through the public all-skipped import path.** The first all-unreadable AWS observation returns noop and leaves no topology. The next blast-radius result takes the no-topology branch and omits the unmatched list. An empty AWS dictionary in a unit test exercises a different path. [services/topology_service.py:2416]
- [x] [Review][Patch][P2] **Connect an observed LB to its Route 53 record when AWS supplies a verifiable DNS identity.** The alias hostname is indexed only as an external endpoint. An impact traversal starting at the observed LB cannot reach that record. Extend bounded projection with the necessary identity and retain unresolved endpoints where identity is ambiguous. [cloud/aws/graph.py:63]
- [x] [Review][Patch][P2] **Deduplicate overlapping event-mapping reads.** When both queue and function queries return the same mapping UUID, the merged mapping can lead to both the observed function and a second masked endpoint for that function. Assert affected IDs and counts with both reads in one snapshot. [cloud/aws/graph.py:84]
- [x] [Review][Patch][P2] **Evaluate IAM AssumeRole action patterns.** The action filter accepts just three exact strings. Case variants and matching wildcards such as sts:Assume* omit legitimate principal relationships. Preserve the distinction between a policy reference and effective authorization. [cloud/aws/graph.py:105]
- [x] [Review][Patch][P2] **Compute freshness at the fact level.** Every present fact receives the same resource-wide status and snapshot end time. One failed sibling call labels independently observed facts incomplete, and only current facts subsequently age to stale. Test the produced facts across the age boundary. [services/cloud_context_service.py:1082]
- [x] [Review][Patch][P2] **Compare planned environment with supported live classification evidence.** The declared tags come from prior/before state. A planned change from dev to prod can report agreement with a live dev tag. Masked account strings can also compare equal, and the classifier ignores the verified account and network-placement signals called for by LEG-FR-031. [services/cloud_context_service.py:1066]
- [x] [Review][Patch][P2] **Propagate AWS ownership freshness and conflicts into report metadata.** The new tag source names bypass the topology freshness/confidence branch. A stale, disputed owner can appear current with full confidence and an empty structured conflict list even though the escalation hint describes the disagreement. [services/analysis_service.py:649]

### Second review findings

Changes requested on 2026-12-01. All three BMad review layers completed. The focused suite passed 49 tests and 27 subtests on this rerun. Repository-wide Ruff lint, formatting and diff whitespace checks passed.

- [x] [Review][Patch][P1] **Require identity agreement when reusing topology for a later proposal.** In a parser-to-analysis reproduction, an observed instance with ID A matched both a new create with no previous object and an update whose prior ID was B. Both returned one direct impact and an empty unmatched list. Apply creation and screened physical-identity checks to blast radius and ownership before accepting the address. [analysis/blast_radius.py:506]
- [x] [Review][Patch][P1] **Preserve verified same-account IAM role trust through default masking.** When both roles are observed, an allowed source-role ARN matches before masking, but the masked principal becomes an isolated synthetic endpoint. Preserve a unique verified peer link before masking and retain the foreign-account isolation test. [cloud/aws/graph.py:229]
- [x] [Review][Patch][P1] **Use one topology observation for impact, context scoring and publication.** An import between the initial topology read and the second read for context completeness produced a persisted report with no blast-radius source, an AWS context source naming the new digest, and zero live-state evidence rows. Carry one version through the analysis or reject a mixed-version result before publication. [services/analysis_service.py:1120]
- [x] [Review][Patch][P2] **Resolve observed Lambda and ALB targets in target health.** Non-instance target IDs become generic endpoints even when the target type and exact ARN identify a separately observed function or load balancer. Use verified target type and identity and leave ambiguous or IP endpoints external. [cloud/aws/graph.py:64]
- [x] [Review][Patch][P2] **Evaluate declared ownership for the proposal being reviewed.** Declared owners are captured from the collection plan’s identity tags. A subsequent known Owner/Team transfer can therefore show agreement with the old live value and omit the ownership conflict. Compare safely screened current declarations while preserving CODEOWNERS priority. [services/cloud_context_service.py:1255]
- [x] [Review][Patch][P2] **Propagate AWS staleness into aggregate confidence and blast-radius state.** The AWS source becomes stale after an hour, but the weighted score still uses the generic 30-day threshold and blast-radius context can remain current. Exercise a complete, two-hour-old observation end to end. [services/analysis_service.py:1183]
- [x] [Review][Patch][P2] **Keep the independent age limitation for older topology sources.** An old Kubernetes topology with a live-state degradation warning now gets an incomplete status and loses the stale_topology limitation. Preserve both facts when age and degradation coexist. [services/analysis_service.py:581]

### Third review findings

Changes requested on 2026-12-01 after three independent review layers. The focused suite passed 59 tests and 71 subtests. Repository-wide Ruff lint, formatting and diff whitespace checks passed. The following cases were confirmed separately using synthetic AWS responses.

- [x] [Review][Patch][P1] **Base identity proof on the provider read.** A plan identified `role/retired/app`, while GetRole returned `role/current/app` for the same role name. With account masking disabled, a later proposal carrying the retired ARN matched and one carrying the returned ARN was marked unmatched. The graph fingerprints the reflection input even when the projected response contradicts it. Reconcile verified request selectors with returned identifiers before indexing or accepting an ownership or blast-radius match. [cloud/aws/graph.py:228]
- [x] [Review][Patch][P1] **Preserve usable identity proof for freshly collected, account-masked observations.** Replaying an EC2 proposal with its correct instance ID and full ARN yields one direct match before default masking and zero afterward. The existing IAM test explicitly expects the same loss of a direct match when the identical proposal includes its ARN. Preserve a privacy-safe, scope-bound comparison when collection can establish identity. Keep ambiguous, foreign-account and unverifiable historical selectors unmatched. [parsers/base.py:61]
- [x] [Review][Patch][P2] **Treat a literal Terraform instance key as an exact address.** Collection returned READ for `aws_iam_role.policy["*"]`. Graph construction emitted zero services, so replaying the proposal reported it unmatched. Validate Terraform addresses separately from provider identifiers that permit wildcard expressions. [cloud/aws/graph.py:213]

### Fourth review findings

Changes requested on 2026-12-01. All three BMad review layers completed. The previous three fixes passed their regressions. The full focused story suite passed 69 tests and 82 subtests. Repository-wide Ruff lint, formatting and diff whitespace checks passed. Three additional cases were reproduced with synthetic provider responses.

- [x] [Review][Patch][P1] **Distinguish IAM roles recreated with the same name and path.** The Terraform parser ignores a supplied `before.unique_id`, and the AWS projection omits `Role.RoleId`. Two proposals with the same name and ARN but different unique IDs both received direct impact from one observed role. Capture and compare the immutable ID when supplied, including in ownership matching. Verify that the replacement cannot inherit the retired role’s graph. [parsers/terraform_identity.py:78]
- [x] [Review][Patch][P2] **Match directly changed Lambda event-source mappings that carry an ARN.** A successful bounded list response returned the exact UUID, function, source and `EventSourceMappingArn`. Replaying its Terraform proposal returned zero direct matches with `before.arn` present and one when only that field was removed. Preserve the returned mapping ARN and include it in normal scoped comparison. Test masked replay and foreign-ARN rejection. [cloud/aws/graph_identity.py:30]
- [x] [Review][Patch][P2] **Preserve verified ARN-valued RDS replica links across masking.** When two clusters were observed and the primary listed the replica’s exact ARN, its downstream edge ended at a synthetic node after redaction. Preserve the peer association before masking and test that a primary change reaches the actual replica and its liveness facts. Keep unobserved or ambiguous peers separate. [cloud/aws/graph.py:108]

## Dev Notes

- This slice is the direct answer to the existing missing-context warning in `analysis/blast_radius.py`. Read that code path before implementing; the grounded path must plug into the existing `resource_to_service_ids` matching rather than bypassing it.
- `TOPOLOGY_SOURCE_REGISTRY` in `services/topology_service.py` already supports `custom`, `terraform` and live `kubernetes`, with explicit unimplemented handlers for `cloudformation` and `ansible`. Follow the `kubernetes` live-state handler as the precedent for a live source, including its explicit degradation warnings.
- CODEOWNERS precedence is non-negotiable. A live tag may add a candidate owner or raise a conflict; it may never replace a CODEOWNERS result.
- `conflicting` already exists in the freshness vocabulary. Use it; do not add a parallel state.
- Each liveness fact needs its own freshness. One snapshot-level freshness label applied to everything hides staleness at the fact level.
- Live state is a point-in-time observation. Timestamp and digest it; do not present it as ground truth.
- Only add persistence and entities this slice needs. Inspect the migration head before allocating changes.
- Respect Python 3.10-compatible code on a 3.11 runtime, Pydantic 2, SQLAlchemy 2 and current lockfiles. **No dependency installation is authorized by this story.**
- Prohibited in this slice and in this epic: any write, apply, destroy, tag, provision or remediate capability; account-wide inventory; scheduled drift; cost estimation. Reports remain advisory with `should_block=False`.
- Epic independence: no import from `infra_automation/` or `services/infra_automation_*`.

### Project Structure Notes

Graph construction lives in `cloud/aws/graph.py`; registry integration is an additive entry in `services/topology_service.py`. Analysis modules consume results and must not construct connectors directly.

### Testing requirements

- Before changing constructors or schema, search the entire repository for direct instantiations and fixtures; update all of them. `services/topology_service.py`, `analysis/blast_radius.py` and `services/ownership_service.py` are high-blast-radius shared files.
- Run `./.venv/bin/python -m unittest discover -q`, `bash scripts/ci-local.sh`, `./.venv/bin/ruff check .` and `./.venv/bin/ruff format --check .`.
- Run `./.venv/bin/python -m pytest tests/test_api tests/test_cli tests/test_infra -v --tb=short` for topology payload and serializer changes.
- All fixtures are synthetic. Never commit real account identifiers, ARNs, tags from a real estate or raw state.
- UI validation not applicable; presentation is owned by 17.8.

### Completion and integration boundary

- Attach exact commands, results, versions and proof artifact locations per AC and mapped requirement. Independent review resolves findings before advancement.
- This slice closes only graph construction, topology registration, grounded matching, tag ownership, liveness facts and environment classification. It does not qualify a production AWS profile and does not claim live-account family breadth.

### References

- [RFC 0002](../../docs/rfcs/0002-live-environment-grounding.md)
- [Canonical feature PRD](../planning-artifacts/prd-live-environment-grounding.md)
- [Epic 17 stories](../planning-artifacts/epics.md)
- [Architecture Section 26](../planning-artifacts/architecture.md)
- [Epic 16/17 boundary plan](../planning-artifacts/epic-16-17-boundary-and-parallelization-plan.md)
- [Project implementation context](../project-context.md)

## Dev Agent Record

### Agent Model Used
Codex (GPT-6).

### Debug Log References

- Python 3.14.3, Ruff 0.15.11. Synthetic AWS responses are replayed through bounded AWS projections. The runtime and qualification catalogs both select load-balancer DNS name and canonical hosted zone.
- AC1 / LEG-FR-022: `tests/test_cloud/aws/test_graph.py`. Covers exact masked LB and target-group correlation before redaction, verified ELB DNS aliases, scoped unresolved endpoints, overlapping event mappings and IAM action wildcards.
- AC2 / LEG-FR-023: `tests/test_services/test_aws_topology_source.py`. The public import binds the digest to the authorized project and active AWS scope. Coverage includes missing, disabled and foreign snapshots, workspace-only grants, and reciprocal security-group references.
- AC3 / LEG-FR-024: `tests/test_analysis/test_grounded_blast_radius.py`. Mixed and empty AWS graphs retain unmatched resources. `tests/test_analysis/test_grounded_resource_identity.py` covers a backup-only partial database read and generation-specific blast radius and ownership.
- AC4 / LEG-FR-025: `tests/test_services/test_aws_tag_ownership.py`. File and declared owners retain priority. Freshness, confidence and conflicts are asserted through the public context-completeness builder.
- AC5 / LEG-FR-026: `tests/test_services/test_grounded_graph_facts.py` and `tests/test_analysis/test_grounded_blast_radius.py`. Source, per-call observation time and completeness travel with each core result. `tests/test_cloud/aws/test_call_freshness.py` exercises independent aging across collection, screening, import and analysis, and checks historical v1 digest compatibility. `tests/test_api/test_grounded_report_fields.py` verifies the same node fields on HTTP submission and persisted report retrieval, plus legacy response compatibility.
- AC6 / LEG-FR-031: `tests/test_analysis/test_grounded_environment.py`. The current submitted after-state is compared with screened live tags and optional authorized account/network labels. `tests/test_services/test_grounded_environment_inputs.py` covers unknown and sensitive values, masked account IDs and region-specific placement.

Verification before the review fixes

- `bash scripts/ci-local.sh` exited 0, including Bandit, cloud isolation, and all 12 test directories.
- `./.venv/bin/python -m unittest discover -q` succeeded, 2,355 tests run with 3 skips.
- `./.venv/bin/python -m pytest -q tests/test_cloud/aws/test_graph.py tests/test_analysis/test_grounded_blast_radius.py tests/test_analysis/test_grounded_environment.py tests/test_services/test_aws_topology_source.py tests/test_services/test_aws_tag_ownership.py tests/test_services/test_grounded_graph_facts.py tests/test_api/test_grounded_report_fields.py` passed 27 tests and 10 subtests.
- `./.venv/bin/python -m pytest tests/test_api tests/test_cli tests/test_infra -v --tb=short` passed 855 tests and 2,500 subtests, with 1 skip.
- `./.venv/bin/ruff check .`, `./.venv/bin/ruff format --check .` and `git diff --check` passed.

### Review-fix verification

- `bash scripts/ci-local.sh` exited 0. All 12 test directories passed (3,983 tests run), along with Bandit, cloud isolation, compilation and dependency checks.
- `./.venv/bin/ruff check .`, `./.venv/bin/ruff format --check .` and `git diff --check` passed.
- `./.venv/bin/python -m pytest -q tests/test_cloud/aws/test_graph.py tests/test_cloud/aws/test_call_freshness.py tests/test_analysis/test_grounded_blast_radius.py tests/test_analysis/test_grounded_resource_identity.py tests/test_analysis/test_grounded_environment.py tests/test_services/test_aws_topology_source.py tests/test_services/test_aws_topology_retention.py tests/test_services/test_aws_tag_ownership.py tests/test_services/test_grounded_graph_facts.py tests/test_services/test_grounded_environment_inputs.py tests/test_api/test_grounded_report_fields.py --tb=short` passed 49 tests and 24 subtests.
- `./.venv/bin/python -m unittest discover -q` ran 2,359 tests with 3 skips and succeeded.
- `./.venv/bin/python -m pytest tests/test_api tests/test_cli tests/test_infra -v --tb=short` passed 855 tests and 2,500 subtests, with 1 skip.
- The offline AWS SDK contract checks validated 25 families, 42 templates and 33 IAM actions. The changes add two selected load-balancer response fields and reuse existing authorized calls.
- `./.venv/bin/mypy api/ analysis/ cloud/ services/ infra_automation/ parsers/ models/ config.py --ignore-missing-imports --no-error-summary` reported 337 diagnostics against 347 on the unchanged branch baseline. Comparing diagnostic messages while disregarding shifted line numbers found no new type errors. CI treats this check as non-blocking.
- Independent checks verified the original twelve findings against the fixes, including a full HTTP analysis and report readback, combined divergence and topology publication, and deletion of the last evidence hold.

### Second review-fix verification

- `bash scripts/ci-local.sh` exited 0 with 3,993 tests across all 12 test directories. Bandit, cloud isolation, dependency and compilation checks passed.
- `./.venv/bin/python -m unittest discover -q` ran 2,361 tests with 3 skips and succeeded.
- `./.venv/bin/python -m pytest tests/test_api tests/test_cli tests/test_infra -v --tb=short` passed 855 tests and 2,502 subtests with 1 skip.
- `./.venv/bin/ruff check .`, `./.venv/bin/ruff format --check .` and `git diff --check` passed.
- Replayed HTTP submission against the reviewed implementation before fixing it. The mismatching previous instance, pure create, and ownership transfer assertions failed. They now pass through submission and persisted report readback in `tests/test_api/test_grounded_report_fields.py`. `tests/test_analysis/test_grounded_resource_identity.py` covers exact prior selectors, missing or differing IDs, full ARNs and deposed generations. Older imported graphs without identity proof cannot establish a direct match until reimported.
- `tests/test_cloud/aws/test_graph.py` exercises AWS response projection and account masking for verified IAM trust and typed Lambda/ALB target health. Tests retain foreign, ambiguous, unobserved and IP endpoints separately. A parsed proposal against a verified role exercises both the direct and transitive nodes.
- `tests/test_services/test_aws_topology_retention.py` interleaves an actual authorized AWS import with analysis scoring and checks both persisted reports. Topology payload, completeness, ownership, and impact use the same observation. The existing publication check still rejects a superseded AWS digest.
- `tests/test_services/test_aws_tag_ownership.py` checks that declared owners come from screened current proposal tags, including unknown, sensitive and deleted values. `tests/test_services/test_aws_topology_freshness.py` covers aggregate confidence and impact state for a two-hour-old AWS observation and independent age and degradation signals for Kubernetes.
- `./.venv/bin/python -m pytest -q tests/test_analysis/test_grounded_resource_identity.py tests/test_analysis/test_grounded_blast_radius.py tests/test_services/test_aws_tag_ownership.py tests/test_services/test_aws_topology_source.py tests/test_services/test_aws_topology_retention.py tests/test_services/test_grounded_environment_inputs.py tests/test_services/test_aws_topology_freshness.py tests/test_cloud/aws/test_graph.py tests/test_cloud/aws/test_call_freshness.py tests/test_analysis/test_grounded_environment.py tests/test_services/test_grounded_graph_facts.py tests/test_api/test_grounded_report_fields.py --tb=short` passed 59 tests and 71 subtests.
- Independent verification checked all seven second-review findings. `./.venv/bin/mypy api/ analysis/ cloud/ services/ infra_automation/ parsers/ models/ config.py --ignore-missing-imports --no-error-summary` reported 336 diagnostics. All diagnostic messages were present before this round (337 diagnostics), and the repository baseline had 347.

### Third review-fix verification

- `bash scripts/ci-local.sh` exited 0 across all 12 test directories (4,002 tests run), with Bandit, dependency, compilation, and cloud isolation checks passing.
- `./.venv/bin/python -m unittest discover -q` ran 2,362 tests with 3 skips and passed on the frozen files. An earlier run loaded the pre-extension catalog before the qualification file changed and failed that parity check. Fresh-process catalog validation and the complete rerun passed.
- `./.venv/bin/python -m pytest tests/test_api tests/test_cli tests/test_infra -v --tb=short` passed 856 tests and 2,503 subtests with 1 skip.
- `./.venv/bin/ruff check .`, `./.venv/bin/ruff format --check .` and `git diff --check` passed.
- A retained selector is derived from the verified request or response. In the IAM path regression, the observed ARN matches for impact, ownership and trust edges, while the retired ARN stays unmatched. Tests also cover RDS resource IDs, Route 53 composite IDs, and shared VPC owner identity. See `tests/test_analysis/test_aws_provider_identity.py`.
- During trusted collection the application issues HMAC-SHA-256 tokens for verified selectors changed solely by local account masking. The random scope-specific comparison key stays in a private database setting. Report analysis derives tokens inside the authorized topology read after version revalidation. Rotation and disablement invalidate the key; old snapshots lacking proof cannot acquire it by reimport. See `tests/test_services/test_aws_masked_identity.py`.
- The HTTP regression submits an EC2 ID and full ARN with account masking enabled and checks persisted report readback. An independent Python process reopened the same database, matched the returned IAM ARN, and rejected the stale path and foreign account. See `tests/test_api/test_grounded_report_fields.py`.
- The literal-key regression failed before the fix with a successful provider read and zero graph nodes. It now verifies two distinct addresses with quoted asterisks and exact impact matching. The bounded LB peer test also traverses a masked relationship to a Terraform address containing a literal asterisk. See `tests/test_analysis/test_grounded_instance_keys.py` and `tests/test_cloud/aws/test_graph.py`.
- `./.venv/bin/python -m pytest -q tests/test_analysis/test_aws_provider_identity.py tests/test_analysis/test_grounded_instance_keys.py tests/test_services/test_aws_masked_identity.py tests/test_analysis/test_grounded_resource_identity.py tests/test_analysis/test_grounded_blast_radius.py tests/test_services/test_aws_tag_ownership.py tests/test_services/test_aws_topology_source.py tests/test_services/test_aws_topology_retention.py tests/test_services/test_grounded_environment_inputs.py tests/test_services/test_aws_topology_freshness.py tests/test_cloud/aws/test_graph.py tests/test_cloud/aws/test_call_freshness.py tests/test_analysis/test_grounded_environment.py tests/test_services/test_grounded_graph_facts.py tests/test_api/test_grounded_report_fields.py --tb=short` passed 69 tests and 82 subtests.
- `./.venv/bin/python scripts/verify_cloud_isolation.py` passed 210 tests on the updated catalog. Offline SDK validation checked all 25 families, 42 templates and 33 IAM actions without a provider call or new dependency.
- `./.venv/bin/mypy api/ analysis/ cloud/ services/ infra_automation/ parsers/ models/ config.py --ignore-missing-imports --no-error-summary` reported 336 diagnostics, with no new messages compared to the second-review fix. Independent verification confirmed all three reproductions and scope-key isolation.

### Fourth review-fix verification

- `bash scripts/ci-local.sh` exited 0 with 4,008 tests run across all 12 directories, including Bandit, cloud isolation, compilation and dependency checks. `./.venv/bin/python -m unittest discover -q` ran 2,364 tests with 3 skips and passed. The initial runs experienced multi-hour wall-clock gaps and infrastructure worker/lease failures. Each previously failing case passed on targeted retry. Both complete commands subsequently passed under `/usr/bin/caffeinate -i` with the original test deadlines on 2026-12-02.
- `./.venv/bin/python -m pytest tests/test_api tests/test_cli tests/test_infra -v --tb=short` passed 856 tests and 2,503 subtests with 1 skip.
- `./.venv/bin/ruff check .`, `./.venv/bin/ruff format --check .` and `git diff --check` passed.
- `tests/test_services/test_iam_role_generation.py` replays two generations under the same name and ARN. Only the returned RoleId receives ownership, direct impact and the trusting role’s transitive impact. Cases cover ordinary and account-shaped numeric components and a historical read without RoleId.
- `tests/test_services/test_aws_masked_identity.py` replays a Terraform mapping with both UUID and ARN through collection, masking, authorized topology import and the shared report builder. The selected mapping was the second provider response row. Its ARN matched, while foreign-account and neighboring-mapping ARNs remained unmatched. An additional regression exposed an account-shaped numeric run inside a UUID. Scoped comparisons now handle those provider-issued IDs without exposing the digits in the snapshot.
- `tests/test_cloud/aws/test_rds_replica_graph.py` traverses from primary to observed replica with the replica’s own timestamp and source. The fixture covers cross-region clusters and instances, forward and reverse ARN references, and separate endpoints for foreign accounts, wrong regions/types, duplicate matches and missing observations.
- Red-phase regressions reproduced all three findings. Independent verification checked IAM impact and ownership, masked Lambda mapping identity, and RDS peer traversal. Offline SDK shape validation and 11 catalog tests passed for 25 families, 42 operation templates and 33 IAM actions with zero provider calls.
- `./.venv/bin/python -m pytest -q tests/test_analysis/test_aws_provider_identity.py tests/test_analysis/test_grounded_instance_keys.py tests/test_services/test_aws_masked_identity.py tests/test_analysis/test_grounded_resource_identity.py tests/test_analysis/test_grounded_blast_radius.py tests/test_services/test_aws_tag_ownership.py tests/test_services/test_aws_topology_source.py tests/test_services/test_aws_topology_retention.py tests/test_services/test_grounded_environment_inputs.py tests/test_services/test_aws_topology_freshness.py tests/test_cloud/aws/test_graph.py tests/test_cloud/aws/test_call_freshness.py tests/test_analysis/test_grounded_environment.py tests/test_services/test_grounded_graph_facts.py tests/test_api/test_grounded_report_fields.py tests/test_services/test_iam_role_generation.py tests/test_cloud/aws/test_rds_replica_graph.py --tb=short` passed 74 tests and 103 subtests.
- `./.venv/bin/mypy api/ analysis/ cloud/ services/ infra_automation/ parsers/ models/ config.py --ignore-missing-imports --no-error-summary` reported 336 diagnostics, matching the previous review-fix run with no new messages.

### Completion Notes List

- Route 53 aliases resolve to an observed load balancer when its normalized DNS name and canonical hosted zone match. Ambiguous or unverified peers stay separate. An empty eligible AWS observation records an empty graph so every unmatched mutating change remains visible.
- The approved AWS dispatch resolves the observation under the final topology writer transaction and retains its original read-window end. Import issues no provider requests. Cycles from verified AWS observations remain traversable and generate a warning.
- A new analysis checks that the imported observation is still available in the active project scope. Report publication verifies the digest and destination inside the writer transaction, links the observation to the persisted report, and releases its retention hold when the report is deleted. `tests/test_services/test_aws_topology_retention.py` covers expiry, purge, deletion, rotation, conflicting references, direct persistence and comparison-plus-topology publication.
- The approved public schema change reuses the shared impact-node model. Older reports continue to omit optional fields when no grounding is present.
- UI validation not applicable. Live-account qualification belongs to 17.9.

### File List

- `_bmad-output/implementation-artifacts/17-5-live-dependency-graph-and-grounded-blast-radius.md`
- `_bmad-output/implementation-artifacts/sprint-status.yaml`
- `analysis/blast_radius.py`
- `analysis/grounded_environment.py`
- `api/schemas.py`
- `cloud/aws/catalog.json`
- `cloud/aws/client.py`
- `cloud/aws/graph.py`
- `cloud/aws/graph_identity.py`
- `cloud/aws/projection.py`
- `cloud/base.py`
- `cloud/collection.py`
- `cloud/redaction.py`
- `cloud/reflection.py`
- `docs/live-environment-grounding/connector-contract.md`
- `docs/project-workspaces.md`
- `docs/verification/live-environment-grounding/17-0/coverage/coverage.json`
- `models/repositories/cloud_snapshots.py`
- `models/repositories/settings.py`
- `parsers/base.py`
- `parsers/terraform_identity.py`
- `parsers/terraform_parser.py`
- `services/analysis_service.py`
- `services/cloud_context_service.py`
- `services/cloud_identity_service.py`
- `services/ownership_service.py`
- `services/report_service.py`
- `services/topology_evidence.py`
- `services/topology_service.py`
- `tests/test_analysis/test_aws_provider_identity.py`
- `tests/test_analysis/test_grounded_blast_radius.py`
- `tests/test_analysis/test_grounded_environment.py`
- `tests/test_analysis/test_grounded_instance_keys.py`
- `tests/test_analysis/test_grounded_resource_identity.py`
- `tests/test_api/test_grounded_report_fields.py`
- `tests/test_cloud/aws/test_call_freshness.py`
- `tests/test_cloud/aws/test_graph.py`
- `tests/test_cloud/aws/test_rds_replica_graph.py`
- `tests/test_services/test_analysis_cloud_grounding.py`
- `tests/test_services/test_analysis_service.py`
- `tests/test_services/test_aws_masked_identity.py`
- `tests/test_services/test_aws_tag_ownership.py`
- `tests/test_services/test_aws_topology_freshness.py`
- `tests/test_services/test_aws_topology_retention.py`
- `tests/test_services/test_aws_topology_source.py`
- `tests/test_services/test_benchmark_runner_service.py`
- `tests/test_services/test_grounded_environment_inputs.py`
- `tests/test_services/test_grounded_graph_facts.py`
- `tests/test_services/test_iam_role_generation.py`

## Change Log

- 2026-12-01 — Added AWS graph construction, authorized snapshot import, grounded blast-radius matching, tag-derived ownership, per-fact liveness, environment classification and public report serialization. Added regressions for masked event mappings and reciprocal security groups after independent review.
- 2026-12-01 — Addressed the twelve review findings and added production-path regressions for graph identity, source eligibility, report retention, ownership confidence, liveness and planned environment classification.
- 2026-12-01 — Fixed the seven second-review findings. Added regression coverage for physical identity reuse, masked trust and target-health edges, concurrent imports, ownership transfers, and source-specific freshness.
- 2026-12-01 — Reconciled identity evidence with AWS read results, retained scope-bound equality proofs for masked selectors, and preserved literal Terraform instance keys.
- 2026-12-02 — Added IAM role-generation checks, verified Lambda event-source mapping ARN comparisons, and masked ARN correlation for observed RDS replicas.
- 2026-12-02 — Git Flow closeout verified all 49 story files against the current develop base. The fresh focused suite passed 74 tests and 103 subtests. Repository-wide Ruff lint and formatting passed.
