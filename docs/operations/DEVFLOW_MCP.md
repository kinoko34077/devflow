# Devflow MCP

`tools/devflow_mcp.py` exposes live `kinoko34077/devflow` operational state to Codex, Claude Code and other MCP clients through a read-only stdio server.

This MCP is an access layer, not a second source of truth. Canonical authority remains:

- devflow Repository Control / Work Order Issues for cross-repository operational state;
- the owning repository for detailed technical truth;
- GitHub Project as display-only.

The MCP runtime dependencies in `requirements-mcp.txt` pin the accepted
`kinotch-execution-coordinator` reader package to an immutable commit. The
default Workspace reader uses that package's `get_state_result` and
`GitHubStateStore` for a GET-only read of execution-coordinator Issue #3.

## MCP tool discovery and self-describing contract (accepted)

For a **registered, current** Devflow MCP client, use standard `initialize` and
`tools/list` to discover the available tools, their required/default arguments
and basic safety/use guidance. `tools/list` is **generated**, not a separate
hand-maintained help registry: tool descriptions come from function docstrings
in `tools/devflow_mcp.py`, and input constraints/descriptions from the shared
Python `Annotated` / Pydantic `Field` metadata.

The accepted baseline surface documents 15 tools; the additional read-only `get_github_actions_billing_observation` is a separately scoped local-cache observation under [Private CI Billing UI Observation](PRIVATE_CI_BILLING_UI_OBSERVATION.md) (owner #752). In particular, the Inbox
and Workspace `limit` is **1–20 verified TASK Issue mailboxes per call**, not
20 messages; `offset` is nonnegative and continuation uses `next_offset`
when `truncated=true`. The recipient choices, positive Issue numbers,
strict JSON-integer requirements and Plan/Evidence packet examples are available
in each relevant generated tool schema/description. Both read-only CLI entry
points expose matching pagination guidance in `--help`.

Plan and outcome packet usage is documented in this manual, alongside the
generated MCP argument metadata. Exact validation belongs to the existing
`tools/goal_plan_assessment.py` and `tools/acceptance_evidence_preflight.py`
implementations; the separate KAEP Agent Inbox specification does not define
these advisory packet schemas.

Both read-only CLI entry points preserve Unicode in JSON using ASCII escapes,
so non-ASCII Issue content remains encodable on Windows cp932 consoles.
Check-in repository names are deduplicated by their normalized `owner/repo`
identity before a GitHub read, including short/full-name aliases. Diagnostic
`reason_code` values come from a finite allowlist; unexpected ValueError
messages are redacted to `INVALID_ARGUMENTS`. The legacy native check-in CLI
continues to report core read failures as `DEVFLOW_READ_UNAVAILABLE` rather
than exposing raw exception text.

**Scope:** `tools/list` describes how to call the tools. It cannot establish
that the underlying GitHub data is complete, that a filtered-zero result means
there is no work, or that Claim/execution/acceptance is authorized. Consult the
source/coverage/status fields, this manual and the applicable original spec
(e.g. [Agent Inbox](../spec/KAEP_AGENT_INBOX_V01.md)) for those decisions.
An installed Codex/Claude client can still be pinned to an older checkout:
inspect that client's actual `tools/list` and source revision before claiming
the current contract is deployed.

**Evidence and ownership:** The bounded self-documenting development was
implemented and accepted in [PR #1049](https://github.com/kinoko34077/devflow/pull/1049),
tracked as the completed capability under [#1052](https://github.com/kinoko34077/devflow/issues/1052).
The original [#805](https://github.com/kinoko34077/devflow/issues/805) is
separately **WATCH / DEFER** for optional future tool-contract versioning,
client release targets and upgrade/rollback design; PR #1049 did not deploy
that redesign.

## Workspace coordinator read diagnostics

If the validated reader cannot be imported, the dependent `ongoing` and
`waiting_recovery` sections remain `UNKNOWN` with `entries=null` and
`reason_code=COORDINATOR_SOURCE_UNAVAILABLE`, and include
`diagnostic_stage=VALIDATED_READER_IMPORT`. If the reader imports but the
subsequent coordinator load/read path (including its lazy store imports) raises,
they use the same status and reason with
`diagnostic_stage=COORDINATOR_STATE_READ`. Exception messages and values are
never returned. Malformed or inconsistent snapshots continue to use
`COORDINATOR_SNAPSHOT_INVALID`. This field only helps diagnose the read path;
it does not change Claimability or execution authority.

## Read-only boundary

The server exposes only read operations:

- `bootstrap_repository(repository)` — `sections` omits Control sections already
  returned with the same text as a top-level field
- `get_repository_control(repository)`
- `list_managed_repositories()`
- `get_repository_projection(repository)`
- `get_repository_work_view(repository)`
- `get_scoped_task_read(repository, issue_number)`
- `get_agent_inbox(repository, recipient="claude-code", limit=20, offset=0, work_status=None)`
- `get_agent_workspace(repository, recipient="codex", limit=20, offset=0, work_status=None, include_recent_kaep=False, include_published_supply=False)`
- `get_portfolio_projection()`
- `get_human_portfolio(repository)`
- `get_issue(repository, issue_number)`
- `get_issue_goal_context(repository, issue_number)`
- `assess_issue_plan(repository, issue_number, plan)`
- `assess_outcome_observation(repository, issue_number, evidence)`
- `get_sync_health()`
- `get_github_actions_billing_observation(include_amounts=False)` (local private-cache read, no browser collection or GitHub mutation)
- `get_ci_pr_evidence(repository, pr_number)`
- `get_ci_run_evidence(repository, run_id)`
- `get_ci_candidate_evidence(repository, pr_number, request)` (declared native recipe, historical candidate comparison only)

The native CI reads share the existing CLI observation implementation ([CI contract](../spec/CI_VERIFICATION_PLAN.md)). PR metadata/candidate identity and run/job status are separate from tested-tree evidence. Strict positive integer targets; no receipt, log, arbitrary URL or execution/skip authority. Inspect `status`, candidate and coverage fields; an observed failure is not a success. The candidate request uses the existing `ci-candidate-evidence` CLI JSON shape (`{"producer":{...}}`) and the same parser and comparison. It can report historical `REUSE_CANDIDATE`, `RUN` or `HOLD`, but never authenticates the producer, establishes `tested_tree`, or grants execution/skip/merge authority. It does not expose private owner-host receipt files or paths. The actual installed MCP catalog may lag the source; confirm the selected release before use.

### Workspace recipient TASK-cohort status and entries

The Workspace `sections.messages.task_cohort_status` describes only the
selected, recipient-scoped known-TASK mailbox cohort, independently of B6:

- `BOUNDED_OBSERVED`: the selected, bounded TASK mailboxes were read without a
  per-Issue comment error. This does **not** establish full KAEP history or a
  complete repository work inventory.
- `PARTIAL`: the TASK Issue listing was current, but at least one selected
  TASK mailbox could not be verified (`source_state != AVAILABLE`).
  `sections.messages.errors` retains the failed source **and** nonfatal
  diagnostic warnings such as `UNTRUSTED_MARKER_COMMENT`: warnings from a
  successfully read mailbox are not primary coverage failures.
- `SOURCE_UNAVAILABLE`: the underlying TASK Issue listing was not current.

With B6 opt-out, `messages.status` is `TASK_SOURCE_COHORT_ONLY` for
`BOUNDED_OBSERVED`, `TASK_SOURCE_COHORT_PARTIAL` for `PARTIAL`, or
`SOURCE_UNAVAILABLE`. With B6 enabled, its existing combined status remains
independent and this `task_cohort_status` still exposes primary TASK failures.
An empty `messages.entries=[]` denotes an observed empty *bounded* message
set when all selected primary mailboxes were readable, even if an outsider
comment generated a nonfatal warning. If no verified root can be retained
and a selected primary mailbox actually failed, `entries=null` preserves
the unknown source instead. Verified independent TASK/B6 roots remain visible
even if other mailboxes fail. No status here authorizes a task Claim or proves
the absence of historical/unclassified KAEP work.

This list follows the **currently exported** functions in `tools/devflow_mcp.py`. All remain read-only. `get_agent_workspace` reuses `get_repository_work_view`, the bounded `get_agent_inbox` reader and one coordinator snapshot read. Opt in to `include_recent_kaep=True` for B6 latest-comment original-source candidates and `include_published_supply=True` for the validated Control publication snapshot. Both default to `False` and the extra reads are conditional. `known_tasks`, recipient messages, published candidates and coordinator Claims are distinct observations; none grants assignment, Claim/Lease, permission to execute, historical source completeness or successful agent delivery. The default Workspace reader projects only requested-repository coordinator Claims, across all workers because no mapping connects the `recipient` parameter to coordinator `worker_id`: unexpired `CLAIMED`/`RUNNING` claims appear in `ongoing`; `WAITING` or expired-lease claims appear in a partial `waiting_recovery` section. Recovery eligibility remains `NOT_EVALUATED`. `offers` remains `NOT_INTEGRATED`: the Controller's current Offer is held in per-run runner context, while Issue #3 stores Claims only. Published candidates are not current Offers. Missing or invalid coordinator evidence affects only the dependent sections and returns `UNKNOWN/entries=null`. Existing focused readers and manual Control/#503 fallback remain supported. Native check-in CLI usage is documented in [Agent Inbox](../spec/KAEP_AGENT_INBOX_V01.md).

### Explicit management-side native owner Work View (public devflow only)

On the existing owner's local management computer, when the strict MCP/CLI
environment has no configured token but the existing authenticated GitHub CLI
is available, use:

```sh
python -m tools.devflow_read_cli native-owner-work-view --repository kinoko34077/devflow
```

This separate opt-in observation reuses the exact existing Work View core and
fixed owner-account check, reading only immutable public devflow repository ID
1385584542, its open Issue/PR listing, and canonical Control #16. Fixed local
GETs validate numeric owner/repository identity, public visibility, native page
completion/count and row identity; failures are HOLD rather than an empty work
inventory. It does not follow pagination URLs supplied by the response, change
credentials, obtain a token, send it to workers or authorize execution.

The output is deliberately wrapped as `MANAGEMENT_ONLY_NATIVE_OWNER_WORK_VIEW`.
It is not the strict `GitHubReader` transport: official gh may follow HTTP
redirects, and this observation does not attest a no-redirect chain. It is not
an atomic inventory snapshot, worker identity, task authority, registered MCP
connection or a replacement for manual Active Work. Existing MCP/default CLI
token lookup, no-redirect and identity guarantees are unchanged. Keep this
output management-side; share only separately authorized public evidence
through the existing source-sharing paths.

The Devflow MCP reader exposes only GET operations. The Workspace coordinator adapter invokes the packaged `get_state_result` read path only; no MCP/CLI operation calls `GitHubStateStore.save_body` or exposes coordinator mutation, Claim, Provider, credential, release or deployment capability.

## Codex Cloud fallback when MCP tools are not registered

Codex Cloud tasks may have a usable devflow checkout and GitHub read access without
exposing any `kinotch_devflow` tool in the task's MCP registry. An empty
`codex mcp list --json` is a **tool-registration** observation, not evidence
that the underlying Devflow read methods are unavailable. Do not recreate
the MCP server just for this client gap.

From the existing devflow checkout, use the read-only CLI that delegates to
exactly the same `tools.devflow_mcp_core.default_service()` as the stdio MCP:

```sh
python -m tools.devflow_read_cli bootstrap --repository kinoko34077/devflow
python -m tools.devflow_read_cli workspace --repository kinoko34077/devflow --recipient codex --include-recent-kaep
```

Add `--include-published-supply` only when the current decision needs published Control candidate evidence (see U3 below). Ordinary work/message check-in does not require this additional read. An omitted supply section means not requested, not an observed empty publication.

### Unresolved Issue discovery within Work View

`get_repository_work_view` additionally returns `unresolved_issue_discovery`:
`verified_control_issue_numbers` identifies unique, directly trusted,
identity- and schema-validated canonical Controls already present in the
same devflow Open Issue listing. `role_review_issue_numbers` locates the
remaining unresolved roles in that listing, including legacy, invalid and
untrusted metadata. `role_review_issue_titles` maps the same numbers (JSON
string keys) to titles already observed in the same listing, so consumers can
select relevant originals without fetching the full Projection or every Issue
just to see its title. A repeated Issue number has a null title; an unavailable
source has a null map. Titles are unverified discovery hints, not role or
work-state evidence. Resolve numbers against the returned repository and
inspect the originals only as needed. They are not TASKs, assignments or
permissions. Controls may have independent Human/security/cross-repository
attention; their verified role is not proof that no such attention exists.
Bot-authored Controls that would require additional bootstrap-provenance
reads and ambiguous or invalid identities remain unresolved. No title-only
classification, per-Control extra GET, new store or metadata write is used.

The existing role counts, `coverage_status`, M2 cache contract, manual
fallback and execution authority are unchanged. These are read-only
discovery locators, not a complete work inventory; unavailable sources
return null lists. When the target is devflow itself, repository Control
resolution and Projection use one request-local Open listing rather than
fetching that same listing twice. This does not make GitHub's paginated
reads transactional or extend authorization. Other repositories still
require their own independent Issue listing.

### Targetless managed-repository discovery without registered MCP (portfolio)

For user-authorized portfolio scope when no repository has yet been selected, the
existing shared GET-only `get_portfolio_projection()` is exposed as
`python -m tools.devflow_read_cli portfolio` **without** `--repository`:

```sh
python -m tools.devflow_read_cli portfolio
```

The response is the existing read-only service report: per-repository
source status, **currently listed** managed repository count, observed machine
TASK counts, unresolved classification counts and `source_unavailable_count`.
`inventory_coverage_status` explicitly qualifies the aggregate numbers:

- `COMPLETE_READ`: every **currently listed** repository Issue source was
  current and all its open Issue roles classified; this does **not** establish
  unlisted managed repositories, historical requests or fleet-wide Claimability.
- `OBSERVED_PARTIAL`: all listed sources were readable, but unresolved
  open Issue roles leave the total number of TASKs unproven.
- `SOURCE_UNAVAILABLE`: one or more listed original Issue sources were
  unreadable/noncurrent. Reported numeric counts are **observed only**,
  not a complete portfolio or proof of zero missing tasks.
- `NO_LISTED_REPOSITORIES`: no current repository Controls were enumerated;
  zero numeric counts are **not** proof of globally absent work.

The existing numeric fields retain their old observed-count values for
backward compatibility. Consumers requiring the absence of other work must
explicitly require `inventory_coverage_status=COMPLETE_READ` **and** verify
that the listed repository scope is the scope of their decision. A missing
source must never become a confirmed empty repository. This call is **only**
a managed-repository locator; it does not enumerate
addressed KAEP roots, choose a Task, publish supply, grant Claim/Provider
authority or prove a complete work inventory. After selecting a relevant
repository, bootstrap its Control and use the existing scoped TASK/Workspace
read with original Issue validation. Supplying `--repository` to portfolio
or omitting it from the other CLI operations is rejected before any live read.
There is no new background scan or schedule; this is the same bounded
read-only MCP service's already-available portfolio projection.

### Per-repository Human Portfolio fallback (already-owned implementation)

After the target repository has been identified and its canonical Control read,
an MCP-unavailable client may inspect its existing source-owned Human
Portfolio with the same GET-only service:

```sh
python -m tools.devflow_read_cli human-portfolio --repository kinoko34077/devflow
```

This delegates to the accepted MCP `get_human_portfolio(repository)`
implementation with no duplicate publication parser, source classifier or
write operation. It preserves its original `complete`, source and
human-attention diagnostics; it **does not** clear Human gates, authorize a
Claim or convert publication into an Offer. The repository remains required,
unlike the targetless `portfolio` locator.

### P2a exact TASK read without a full repository Issue inventory

A selected read-only Consumer may ask the same existing Devflow source classifier
to verify **one** owning Issue using the direct GitHub Issue GET. This does not
list the target repository's other Issues, depend on their classification or
pretend to know whether other tasks exist. The trusted devflow Repository Control
is still checked, and the source author, exact Issue identity, V1/V2 metadata
and open TASK state pass the existing single-issue classifier.

```sh
python -m tools.devflow_read_cli scoped-task --repository kinoko34077/devflow --issue-number 477
```

MCP equivalent: `get_scoped_task_read(repository, issue_number)`. A verified
open TASK returns `VERIFIED_SCOPED_TASK` plus **one** `task_record`;
closed/non-TASK/untrusted/invalid source returns no verified task and an explicit
reason. Source read/identity failure remains `SOURCE_UNAVAILABLE`, not zero
work. `coverage_status=NOT_EVALUATED_FOR_OTHER_ISSUES` and both
`can_replace_manual_active_work=false` / `can_authorize_execution=false`
are invariant. The independent manual Control and Human/security/Claim gates
remain authoritative where required. Do not use this endpoint as an all-work
inventory, automatic selection feed or permission to start execution.

The live Work View and exact TASK read expose the same **source-declared**
`source_selection` object on verified TASK records (also carried by the
existing Workspace known-task entry). Its `priority`, `risk`, `work_order_ref`
and `implementation_ref` are the existing validated metadata values, or
`null` where not declared. These are read-only triage facts: a reference is
an unverified locator, not resolved dependency/implementation evidence;
priority is not provider rank, and risk is not independent risk acceptance.
The existing gates, exact source rechecks, and Claim authority remain
independent. This additive live facade does not change the base M1
projection, compact M2 cache or its source digest.

### Published candidate vs current TASK source preflight (read-only)

When `--include-published-supply` is used, each *validated published Control*
candidate contains `task_source_alignment` and `task_body_sha_verified`.
The Workspace first reuses the **already-read** current, source-classified TASK
records; it never creates a second TASK classifier or converts a candidate
into an authorized Claim:

- `TASK_SOURCE_UNAVAILABLE`: the listing or an exact original-source GET
  failed or was not current; this is **unknown**, not proof of no work.
- `TASK_METADATA_DIVERGED`: the published status, scope-ready, or
  human-confirmation fields disagree with a current trusted V1 TASK record.
- `TASK_METADATA_MATCH_ONLY`: those three fields match the observed V1
  record, but its original Issue body hash was not verified.
- `PUBLISHED_BODY_MATCH_NOT_CLASSIFIED`: the candidate has **no current
  verified V1 TASK row** (including when the repository-wide Issue LIST cannot
  be read), but an independently successful exact original-Issue GET confirmed
  trusted owner/identity, OPEN state and the canonical body SHA-256 in its
  existing admitted publication. In this case `task_body_sha_verified=true`
  establishes **only exact publication-source freshness**, not V1 role
  classification, repository-list recovery, task assignment, execution
  eligibility or a complete work inventory.
- `TASK_SOURCE_HASH_MISMATCH`, `TASK_SOURCE_UNTRUSTED`, or
  `TASK_SOURCE_NOT_OPEN`: the direct original failed the corresponding
  verification. These never imply admitted work or Claimability.
- `TASK_NOT_OBSERVED`: a candidate is not in the classified cohort but the
  optional direct source read was intentionally skipped because more than
  **16 candidates** were published; no absent-task conclusion follows.

The additional direct GET is bounded to at most 16 **already published**
candidate Issue references, only on opt-in Workspace reads when the candidate
has no trusted current V1 TASK record **or the whole-repository Issue LIST is
unavailable**. A direct successful GET does not change a failed LIST into
`COMPLETE`, clear `has_unknown_work`, populate `known_tasks`, or grant access
to other Issues. If the exact GET also fails, the candidate stays
`TASK_SOURCE_UNAVAILABLE`. All statuses retain `claimability=NOT_EVALUATED` and
`can_authorize_execution=false`; `known_tasks` and incomplete coverage remain
unchanged. Runtime conflicts, reviewer/worker identity,
work-source hash, and formal supply/Claim admission remain separate. The optional direct-source preflight may add up to 16 bounded GETs but never
modifies an existing published Control or Issue.

The Workspace command combines repository TASK observations and bounded recipient KAEP discovery. Published Control candidate evidence is an independent opt-in observation. It does not prove there are no historical requests when `has_unknown_work=true`; a published candidate is not a currently claimable Task. The additional flags are optional; for smaller checks or old clients, `work-view` and `inbox` remain valid, and the manual Control/#503 fallback remains in force. Existing operating Codex processes are not silently migrated by updating this document; the new tool must be visible to that client's own MCP registry after its normal refresh. Portfolio-wide discovery starts with existing `get_portfolio_projection()`, which does not authorize widening repository-scoped work or selecting a runnable Task.

For one Issue's source-linked effective Goal Context, both client paths call the
same `DevflowService.get_issue_goal_context` method and return the same structured
projection:

```sh
python -m tools.devflow_read_cli issue-goal-context --repository kinoko34077/<repo> --issue-number <N>
```

The MCP equivalent is `get_issue_goal_context(repository, issue_number)`. It
preserves source contexts, citations, proposals, effective specifications and
unknowns. It does not prove citation truth. If neither shared entry is available,
read the exact Issue and explicit parents directly from GitHub; inaccessible or
malformed sources remain unknown, not empty.

For a candidate plan that explicitly lists typed effects, use the shared
read-only comparison. Only an exact `key` + `scope` match against a complete,
adopted Goal Context claim can produce `CONFLICTS_DETECTED`; inferred, proposed,
removed, inaccessible, or unrepresented conditions remain unknown or unchecked.
The result covers declared effects only, never claims the plan is complete,
does not authenticate Issue authorship or authority labels, evaluate prose
meaning or citation truth, or authorize work.
Source authority in this contract is a declared Issue assertion; the checker
does not authenticate its author.

```sh
python -m tools.devflow_read_cli assess-issue-plan \
  --repository kinoko34077/<repo> --issue-number <N> --plan-file plan.json
```

The MCP equivalent is `assess_issue_plan(repository, issue_number, plan)`. The
optional `Declared goal plan assessment pilot` workflow runs the comparator
from the event-pinned base commit, not PR-supplied code, for a single
machine-readable plan packet embedded between
`DEVFLOW_GOAL_PLAN_V1_BEGIN` / `_END` markers in a PR description. It reads
public Issues anonymously and has no repository token scope; inaccessible or
private source ancestry returns `NEEDS_EVIDENCE`. The workflow fails for a
direct deterministic conflict in the declared packet, but is not a required
branch-protection check. No packet is reported as skipped; neither this pilot
nor an omitted packet proves that all PR plans were assessed.

If the event-pinned base does not yet contain the comparator (as on its
introduction PR), the pilot reports `SKIPPED_EVALUATOR_NOT_ON_BASE` and exits
successfully without evaluating the packet. This is an explicit non-evaluation;
the workflow never runs PR-supplied evaluator code. A later PR based on the
merged comparator is required for hosted comparison evidence.

The packet is deliberately limited to intended typed effects; it is not a
second Issue/specification record. A set effect must include `value` (including
`false`, `0`, or `null`); a removal omits it. For example:

```json
{
  "schema_version": 1,
  "task_ref": "kinoko34077/<repo>#<issue>",
  "steps": [{
    "id": "change-runtime-path",
    "intent": "Use the existing realtime settings path",
    "declared_effects": [{
      "key": "runtime.path",
      "scope": "playback",
      "state": "set",
      "value": "existing-realtime"
    }]
  }]
}
```

To compare a claimed user-facing outcome with the required surface and target
artifact, use the read-only outcome observation adapter. It binds the packet's
Issue body hash to a fresh read of that exact Issue, then compares declared
surface and target strings. It does **not** parse the Issue to establish that
the declarations are requirements, fetch or authenticate evidence links,
verify authorship, or prove the runtime result. Its `DECLARED_ALIGNED` status
means only that the packet's declarations agree; source verification remains
`NOT_PERFORMED`, and task acceptance stays false.

```sh
python -m tools.devflow_read_cli assess-outcome-observation \
  --repository kinoko34077/<repo> --issue-number <N> --outcome-file outcome.json
```

The packet schema is deliberately explicit. `issue_body_sha256` must be the
current owning Issue body hash; `required_surface` and `required_target` are
declarations supplied by the caller, not values inferred by this comparator.

```json
{
  "task_ref": "kinoko34077/<repo>#<issue>",
  "issue_body_sha256": "<64 lowercase hex characters>",
  "required_surface": "PUBLIC_BROWSER",
  "required_target": "git:<full-commit-sha>",
  "observed_surface": "PUBLIC_BROWSER",
  "observed_target": "git:<full-commit-sha>",
  "observed_result": "SUCCESS",
  "evidence_refs": [
    "https://github.com/kinoko34077/<repo>/issues/<issue>#issuecomment-<id>"
  ]
}
```

The MCP equivalent is
`assess_outcome_observation(repository, issue_number, evidence)`. Outcome values
preserve `SUCCESS`, `FAILURE`, `VALID_NEGATIVE`, `UNKNOWN`, and `NOT_RUN`.
Surface or target mismatches are reported separately; absent target identity
remains `UNKNOWN`; missing or malformed references remain `NEEDS_EVIDENCE`.
The result never authorizes work, merge, release, deployment, permission
changes, or task-wide acceptance.

The existing unprivileged trusted-base pilot also reads one optional JSON
packet from a PR body between `DEVFLOW_OUTCOME_OBSERVATION_V1_BEGIN` /
`DEVFLOW_OUTCOME_OBSERVATION_V1_END`. A detected surface/target mismatch,
missing evidence, or declared runtime failure fails this optional check. A
valid negative, `UNKNOWN`, or `NOT_RUN` remains distinct. No packet or an
evaluator absent from the event-pinned base produces an explicit skip. The
workflow has `permissions: {}`: it validates declarations within the packet,
does not read the cited source, and does not verify whether the claimed Issue
hash is current. This GitHub result is contract-consistency evidence only, not
proof of public-browser, physical-runtime, or end-user success.

### Historical example: japanese-orthography #310 S310-A

Use this only as a narrowly accepted, historical public-browser case. The owner
receipt records the deployed source target and a bounded set of browser checks:
[#310 comment #6106750343](https://github.com/kinoko34077/japanese-orthography/issues/310#issuecomment-6106750343).
The packet below binds the comparison to the #839 Issue-body revision observed
on 2026-10-31. Any later edit to that body requires a new hash.

```json
{
  "task_ref": "kinoko34077/devflow#839",
  "issue_body_sha256": "d08d84941f2db9de48b0cac19d2a709ff12d85034bd9bbd20f19c13166479f74",
  "required_surface": "PUBLIC_BROWSER",
  "required_target": "git:f38d562edfda0bbaefaa3e1b6d71ccb078c26364",
  "observed_surface": "PUBLIC_BROWSER",
  "observed_target": "git:f38d562edfda0bbaefaa3e1b6d71ccb078c26364",
  "observed_result": "SUCCESS",
  "evidence_refs": [
    "https://github.com/kinoko34077/japanese-orthography/issues/310#issuecomment-6106750343"
  ]
}
```

That receipt is a past limited observation, not a fresh check of today's Pages
content or proof that every #310 scenario works. The separate tokenWindow
fixture witness in [#310 comment #6106079188](https://github.com/kinoko34077/japanese-orthography/issues/310#issuecomment-6106079188)
is `FIXTURE_PARITY`, so treating it as `PUBLIC_BROWSER` must produce a surface
mismatch; it is a false-positive control, not a second browser success.
Gesture IME [#203 comment #6116020441](https://github.com/kinoko34077/gesture-ime/issues/203#issuecomment-6116020441)
preserves the reported physical failure while installed IPA identity remains
unknown. These examples test declaration handling; the comparator does not
fetch or authenticate the linked comments.

A follow-up PR based on a commit that already contains this evaluator can carry
the #310 packet between the pilot markers. Its hosted Actions output should be
recorded as declaration-consistency evidence only. The introduction [PR #840](https://github.com/kinoko34077/devflow/pull/840)
explicitly reported `OUTCOME_PILOT=SKIPPED_EVALUATOR_NOT_ON_BASE` in its
[hosted run #41236135413](https://github.com/kinoko34077/devflow/actions/runs/41236135413),
because the event-pinned base did not yet include this evaluator.

A zero-result Codex/AWAITING_REVIEW query with `coverage_status=INCOMPLETE`
or `has_unknown_work=true` is *not* the end of a recipient message check:
non-TASK original Issues can contain authentic KAEP roots. For an
**already-running, authorized** Codex Cloud task that needs those messages,
reuse the existing B6 read-only bounded original-Issue union, not another
classifier or MCP server:

```sh
python -m tools.kaep_live_union_cli --recipient codex --response-format agent-api
```

This is a separate B6 candidate-discovery path (#680), not an MCP call or an
Agent Inbox authority upgrade. It combines the current public candidate
index and a bounded updated-comment window, then re-fetches original Issues
with the canonical actor/KAEP/recipient validator (up to 40 source Issues).
The public index and updated-comment window cannot prove that every new,
old, or private root was found. `BOUNDED_UNION_READ` does not authorize
execution or prove pickup; `PARTIAL_UNKNOWN`, `BLOCKED`, an empty response,
or an unverified current HEAD require direct source/Control and #503 fallback.
No timer, credentials, network settings or MCP registration are installed by
this workflow. Existing B5 (#531) remains incomplete until genuinely trusted
full-source coverage and recipient/Consumer parity are proved.

`inbox` also accepts `--limit` (1–20, with the same canonical limit
as the MCP Agent Inbox), `--offset` (nonnegative), `--recipient` and
`--work-status`; honor its `next_offset`, `truncated` and source/coverage
fields. Invalid Inbox parameters fail locally with exit code 2 and a
non-secret, fixed `reason_code` **before GitHub Control or Issue GETs**;
`--limit 21` and higher cannot be used to bypass the MCP's bounded read
contract. Agent Inbox's per-Issue source mailbox is bounded to 500 stored
comments: the GitHub reader stops after observing the 501st comment, returns
an overflow sentinel to the unchanged strict parser, and retains
`ISSUE_COMMENTS_LIMIT` / `has_unknown_work=true` rather than presenting an
empty or complete source. This bound is **only** used by the MCP Inbox
consumer; other callers such as bootstrap provenance verification continue
to read their full required histories. For an existing scheduled Claude
check-in, keep using the established `tools.kaep_agent_inbox_cli` and its
`--pending-only` behavior; this CLI does not start a check-in or manage timers.

### Approved #789 public pointer discovery (already-running Claude only)

Physical successor [devflow #789](https://github.com/kinoko34077/devflow/issues/789) is an approved, publicly readable KAEP pointer index; old #503 remains read-only fallback. The machine-TASK `get_agent_inbox`/native Inbox and default `kaep_live_union_cli` do **not** by themselves consume new #789 index comments. If an **already-active Claude recipient** sees `INCOMPLETE`/unknown machine coverage or needs new public Claude pointers, use the accepted read-only, canonical A3 two-index CLI:

```sh
python -m tools.kaep_discovery_reader --dual-shadow --expect-notice-actor kinoko34077 --expect-source-actor kinoko34077
```

Add `--pending-only` to retain verified roots without an observed answer, including receipt-only ACKs and BLOCKED reports that need attention. Roots with a cancellation observation are omitted. An ANSWER alongside BLOCKED remains visible for reconciliation. `omitted_answered_or_cancelled_count` records the omitted roots. This does not change the partial/unknown status, prove absence of work, or authorize an answer.

This reuses the strict original source verifier against bounded #503 + #789 inputs, not a second Inbox. The malformed old #503 may produce `PARTIAL_UNKNOWN` with **exit code 2** even when verified `source_verified_roots` are present; parse and inspect the returned JSON instead of discarding those candidates based solely on the exit status. `index_diagnostics`/`index_status` preserve rejected/blocked/unknown information. An unreadable original does not stop the scan of later index entries: it stays listed under `blocked`, `next_after_id` does not pass it, and `index_scan_exhausted` says whether the bounded scan reached the end of that index. An empty, filtered, or recipient-mismatched #789 read does not prove no work; a pointer alone proves neither model pickup nor current HEAD. Re-read candidate original Issue/actor/recipient/current HEAD and owning Control before any work.

One specifically authorized READ_ONLY transaction is recorded on [#771](https://github.com/kinoko34077/devflow/issues/771): original #771@6337489614 → pointer [#789@6337496561](https://github.com/kinoko34077/devflow/issues/789#issuecomment-6337496561) → correlated ACK [6338334466](https://github.com/kinoko34077/devflow/issues/771#issuecomment-6338334466) and ANSWER [6338343220](https://github.com/kinoko34077/devflow/issues/771#issuecomment-6338343220). The ANSWER self-reports that a running Claude Code session strictly read the original and pointer. It marks the result PARTIAL because expected HEAD `25dde358cd4514aab914d589855d94ef3662ecf2` was stale at the time. The shared GitHub author/model footer is not independently authenticated session provenance. **No live Claude runtime invocation of #789 has been independently verified**, and this evidence does not prove current-HEAD acceptance or unattended wake; do not replay the answered request.

This is **not** a scheduled check-in, CLI/agent launch, token setup, permission grant or automatic ACK/ANSWER. Protocol owner #503, producer #771, recipient/B6 #680.
Exit code 0 means the read method returned structured data; it does **not**
mean that every Issue was classified or that any agent was assigned work.
`INCOMPLETE`, `has_unknown_work=true`, `UNAVAILABLE` and empty filtered
`issues` must retain the canonical manual Repository Control and KAEP
[#503 fallback](https://github.com/kinoko34077/devflow/issues/503).
Exit code 2 with `{"status":"BLOCKED",...}` means a failed read, not an
empty work inventory. This CLI cannot authorize a Claim, write an Issue or
prove the Codex MCP registry / GitHub token identity is functional.

### Three-read troubleshooting (bootstrap / work-view / inbox)

Do the comparison **inside the failing client runtime** and for the **same
repository**. Distinguish missing registration from a tool invocation failure:
first inspect the MCP tool catalog / stdio `initialize` + `tools/list` for
`bootstrap_repository`, `get_repository_work_view` and `get_agent_inbox`.
If tools are not registered, GitHub code/CLI success does not repair client
discovery. Machine-local historical startup grace fix [#113](https://github.com/kinoko34077/devflow/issues/113)
must not be presumed current without a fresh handshake failure measurement.

When a current checkout and GitHub GET access exist, run the three CLI commands
above for the **same target** and compare their return codes. All three route
to the same core service; Inbox depends on Work View, and Work View depends on
bootstrap's verified Control read. A shared failure may cascade from an
earlier GitHub read or Control validation; it does not establish three
independent defects.

For a blocked CLI read, `reason_code` is a fixed, redacted diagnostic:

| Code | Meaning / next check |
| --- | --- |
| `GITHUB_HTTP_401` | GitHub rejected authentication; inspect that runtime's read-capable credentials without printing them. |
| `GITHUB_HTTP_403` | Access policy, authentication scope **or** rate limits remain ambiguous when no explicit exhaustion header is present; inspect safe response metadata. Do not assume a missing token. |
| `GITHUB_HTTP_403_RATE_LIMIT` | HTTP 403 explicitly reported `X-RateLimit-Remaining: 0`; the reported GitHub API bucket was exhausted. Use an already-authorized authenticated read path or wait for reset; do not silently change tokens or permissions. This code does not imply a particular token identity. |
| `GITHUB_HTTP_404` | Resource absent **or** inaccessible (including hidden Private repositories); confirm exact repo identity and access independently. |
| `GITHUB_HTTP_429` / `GITHUB_HTTP_OTHER` | API throttling or another HTTP failure; check GitHub availability and retry only after the cause is understood. |
| `GITHUB_NETWORK_UNAVAILABLE` / `GITHUB_INVALID_JSON` / `GITHUB_REDIRECTED_READ` | Network, invalid API body or changed observed identity; keep reads fail-closed. |
| `CONTROL_NOT_FOUND_OR_UNTRUSTED` / `CONTROL_AMBIGUOUS` | No single accepted open Control; inspect its author/provenance and exact title through canonical GitHub reads. |
| `CONTROL_SCHEMA_INVALID` / `CONTROL_REPOSITORY_MISMATCH` | The Control failed required sections or repository identity checks; do not bypass validation. |
| `INVALID_ISSUE_NUMBER` | An Issue-scoped operation needs one positive Issue number; check the command arguments. |
| `ISSUE_NUMBER_ON_NON_ISSUE_OPERATION` | `--issue-number` is valid only for Issue-scoped operations (`issue-goal-context`, `assess-issue-plan`, `assess-outcome-observation`); remove it for other operations. |
| `PLAN_ON_NON_ASSESSMENT_OPERATION` | `--plan-file` is valid only for `assess-issue-plan`. |
| `OUTCOME_ON_NON_ASSESSMENT_OPERATION` | `--outcome-file` is valid only for `assess-outcome-observation`. |
| `DEVFLOW_READ_UNAVAILABLE` | Unclassified core failure; preserve manual Control and exact original Issue reads rather than infer no work. |

Codes are not proof of the underlying cause (for example, 403 and 404 remain
ambiguous). The CLI never emits the original exception text, secrets, raw URLs
or response headers. Successful output remains unchanged; partial/unknown
coverage still requires manual Control and KAEP #503 fallback. Do not change
tokens, client registration or system timers as an implicit read workaround.

Cloud evidence on #531 separately establishes existing Agent Inbox CLI and
public GitHub GET execution. It does not independently prove a fresh Cloud task
has run each read-only adapter operation; real-task execution remains a
separate acceptance check. Authentication verification and Cloud tool
registration are independent of this read-only fallback.

For Cloud **Issue writeback and credentials**, see [Codex Cloud GitHub access](CODEX_CLOUD_GITHUB_ACCESS.md): repository reads, PR publishing and Issue comments require distinct evidence; do not put a write-capable token in source or presume the Cloud client inherits ChatGPT GitHub auth. The supported CLI above remains GET-only.

## Control Issue trust boundary

devflow is a public repository, so anyone can open an Issue with a canonical-looking title. Repository Control discovery (`get_repository_control`, `bootstrap_repository`, `list_managed_repositories`) accepts directly authored `[REPO] <repo>` Issues only when the actor's numeric GitHub `user.id` is allowlisted (`79015263`); a supplied login must match `kinoko34077`. `author_association` (`OWNER`, `MEMBER`, or `COLLABORATOR`) is supplementary metadata and never grants trust by itself. A bootstrap-generated Control may be bot-authored, but only through the dedicated derived-trust verifier: the Control must point to the exact devflow `[REPO CREATE]` request, the request must be either open or closed with `state_reason=completed`, must have an allowlisted numeric author identity and contain one valid `repository-bootstrap.v1` payload for the target, the request must have a successful terminal `DONE` comment from the GitHub Actions bootstrap executor naming the same Control, and the target repository's `.github/repository-bootstrap.json` must exactly match the request reference, canonical URL and repository identity. The verifier also requires one exact open Control title and the canonical devflow repository identity.

This is provenance-derived trust, not a bot allowlist. Arbitrary bot Issues, missing or malformed provenance, untrusted requests, mismatched targets, closed requests with `not_planned` or missing/unknown reasons, requests without authenticated terminal `DONE`, and collisions are rejected fail closed. Controls generated before the machine-readable `repository-bootstrap-control.v1` block was introduced remain eligible only when their canonical legacy provenance text passes the same chain validation.

`get_sync_health` reads the documented, closed machine observation [devflow#41](https://github.com/kinoko34077/devflow/issues/41) . It uses the existing exact Issue GET and identity validator, then requires the pinned numeric Issue ID `5579583279`, exact title, closed state, numeric creator ID `41898282` and matching `github-actions[bot]` login, a text body with unique sections and a documented Result value. No title discovery or alternate Issue fallback is allowed. This exception is scoped only to the fixed Sync Health observation: it does not add the bot to the shared trusted-author policy or establish Control, TASK, KAEP, Session or write authority. The creator identity does not authenticate the latest editor or independently verify the referenced Actions run or Project state. A replacement record requires an explicit reviewed identity-contract update. `ignored_untrusted_candidates` remains an empty compatibility field because no candidates are enumerated; `candidate_scan_performed=false` makes that limitation explicit. Mismatches or failed reads are unavailable, never a successful health observation.

## Exact Issue identity

`get_issue` validates the observed GitHub object, not the caller's request. The response `number` and `repository_url` must match the requested Issue (repository compared case-insensitively), pull requests are rejected, and any HTTP redirect (transfer, rename, misrouting) fails closed with a non-secret diagnostic. The caller-supplied identity is never used to fill in or relabel a response. A renamed repository must be requested by its current name.

`get_issue_goal_context` keeps the raw `get_issue` response contract unchanged.
It uses that same identity-checking reader for the requested Issue and every
explicit parent reference, with the R1 bounded resolver. Incomplete ancestry
returns explicit unknown values and bounded diagnostics; it does not expose a
failed reader's response body or treat absence of data as an adopted value. The
CLI uses the same service and emits only its fixed, redacted reason codes when
the top-level Issue read is blocked.

## Runtime

Requirements:

- Python 3.11+
- `pip install -r requirements-mcp.txt`

Start directly:

```powershell
py tools/devflow_mcp.py
```

The MCP uses stdio transport.

## GitHub authentication

Public devflow reads can work without a token. A token is recommended for rate limits and required when devflow or a target repository is private/access-controlled.

Token lookup order:

1. `DEVFLOW_GITHUB_TOKEN`
2. `GITHUB_TOKEN`
3. unauthenticated GitHub REST

Use a read-capable token only. Do not commit tokens to this repository, `.mcp.json`, `AGENTS.md`, `CLAUDE.md`, or other shared files.

### Shared management acquisition and recipient delivery

For a known overlap in read demand across AI consumers, prefer **one existing authenticated management-side read**, not one anonymous read per worker. This applies only where the existing management actor is already authorized to read the requested sources and share the resulting public evidence. The registered MCP or existing authenticated GitHub access is preferred; do not change credentials or silently switch accounts. The existing MCP/CLI `GitHubReader` token lookup order and no-redirect/identity checks remain unchanged. The separate gh-based KAEP search path below supplies bounded read-only observations and does not establish that `GitHubReader` transport or a fresh execution-admission proof.

- For a public KAEP source cohort already selected by the manager, reuse `tools.kaep_issue_search_view.build_search_list(..., recipient="all")` with deduplicated known locators and the existing `fetch_issue` / `fetch_gh_pages` readers. For bounded search discovery on an existing authenticated management checkout, the existing CLI is:

  ```sh
  python -B -m tools.kaep_issue_search_view --repository kinoko34077/devflow --expect-source-actor kinoko34077 --recipient all --format json
  ```

  It validates each original Issue and full candidate mailbox through the existing actor/recipient/reply-chain checks, then projects all supported recipient categories from those same reads. `all` means the existing KAEP recipient enumeration, not automatic provider registration or dispatch. Keep the all-recipient result on the authorized management side and use only the relevant, shareable rows for each consumer. For work state use the existing Work View/Workspace and native single-invocation Control-list reuse; retain the B6 single-recipient index/prior-report/freshness semantics and manual fallback. A bounded or failed read is not a complete portfolio or absence of other work.
- For immutable public source code and guidelines, reuse already verified source bytes or the necessary excerpts through existing task inputs/attachments. Bind evidence to repository/public visibility, exact commit, path, Git blob identity, and byte/excerpt digest and range; identify the supplying actor, scope, and observation time. The [public source-excerpts evidence contract in #209](https://github.com/kinoko34077/devflow/issues/209#issuecomment-8186088514) is an existing example. Do not re-fetch identical immutable blobs solely because a different consumer needs them, or claim a supplied excerpt was directly fetched by that consumer. Keep the owning original authoritative; changed revisions, insufficient coverage and missing evidence require the appropriate new read.
- Mutable Issue/Comment/HEAD, current execution eligibility, Claim/Lease, approvals and effects are different from immutable source evidence. Record actual source identifiers, validated author, current observation time and source revision/digest as applicable. Reuse within the same bounded observation for advisory/context purposes; before an effect, the authorized manager or worker must independently satisfy the existing fresh source/HEAD/Claim and execution admission requirements. A stale snapshot, a missing source, a pointer, recipient filter or task attachment never grants permission. Preserve `has_unknown_work`, `can_authorize_execution=false` and the existing freshness/coverage semantics.
- Do not send management tokens, session data, raw private material, the entire multi-recipient result, account credentials or new read capability to workers. Public-only evidence must be verified as such; private Drive originals remain in their authorized source/consumer scope. Use the existing provider's authorized input channel (including Workboard/EC task inputs where applicable), not a new server, queue, persistent cache or duplicate authority. If there is no overlapping demand, use the normal scoped existing route rather than broadening the read. No additional model invocation is required to acquire or distribute evidence.

Representative live evidence: [#1408 management read](https://github.com/kinoko34077/devflow/issues/1408#issuecomment-8191519005) and [#1409 original-source result](https://github.com/kinoko34077/devflow/issues/1409#issuecomment-8191523015). Existing authenticated gh and one exact Issue + comments-loader invocation validated the current genuine Codex request in a multi-recipient projection. This does not prove all client registrations, provider pickup, authenticated execution admission or whole-portfolio coverage.

## Agent Workspace U1 opt-in unified read (devflow #869 / #870)

The additive `get_agent_workspace(repository, recipient="codex", limit=20, offset=0, work_status=None, include_recent_kaep=False, include_published_supply=False)` MCP tool and `python -m tools.devflow_read_cli workspace --repository kinoko34077/devflow --recipient codex` reuse **one current repository work-view read** plus the existing bounded original-comment TASK Inbox read and one immutable-source coordinator snapshot read. Existing `get_repository_work_view`, `get_agent_inbox` and CLI operations are unchanged.

This is a **read-only observation / U1 opt-in consumer**, not an authoritative task queue or all-work index. `known_tasks` means classified TASK records **without Claim eligibility assessment**. Without the U2 opt-in flag, `messages` covers only TASK-scoped Inbox roots; with it, verified indexed and recent non-TASK original roots can also appear. Historical originals outside both sources remain unknown (#531/#680/#771). **At U1 acceptance**, `ongoing`, `offers` and `waiting_recovery` were `NOT_INTEGRATED` with `entries=null`; the later R2 Claim observation is described below. Workspace `has_unknown_work=true` while the global KAEP source universe remains unproven; it retains the source `source_error` / `coverage_status`, Inbox page `next_offset`, error codes and `manual_control` fallback. `can_authorize_execution=false` and `can_replace_manual_active_work=false`.

The top-level `coverage_status_scope=WORK_VIEW` identifies the existing `coverage_status` as the Work View inventory status, not a summary of every Workspace section. `sections.known_tasks.unresolved_issue_discovery` forwards the same Work View locator object without another Issue-list read. Role-review locators are not TASK entries or claims; a failed source retains null lists. For exact known TASK reads, use the existing scoped precedence; for recipient requests, use the message section's own cohort/recent diagnostics; for published supply, ongoing Claims and recovery, use the respective existing source status. An unrelated incomplete cohort does not invalidate an independently verified read, and none of these observations authorizes execution or proves all work is absent.


Deployment/rollback: Clients must explicitly opt in; old MCP/CLI consumers are not migrated. If this view is unsuitable, call existing `get_repository_work_view` + `get_agent_inbox`. No new local MCP settings, permissions, credentials, automatic triggers, coordinator mutations or new stored state are involved. Do not switch the controller or retire #503/manual fallback on U1 evidence alone.

### U2 opt-in bounded indexed + recent KAEP discovery (devflow #869 / #872 / #881)

Add `include_recent_kaep=true` to `get_agent_workspace`, or use `python -m tools.devflow_read_cli workspace --repository kinoko34077/devflow --recipient codex --include-recent-kaep`. The **same existing flag** now reuses B6 `kaep_live_union_cli.read_union`: the pinned **uncredentialed** public Pages candidate index and the latest authenticated GitHub updated-comment window are combined, then each deduplicated original Issue is checked by the existing canonical B6 verifier once. The entire public index is validated, but only the explicitly selected Workspace repository is queried or returned; no GitHub bearer token goes to Pages. Original Issue TASK classification is **not** required for KAEP discovery. Indexed old non-TASK requests and live unindexed recent requests may be visible together, without converting messages into task assignments. The scoped original-source read retains the stored `expected_head` (including null) in each B6 message row, with `head_freshness=NOT_REVALIDATED`. Consumers can distinguish requests for different heads before deciding which current original to inspect; the value is not proof of current HEAD or permission to execute. Both union and recent-only fallback reuse the verified root without extra requests. Workspace rows observed through B6 also retain `source_issue_state` (`open` or `closed`) from the exact original Issue read, including when the same root already appears in the TASK Inbox. This is a separate source observation, not a change to the reply status: a closed Issue may still have a root without a compatible reply. Neither closure nor a pending reply determines whether work is currently needed; original source and current HEAD must still be checked before action. TASK-only rows do not assert this B6 observation. A native GitHub PR locator whose identity has been checked is rejected with `PULL_REQUEST_NOT_TASK`, rather than reported as `SOURCE_READ_UNAVAILABLE`. This is a confirmed source-kind rejection, not a transient transport failure or an admitted mailbox; do not retry it as a network failure. Coverage remains partial, and other verified originals remain available. Public snapshot and unscoped CLI output are unchanged.

Within a single Workspace call, B6 first checks the exact original Issue and its bounded comment history. The TASK Inbox then reuses successful comment rows for the same repository and Issue (identical read bounds); both consumers retain their own strict validation and diagnostics. A confirmed rate-limit failure (HTTP 403 with remaining zero or HTTP 429) is shared as unavailable for that same mailbox rather than immediately repeating the identical read. Other transient failures retain the existing recovery path; independent mailboxes remain eligible, and later Workspace calls fetch current sources again. Failed reads are never reused as empty results. This avoids duplicate comment requests without adding a persistent cache, changing source coverage, or granting execution authority.

The updated-comment window is bounded to 100 entries per requested repository. A full window, stale/partial index, missing originals or other source uncertainty stays `PARTIAL_UNKNOWN`, **not** complete Inbox. If **only** the recent-comment GET fails, already-indexed sources are still strictly revalidated and displayed with `RECENT_WINDOW_SOURCE_UNAVAILABLE` warning and `PARTIAL_UNKNOWN`; the missing recent hint cohort is not proof of an empty window. Older original roots that appear in neither the public index nor recent window remain unknown. When Pages index GET/validation fails, the same flag falls back to the previous strict recent-only B6 path, marks `index_status=UNAVAILABLE`, and retains an explicit partial warning; if the live GET also fails, existing TASK-cohort roots remain observable with failure recorded. Results include source provenance (`INDEXED_SOURCE`, `LATEST_COMMENT_SOURCE`, `BOTH`), not Claim eligibility or current HEAD verification. Neither a verified pointer nor an indexed root permits Agent wake, task Claim, #503/#789 fallback retirement, or full B5 acceptance. The `limit`, `offset` and `work_status` arguments page/filter only the TASK-scoped Inbox comment reads; they do **not** page/filter the optional indexed+recent B6 source roots or the `known_tasks` list, which have separate bounds/coverage. Default `include_recent_kaep=false` remains unchanged; old `get_agent_inbox` and manual Control continue working.

### U3 opt-in published Control supply observation (devflow #869 / #874)

Use MCP `get_agent_workspace(..., include_published_supply=true)` or CLI `python -m tools.devflow_read_cli workspace --repository kinoko34077/devflow --recipient codex --include-published-supply`. The Workspace reads the already-accepted Control identity again and delegates candidate projection parsing to the existing `tools.maintenance_supply.observe_published_admissions` owner. This is **not** an alternative candidate parser, ranking engine, second task database or Claim authority.

`known_tasks` is the observed Issue TASK list; it is **not execution supply**. The optional `published_supply` reports a validated empty Control publication as `NO_PUBLISHED_CANDIDATES` with `entries=[]`, a nonempty publication as `PUBLISHED_SNAPSHOT_ONLY`, missing block as `NOT_PUBLISHED/entries=null`, and invalid/unavailable identity as `SOURCE_UNKNOWN/entries=null`. Neither observed candidate presence nor absence proves a Claim or availability; original Task freshness, current capabilities, owner/publisher 3C and execution-coordinator runtime eligibility remain authoritative in their existing flows. The source is read-only and opt-in; it never publishes, withdraws, claims, runs a provider or changes User/Agent settings. Rollback: omit the flag; all older CLI and MCP calls remain compatible. #209 currently states ordinary supply is absent; this observation cannot manufacture it.

## R2 coordinator Claim observations (devflow #869 / #952)

The default `get_agent_workspace` / `workspace` path reads execution-coordinator Issue #3 through the immutable `kinotch-execution-coordinator` dependency pinned in `requirements-mcp.txt`. It reuses `GitHubStateStore` plus `query.get_state_result`; it does not duplicate the parser or call a mutation method. `ongoing` and `waiting_recovery` are scoped to the requested repository and cover all coordinator `worker_id` values because there is no trusted mapping from the Inbox `recipient` to a coordinator worker identity.

`ongoing` contains validated Claims with a live lease and state `CLAIMED` or `RUNNING`. `waiting_recovery` is deliberately `PARTIAL`: it contains only exact `WAITING` Claims or Claims whose lease is expired at the observation time. It returns the source Issue ref, source `updated_at`, observation time, role, worker, state, wait reason and lease. `recovery_candidates_status` remains `NOT_INTEGRATED`, and each row's `recovery_eligibility` is `NOT_EVALUATED`; no row authorizes a new Claim. A current empty snapshot yields `entries=[]`. A missing package, unavailable source, invalid snapshot, malformed Claim or missing/inconsistent timestamp yields `UNKNOWN/entries=null` for only the coordinator-dependent sections, preserving independent Workspace sections. Workspace-wide `has_unknown_work`, `can_authorize_execution=false` and the #503/#531 fallback remain unchanged.

`offers` remains `NOT_INTEGRATED/entries=null`. The current Controller flow selects an Offer during its auto-launch run and writes it to that run's local `offer.json`; Issue #3 stores Claims, not Offers. The bounded Control candidate publication (`published_supply`) is not a current Controller Offer. A later source-owned reader is required before R2's Offer/recovery-candidate acceptance can be completed or #869 U5 can be considered complete.

## KAEP Agent Inbox operational status

As of 2026-10-15, the read-only MCP function `get_agent_inbox` and native CLI `python -m tools.kaep_agent_inbox_cli` are merged on main. A Claude Code session reported its existing idle check-in executed the CLI and discovered a new, non-pointer KAEP root before direct Issue lookup, then stored actual source-correlated [ACK/ANSWER on #553](https://github.com/kinoko34077/devflow/issues/553). This is **functional E2E evidence with a self-reported trigger path**, not an independently authenticated wake or automatic MCP registration. The recurring user-managed prompt had been modified earlier to add generic CLI invocation; connecting this MCP alone does not schedule or cause an agent to read it.

A client may call `get_agent_inbox` with `recipient="codex"` (positive read-contract/negative-routing regression [PR #556](https://github.com/kinoko34077/devflow/pull/556)). Actual Codex check-in pickup is **not** confirmed. With `coverage_status=INCOMPLETE` or `has_unknown_work=true`, preserve canonical manual Control and the KAEP [#503 pointer discovery fallback](https://github.com/kinoko34077/devflow/issues/503); do not treat a filtered empty list as zero work. No new user/agent schedules, session settings, GitHub credentials, provider launch, or Claim authority result from this interface.

## Required agent trigger

Connecting an MCP server does not guarantee that an agent will call it. Client instructions must explicitly state when live devflow is required.

Use this rule in Codex/Claude global instructions:

```text
For KiNoTch managed work, call Devflow MCP `bootstrap_repository` at session start
or when the repository, task scope or governing sources change. Reuse its returned
canonical references within that scope. Follow devflow/AGENTS.md for current
task-specific evidence and action-time checks.
```

## Codex

Current Codex supports stdio MCP servers through `~/.codex/config.toml` and shares MCP configuration between CLI and IDE extension.

Example user-level configuration:

```toml
[mcp_servers.kinotchDevflow]
command = "py"
args = ["C:\\path\\to\\devflow\\tools\\devflow_mcp.py"]

[mcp_servers.kinotchGuidelines]
command = "py"
args = ["C:\\path\\to\\.ai-guidelines\\guidelines_mcp.py"]
```

Keep the token in the process environment rather than hard-coding it in the TOML. Verify with:

```powershell
codex mcp list
```

Add the required agent trigger above to user-level `~/.codex/AGENTS.md` (Windows: `%USERPROFILE%\.codex\AGENTS.md`) so Codex calls the MCP automatically when the task depends on live managed-repository state.

Official references:

- https://developers.openai.com/learn/docs-mcp
- https://developers.openai.com/docs/config-file/config-reference

## Claude Code

Claude Code supports local stdio MCP servers and user-scope MCP configuration.

Example:

```powershell
claude mcp add --scope user kinotch-devflow -- py C:\path\to\devflow\tools\devflow_mcp.py
claude mcp add --scope user kinotch-guidelines -- py C:\path\to\.ai-guidelines\guidelines_mcp.py
claude mcp list
```

Add the required agent trigger above to user-level `~/.claude/CLAUDE.md` (Windows: `%USERPROFILE%\.claude\CLAUDE.md`). Claude Code automatically loads this user instruction file for all projects.

Official references:

- https://docs.anthropic.com/docs/claude-code/mcp
- https://docs.anthropic.com/docs/claude-code/memory

## Expected bootstrap flow

For `kinoko34077/<repo>`:

1. call `bootstrap_repository("kinoko34077/<repo>")`;
2. read returned Work Status / Repository State / Audit SHA / Active Work / Next Action;
3. follow returned Canonical Entry Points in the local checkout;
4. read active owning-repository Issue / Work Order / PR as required;
5. inspect task-relevant specs / Current State / code / tests;
6. record durable progress and verification in the owning Issue; update devflow Control only when its cross-repository summary changes.

If the MCP cannot find exactly one open `[REPO] <repo>` Control Issue, it fails instead of guessing managed state.

## M3 local-work read view (operator shadow; no authority transfer)

`get_repository_work_view("kinoko34077/<repo>")` is an optional read-only
consumer of the existing live M1 Repository Projection. It returns **all**
trusted open machine TASKs, including `AWAITING_REVIEW` and `BLOCKED`, rather
than treating M2's first 20 READY/IMPLEMENTING summaries as a complete task list.

The additive `observed_task_view` describes **read-only observation**.
For an AVAILABLE/CURRENT source: `COMPLETE_READ` means all open Issues are
classified, and `OBSERVED_PARTIAL` means only trusted known TASKs are shown
with `unresolved_open_issue_count` (legacy + unclassified + invalid + untrusted).
The full `task_records` list remains available in both cases; a partial list
must never be called all active work. On missing/stale sources the status is
`SOURCE_UNAVAILABLE` and counts are `null`, **not zero**.
`can_authorize_execution=false` in every case. The observation's
`can_replace_manual_active_work` is normally `false`; **only the already
admitted exact `colony-ai#3` Work View local-read cohort** can report `true`
while trusted Control, complete source and validated live/cache generation
agree. This is permission to prefer the owning Issue's **local TASK status for
this read consumer**, not M2 global authority, work assignment, runtime Claim,
Human/security bypass or fleet-wide M3.1. See the [admission and fallback
contract](REPOSITORY_PROJECTION_M3_MIGRATION.md) and [A–E operating model](REPOSITORY_PROJECTION_AE_OPERATING_MODEL.md).

### Parallel display / dual-read migration (A–E / #477)

`parallel_read` groups the *same* existing live manual Control fields and M1
machine TASK records into one read-only operator-friendly result. It is not
another persisted table or secondary classifier:

- `manual.active_work` and `manual.next_action` preserve the existing prose
  and cross-repository/Human semantics.
- `machine.tasks` lists all trusted open machine TASK URLs and work states on
  a current source, including review/blocked/open-DONE; it reports unresolved
  open Issue count. If source unavailable/noncurrent, `tasks=null` and
  unresolved count is `null`, **never empty or zero**.
- `link_crosscheck` compares *explicit same-repository Issue references* in
  manual `Active Work` (exact GitHub URLs and qualified `repo#123` or
  `owner/repo#123` shorthand) with current verified machine TASK URLs.
  `manual_refs_not_known_machine_tasks` and
  `known_machine_tasks_not_manually_referenced` are **navigation clues**,
  not automatically confirmed missing/extra work. The manual side may mention
  closed/history/parent Issues while the machine side may include TASKs absent
  from manual summary. Malformed partial URLs, cross-repository refs and
  unrelated prose are not used to fabricate matching tasks.
  A missing/noncurrent source yields `null` difference arrays, never a
  misleading zero or parity. This **does not prove semantic equivalence** and
  is **never a promotion gate**.

Every `parallel_read` result stays `DUAL_READ_OBSERVATION`, with
`can_authorize_execution=false`. For ordinary/non-admitted repositories,
`manual.authority=MANUAL_CONTROL_UNTIL_COHORT_ADMISSION` and
`can_replace_manual_active_work=false`. For the separately accepted, exact
`colony-ai#3` Work View local-read cohort (while all source/cache guards pass),
`manual.authority=MACHINE_LOCAL_TASK_READ_WITH_MANUAL_FALLBACK` and the
parallel **read-only local-status** flag may be `true`. This does not promote
Control's independent Human/security/cross-repository meaning or remove its
manual fallback, and never authorizes execution/Claim.
See [P0–P3 gradual plan](REPOSITORY_PROJECTION_AE_OPERATING_MODEL.md).

The response always includes a separately named `manual_control` fallback
(`active_work`, `next_action`, `canonical_entry_points`) from the verified
Control. The three Work View modes are:
- `MACHINE_LOCAL_TASK_READ_AUTHORITY`: **only** the accepted exact
  `colony-ai#3` local TASK read cohort, with complete/current original source,
  trusted Control and validated fresh source/cache parity. `task_records`
  owns local work-status read precedence, without requiring a second Control
  status update. Independent cross-repository/Human/security Control fields
  remain authoritative, and the legacy prose stays available for fallback.
- `MACHINE_COMPLETE_SHADOW`: live source AVAILABLE/CURRENT with no unresolved
  open Issue roles, but **no** local-read authority admission; manual fallback
  remains active even though the all-state list is complete.
- `MANUAL_CONTROL_FALLBACK`: source unavailable, stale, incomplete or otherwise
  not trusted for complete-list substitution. Explicit source errors and
  unresolved counts still apply; unknown is never an empty task queue.

Only the admitted Work View mode may set its top-level and
`observed_task_view`/`parallel_read` local-read
`can_replace_manual_active_work=true`; the M2 cache's global authority flag,
the scoped-task read, Agent Inbox and Workspace remain `false`. All
`can_authorize_execution` flags remain `false`. A changed original Issue
first invalidates the cached generation; the admitted local-read flag returns
to `false` until the **existing** producer's projection catches up. The view
does not create/publish work, assign or Claim tasks, or grant Human approval.

## Relationship to `.ai-guidelines`

The Guidelines MCP provides static shared coding/spec/UI/UX/usability policy. It must not mirror live Work Status, Audit SHA, Active Work, blockers or Sync Health.

The two MCPs are complementary:

```text
client instructions
  -> Devflow MCP       (live operational state)
  -> Guidelines MCP    (static shared policy)
  -> owning repository (technical canon + implementation)
```
