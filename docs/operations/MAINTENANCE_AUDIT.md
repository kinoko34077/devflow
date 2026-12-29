# Maintenance Audit Operations

## Authority

Stage-2 maintenance automation is governed by:

1. `AGENTS.md`;
2. the target open `[REPO] <repository>` Control;
3. the exact owning Issue/Work Order;
4. `docs/spec/DEVELOPMENT_RECONCILIATION.md` Section 10;
5. `devflow#215/#232` rollout state;
6. `devflow#209` for runnable supply publication;
7. execution-coordinator for runtime claim/lease/generation authority.

`devflow#249` is regression provenance/backstop only. It is not a runtime source of task truth.

## Modes

### Audit

`maintenance-audit.yml` mode `audit` is read-only.

The single-repository `maintenance_audit.py repository` command uses the accepted source-first selection of already-admitted candidates: when several exist, a sole trusted terminal source is reported even if manual `Active Work` names a different ongoing Issue. It never edits the Control. Missing or ambiguous candidate sources report `NEEDS_EVIDENCE` instead of falsely reporting `NO_ACTION`. The opt-in `--m3-read-parity` comparison deliberately retains its legacy manual owner basis. The read-only `portfolio` audit now checks original Issues when a trusted existing Control already has admitted candidates; a unique terminal A can be reported even if manual Active Work points to B. Candidate-free and unreadable legacy observations keep their previous behavior, and an ambiguous or incomplete admitted set is marked `NEEDS_EVIDENCE`. No new candidate discovery or write authority is introduced. The scheduled job continues to use the same CLI, schema and schedule; additional source GETs are restricted to admitted candidate-bearing Controls (maximum 16 candidates each).

It performs exact-source collection, deterministic audit classification, and optional deterministic triage. It may produce:

- `maintenance-audit-report.json`;
- GitHub Actions Job Summary output;
- an uploaded workflow artifact.

The audit job never edits Issues, Controls, README/Current State prose, claims, credentials, or repository settings.

### Triage

Triage consumes one maintenance audit report and maps it to the existing Development Reconciliation disposition plus one local execution decision. It never creates a second lifecycle and never manufactures an owning Issue.

Clean state, accepted future state, and active-producer yield do not create runnable work.

### Sync-check

The sole Stage-2 v1 mutation kind is:

`WITHDRAW_STALE_CONTROL_CANDIDATE`

A sync-check plan requires exact Control/owner identity, exact body-digest freshness, a terminal/non-runnable owner, the candidate still present, and no stronger producer/Human/security/reviewer/external gate.

The executor immediately re-reads exact Control and owner state before mutation, performs at most one expected-identity guarded Control-body write, re-reads after the write, and performs no stale retry loop.

Write execution is available only through an explicit manual CLI invocation:

`python scripts/maintenance_audit.py sync-check ... --apply`

Without `--candidate-owner`, sync-check now examines the **existing admitted Control candidate refs** (at most 16) and directly validates their original GitHub Issues. When multiple candidates are registered, it selects a terminal eligible candidate **only if exactly one exists** and every candidate source was readable and trusted. Missing/invalid sources, excess candidates or multiple eligible terminal tasks fail closed with no write; zero/one candidate retains the prior fallback. This makes an already-admitted stale candidate withdrawable **without manually rewriting `Active Work` or providing its number**. Only this manually initiated sync-check Consumer changes: the scheduler, read-only fleet audit, task admission, Claim, M3 global authority flag and unrelated Control/Human gates remain unchanged. `--apply` is still required for a write, and the executor rechecks the source and gates immediately before the one-candidate PATCH.

For an existing **exact Control candidate** when several candidates coexist, use `sync-check --repository owner/repo --control N --candidate-owner owner/repo#ISSUE` to inspect that candidate without changing manual `Active Work`. This is dry-run by default; `--apply` is a separate explicit action. The specified candidate must already belong to the trusted Control projection; it cannot introduce a task or bypass owner, freshness, reviewer/Human/security or external gates. Only the named terminal candidate may be withdrawn; unrelated candidates and cross-repository `Next Action` are preserved. This is a **scoped operator action**, not automatic multi-candidate discovery or an M3.1 authority switch.

The scheduled/read-only audit job never invokes this path.

### Existing-owner supply publication

Stage-2 v1 may publish only an already-existing owning Issue whose exact body/state independently satisfies the accepted candidate-source contract.

Publication reuses both existing Control projections:

- `DEVFLOW_EXECUTION_CANDIDATES_V1` for admission/freshness;
- `DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1` for scheduling metadata including `work_class`.

No new candidate schema, task database, or owner Issue is created.

The publisher records its execution-attempt identity outside the canonical candidate blocks so a later consumer can enforce 3C publication/consumption separation. A publisher must not consume a candidate it added or relaxed in the same execution attempt.

Manual publication is exposed as:

`python scripts/maintenance_audit.py publish-supply ... --apply`

and as the explicit `workflow_dispatch` mode `publish`. The workflow's default `GITHUB_TOKEN` remains read-only in both jobs; the publish operation receives write authority only from the preconfigured `MAINTENANCE_SUPPLY_TOKEN`. The audit job remains read-only.

A compact `devflow#209` transition comment is emitted only when the machine-readable supply set materially changes. Repeated identical publication is a no-op.

### First reviewed admission for an existing owner

The existing-owner publisher never infers a candidate from Issue prose,
repository status, or a local plan. A first admission has an explicit
independent bounded review receipt on devflow #209, tied to the existing
owner Issue and a unique trusted canonical Repository Control. This is
normal review of authorized work, not a new recurring Human approval gate
for an already authorized, safe owning TASK. Both supply projections must be genuinely
absent or valid exact identity/schema projections with empty arrays; any
partial, malformed, or nonempty existing projection is left untouched.

The receipt is an unedited trusted-owner GitHub comment whose first line
is `<!-- devflow-initial-supply-review:v1 -->`, followed by a single JSON
object. Fields are:

- `repository`, `control_ref`, `task_ref`, `owner_body_sha256`, `control_body_sha256`,
  `branch` and `head_sha`: exact live source identities, SHA-256 of canonical
  LF-normalized Issue bodies, current default branch and full HEAD;
  `control_manual_sha256` binds the nonprojection Control source, preserving
  headings/gates/provenance while excluding only the four known generated
  candidate, portfolio, repository-projection and human-portfolio blocks;
- `work_class`: `implementation`; `reviewed_scope`, `risk` (LOW/MEDIUM),
  `fee_boundary` (NO_ADDITIONAL_COST), `admission_basis` (MACHINE_TASK or
  LEGACY_REVIEWED), `owner_approval_ref` (null for MACHINE_TASK, separate
  trusted #209 source evidence URL for legacy), `owner_approval_body_sha256`
  (null for MACHINE_TASK, exact unedited source body digest for legacy;
  provenance only, not authorization inferred from prose), `reviewed_at` and
  `reviewer_attempt_id`;
- `scope_ready`, `dependency_ready`, `conflict_clear` must be true;
  `blocked`, `requires_user_confirmation`, `human_gate`,
  `reviewer_gate`, `external_wait`, `security_gate` must be false;
- `required_capabilities`, `required_environment` must be explicit nonempty
  validated tags; `conflict_keys` contains the canonical repository key
  `repo:owner/repository`. The independent reviewer must check the scope,
  current owner/PR/Session/dependencies, cost and safety boundary; an
  unknown field is not false. `source_evidence` includes the observed UTC
  time, canonical JSON digests of complete bounded owner comments/open PR
  sets (comments up to five fixed pages/500; PRs up to one page/100;
  any incomplete pagination means HOLD), plus exact public managed
  dependency Issue identities/body digests/states. The reviewer binds this
  evidence within five minutes and the publisher rechecks it; changes
  require new independent review, not a new blanket Human approval.
  Present but invalid or gated machine TASK
  metadata cannot be reinterpreted as legacy.

The protected publisher derives `review_ref` from the exact retrieved
receipt; it is not a caller-supplied authority. The receipt expires in
one hour and must be read again before the exact source recheck and
serialized writer. A local read-only preview may use the same review
object including the explicit `review_ref` URL:

`python scripts/maintenance_audit.py plan-initial-supply --review reviewed.json --attempt-id <publisher>`

This produces a non-authoritative draft; no Claim or publication.
For the existing owner-only, main-ref protected `publish` dispatch,
`initial_review_comment` supplies the exact #209 comment ID; leave it
empty to keep the pre-existing publisher unchanged. Ordinary sync-check,
Control supply and Control writer preserve direct-author trust. The initial
protected writer alone additionally accepts a unique canonically verified
bootstrap-derived Control (existing provenance chain and matched sections),
with the same exact live body check. Initial apply remains
explicitly denied until the canonical consumer validates the embedded
`initial_review_binding` at discovery and the Claim boundary. The binding
atomically accompanies its candidate and binds exact raw review comment
hash, task/body, branch/HEAD, fee/risk, expiry, publication ID, publisher
attempt and canonical admission/portfolio hashes. The paired portfolio
entry carries `initial_publication_id` equal to the binding's publication
ID, included in the portfolio hash. Either missing side or a mismatch
requires HOLD; old strict readers reject the unknown fields, and ordinary
republish/withdraw refuses either surviving origin. Removing both origins
would be a trusted Control source rewrite, not a supported retirement.
After independent consumer acceptance the same protected
environment/token/queue and native Control writer are used. No provider
launch or runtime ownership is granted by publication. Dynamic Claim,
conflict-key and lease checks belong to the existing Coordinator; before
implementation the separate consumer verifies current owner scope,
noncentral Sessions/PR/dependencies, HEAD and current safety boundaries,
obtains Claim+ACK and checks review freshness. Absence of an observed
Claim is not absence of an external/manual worker. If post-write
transition reporting is unavailable, treat the effect as unresolved and
reconcile rather than replaying the publication.

### First-publication retirement

A verified initial-origin singleton may be retired without re-admitting
its owner task: expiry, current owner-body/HEAD changes and current manual
Control edits are not reasons to retain an obsolete publication. The
original unedited trusted receipt and exact original publisher transition
on #209 are mandatory; missing, partial, edited or inconsistent proof is
reconciliation HOLD, not a new publication or a re-send. Reconstruct the
historical pair with the same existing candidate builder, match both hashes,
publication ID and attempt identities, and remove both entries together
as explicit empty arrays. Non-target bytes remain unchanged. Ordinary
withdrawal/republish continues rejecting initial origin. Re-read the
canonical Control, compare the exact expected current body, and confirm
the complete post-write body before recording one retirement transition.
An unavailable post-write transition is reconciliation HOLD; never replay
on the basis of an uncertain report.

The isolated adapter requires the existing typed, persisted Coordinator
state read via anonymous native GET; no maintenance writer token is sent
to the public runtime-state reader. Unavailable, malformed/unknown or
related active/expired-unswept Claim blocks retirement. An observed empty
state and the existing serialized writer's GET/body check/PATCH are not
an atomic lock across systems. For publication-only retirement distinguish
that limitation from future live Claim/lease/fencing acceptance; the
initial consumer execution guard and auto exclusions remain in force.
The workflow/CLI route and pinned Coordinator reader are connected by the
reviewed lifecycle routing described below. Real adoption must verify the actual protected writer principal,
exact merged EC package/read path and any actual concurrent execution
boundary before enabling, without new credentials or permissions.

### First-publication effect journal

Both initial publication and retirement require a complete bounded #209
history (up to five pages/500 comments; partial/ambiguous history HOLD)
and a unique immutable owner intent before any effect. The intent binds
action, task/Control, publication/binding hashes, review reference,
publisher/operation attempt and exact UTF-8 raw before/after body digests.
It is posted once through the existing transition writer, read back
uniquely, and rechecked after fresh source and (for retirement) persisted
runtime observations. The publication draft timestamp is pinned across
this short round trip, but real review expiry is rechecked. After the last
native GET and exact intent/raw preflight, another current UTC check
rejects publication at review expiry, plan expiry or the short window
boundary, before PATCH; an expired historical retirement has no such
publication clock. One native body update still requires the exact raw-before digest as well as the
existing canonical digest and protected actor/Control checks.

The existing publisher and retirement transition schemas are unchanged
and matched to their unique intent; a missing, edited, duplicate or
unmatched terminal remains HOLD even if the pair is now empty. A completed
published intent requires its matching retirement terminal before another
initial publication. Report/response uncertainty never causes a replay.
For reconciliation, exact before is **not proof** of no effect; an exact
after body plus verified Control identity and immutable intent is
read-only evidence for the existing owner to reconcile. Raw drift or
unknown identity is HOLD. No automated ABORT or replay is exposed; explicit
owner-selected terminal reconciliation is described below. Existing history is not an append-only log against complete
privileged deletion or replacement of all markers, so do not claim that
stronger guarantee. Existing trusted writers, approved owner governance
and protection boundaries remain necessary.

The journal acceptance flag is required by the protected lifecycle route.
Final owner reconciliation, current trusted
writer principal, complete history admission, and protected preflight
remain acceptance conditions. Ordinary supply remains unchanged.

## Standing maintenance as broad-work fallback

Standing maintenance is predefined recurring supply backed by the repository Catalog and the standing `[MAINTENANCE] Audit Ledger`. It is not generated from idle state.

The outer broad-work order is:

```text
recoverable work
-> normal runnable work
-> predefined maintenance
-> alternate/deeper maintenance
-> portfolio maintenance
-> true NO_ELIGIBLE_WORK
```

The existing bootstrap-v1 classifier remains unchanged. Maintenance fallback runs only after ordinary `NO_ELIGIBLE_WORK`; it does not replace `NEEDS_HUMAN`, `WAIT_EXTERNAL`, or `NEEDS_EVIDENCE`.

A **repository-scoped** request remains repository-scoped and **must not** silently widen to portfolio scope. Cross-repository/portfolio maintenance is considered only when the request itself is global/portfolio-scoped.

Decision 3C applies to Catalog-backed supply exactly as it does to other publication. attempt A may select and publish, but must stop after publication. attempt B uses a new `execution_attempt_id` and fresh evidence; attempt A must be omitted as `PUBLISHED_BY_THIS_ATTEMPT`.

A final true `NO_ELIGIBLE_WORK` requires **maintenance exhaustion**: no due/overdue predefined slot, useful unexecuted Lens/Depth, eligible alternate repository within scope, portfolio slot where applicable, or security/external-freshness reason is expected to produce materially new evidence.

### PILOT rollback and re-enable

The rollout gate is reversible and belongs to maintenance eligibility, not to the normal bootstrap classifier.

For a participating repository:

1. changing Catalog `rollout` from `PILOT` to `DISABLED` makes standing maintenance ineligible as `NO_ELIGIBLE_WORK / MAINTENANCE_DISABLED`;
2. any published maintenance candidate is withdrawn through the accepted bounded withdrawal/completion path;
3. the Catalog definition and trusted Ledger/run history are retained rather than deleted or rewritten;
4. normal runnable/recovery bootstrap semantics remain unchanged because maintenance is an outer fallback after the existing bootstrap result;
5. restoring `rollout: PILOT` reuses the retained history and permits a fresh read-only selection under the same deterministic selector rules.

Task 11 controlled regression `test_rollout_disable_reenable_preserves_history_and_restores_selection` exercises the DISABLED -> PILOT round trip against the accepted collector/selector implementation. Existing supply-withdrawal and chat-fallback contract tests independently verify that rollback removes only the maintenance Ledger candidate and does not add a maintenance-specific bootstrap disposition.

### Manual catalog run completion

The accepted `complete-maintenance` CLI is exposed by the explicit
`maintenance-audit.yml` **workflow_dispatch** mode `maintenance-complete`.
It is not scheduled and does not claim, perform, or republish maintenance work.
The action reuses the existing `MAINTENANCE_SUPPLY_TOKEN`, the publisher's
per-repository concurrency group, and the script's exact Ledger/Control
read-before-write/readback checks; the default Actions token stays read-only.

Supply `repository`, `control`, `run_id`, `lens`, `result`, `attempt_id`,
and an `evidence_ref` pointing to a trusted Issue comment on that repository.
Supply a dedicated `findings_summary` field (required when `result=FINDINGS`,
maximum 512 characters). It must be one line and must not contain `@` or `#`
to avoid issuing unintended GitHub mentions or issue references. The `owner`
input retains its existing-owner reference meaning for other modes. GitHub
allows up to 25 `workflow_dispatch` inputs, so no field overloading is needed.
The completion job also requires a default-branch dispatch as a defense in
depth; this is not a substitute for restricting secret access through an
approved GitHub Environment and deployment-branch policy.

Before dispatch, verify the claim has already been released and the named
run was actually audited under a separate 3C consumer attempt. Do not use
completion to skip claim/release or invent audit evidence.
The action fails closed on malformed inputs and uploads a typed
`maintenance-completion-result` artifact. After SUCCESS, confirm
`applied=true`, `reconciliation_required=false`, a trusted canonical
`devflow-maintenance-run:v1` history comment, cleared Ledger Active Run,
an empty Control candidate/portfolio for the completed run and no
coordinator claim. On partial failure, retain the evidence, reconcile the
exact persisted state and **do not blindly replay** the mutation.

## Maintenance supply credential — protected Environment (devflow#428)

The three manual, effectful `maintenance-audit.yml` jobs (`publish`,
`catalog-maintenance-publish`, including withdraw, and
`catalog-maintenance-complete`) reference the pre-created GitHub Environment
`maintenance-supply` with `deployment: false`. Their `if:` conditions
additionally require `github.ref == 'refs/heads/main'` as defense in depth.
No scheduled/read-only job receives this Environment or supply credential.
This is not a deploy; no GitHub Deployment object is needed.

GitHub Environment settings, not checked-in workflow YAML, own the actual
secret-use boundary. The accepted configuration is
`deployment_branch_policy={protected_branches:false, custom_branch_policies:true}`
and exactly one deployment branch policy `type=branch,name=main` (no tags,
wildcards or other branch allowances). Read the live GitHub API policy before
and after any migration; a missing or newly auto-created Environment with no
rules is **not** a secure fallback. An operational run should be refused if
the live policy differs, the secret scope is unresolved, or the consumer
workflow ref has not been verified.

### Approved cutover / credential source and recovery

A job pointing to an Environment does **not** remove or isolate an existing
same-named **repository-level** Secret. The repository Secret remains
available to any other otherwise eligible workflow until explicitly retired.
GitHub cannot disclose previously stored Secret plaintext, so do not
attempt to export, relay, print or recover it from GitHub Actions.

Perform a bounded approved migration in this order:

1. Verify the Environment exists, has **exactly** the single `main` branch
   policy, no unauthorized reviewers/bypass rule, and no other workflows
   depend on the repository `MAINTENANCE_SUPPLY_TOKEN`.
2. Verify current workflow PR-head Required CI and its **independent
   security review**, then safely source an existing **appropriately scoped**
   credential via the original credential owner/password manager or the
   approved credential issuance process. **Do not substitute the GitHub CLI's
   broader login token**, and never paste any Secret into Issue/PR/chat/log.
3. Enter the credential into the `maintenance-supply` **Environment
   Secret** named `MAINTENANCE_SUPPLY_TOKEN` via GitHub Settings or
   `gh secret set --env maintenance-supply MAINTENANCE_SUPPLY_TOKEN`
   on the owner's private interactive terminal. Verify only the name and
   timestamp through `gh secret list --env maintenance-supply`.
4. With rollback and owner/operator readiness confirmed, merge the
   reviewed main-only Environment workflow changes. Confirm post-main
   Required checks and safe **non-credential-bearing** branch-negative
   tests. Do not execute real publish/withdraw/complete simply as a smoke
   test, or infer token permissions from Secret metadata alone.
5. Promptly remove the old **repository-level**
   `MAINTENANCE_SUPPLY_TOKEN` using approved owner-controlled actions
   once the Environment credential and consumer path are independently
   verified. Read back repository and Environment Secret inventories. If
   absence of original token material prevents secure provisioning or
   recovery, mark `WAIT / HUMAN CREDENTIAL INPUT` and **do not delete**
   the original or claim isolation complete.
6. If blocked after the reviewed workflow is merged, restore the prior
   workflow revision via a guarded revert PR **before** deleting any
   remaining working credential. Environment settings/Secrets are
   independent GitHub settings and must be explicitly inspected in
   recovery; a code revert does not reverse their state. Never roll back
   by putting a write-capable Secret into an unprotected scope.

The branch policy is the security boundary; a mutable per-job
`github.ref` conditional alone is **not**. Environment deployment
approvals are separately optional for this single-operator manual workflow,
while the security-sensitive workflow/settings migration still requires a
different reviewer and proper provenance. The underlying supply/claim
semantics, data schemas and third PILOT acceptance are unchanged.

### Owner-approved read-only credential validation (devflow#463)

The explicit `workflow_dispatch` mode `supply-credential-check` is a bounded
main-only Environment job intended for post-rotation credential validation.
It references the existing `maintenance-supply` Environment and reads its
`MAINTENANCE_SUPPLY_TOKEN`, but makes only a fixed HTTPS **GET**
`https://api.github.com/user`. It requires an authenticated identity of
`kinoko34077` and prints only deterministic PASS/FAIL labels or numeric
HTTP error status, never response bodies, token text, request headers or
credential scopes. Do not set `ACTIONS_STEP_DEBUG` or equivalent verbose
wire logging for a credential-bearing run.

This probe **proves only that GitHub accepted the actual Environment Secret
as an authenticated token for `GET /user` at test time**. It does not prove
token `Issues:write`, cross-repository access or future expiry. Audit the
fine-grained PAT's repository selection, permissions and expiration
independently in the owner's GitHub token settings; avoid posting values or
identifying credentials in public logs/Issues. There is no authorized
automated publish/withdraw/complete exercise just to verify permissions.

A non-`main` `supply-credential-check` dispatch must **SKIP** the credential
job; GitHub's protected Environment branch policy is the actual barrier.
Neither this additional read-only mode nor successful `GET /user`
changes publication eligibility, third-PILOT limits, 3C producer/consumer
separation, runtime claim authority or credential permissions.

## Credentials

Credential creation, rotation, storage, permission changes, and GitHub App/PAT setup are Human/security-gated.

The implementation may consume already-approved secrets:

- `MAINTENANCE_AUDIT_TOKEN` for cross-repository read-only portfolio audit;
- `MAINTENANCE_SYNC_TOKEN` for explicit manual sync-check apply;
- `MAINTENANCE_SUPPLY_TOKEN` for explicit manual supply publication, withdrawal, and trusted catalog-run completion; this is not a scheduler/automatic completion credential.

Absence of a required credential is a blocker. The automation must not create, broaden, or replace credentials.

## Failure and recovery

Required-source failure, ambiguity, identity mismatch, or stale freshness returns to `NEEDS_EVIDENCE`; it is never reported as clean.

If a stronger gate appears after planning, mutation is skipped and the corresponding existing disposition is preserved.

If a write is not confirmed by immediate exact readback, the operation stops. No automatic retry loop reuses the stale plan.

## Scheduled path

The accepted Stage-2 schedule runs once daily at `30 13 * * *` UTC (22:30 JST) and is read-only audit/triage only. The audit job uses one repository-scoped `maintenance-audit-${{ github.repository }}` concurrency group with `cancel-in-progress: false`.

It does not:

- invoke `sync-check --apply`;
- invoke `publish-supply --apply`;
- create Issues;
- merge PRs;
- rewrite semantic prose;
- create claims;
- alter credentials or permissions.

Any later automatic publisher or mutation path requires a separately accepted bounded contract change.

### Initial publication lifecycle routing (separate producer and execution acceptance)

The existing protected owner/main-only `publish` job is the sole effect route.
No review/transition/reconcile IDs selects ordinary existing-owner supply
unchanged. Review alone selects initial publication, review plus exact original
publication transition selects initial retirement; transition without review is
rejected. An exact `initial_reconcile_operation_id` is exclusive with review and
transition; supply the original operation attempt ID and the exact target.
The protected environment, actor checks, permissions and native writer queue
are unchanged. The public EC runtime reader is checked out only for retirement
or possible retirement reconciliation from exact merged SHA
`f7b9f9786c5d3591213976019603187c49de5f90` without persisted credentials; its
HEAD is verified before adding its src to PYTHONPATH. The existing state read
is anonymous; no new token, dependency install or permissions are required.

Without `--apply`, `publish-supply` retirement uses the GET-only plan and
reconciliation observes the public history/Control using an anonymous read
transport. An after-match is reconciliation evidence only. Before-match,
raw drift, malformed/incomplete history, and unknown trust remain HOLD.
An explicitly selected protected reconciliation operation may eventually
write the existing terminal marker once, solely after trusted exact after-body
and complete immutable pending intent are re-read (and related runtime Claim
absence is checked for retirement). It never PATCHes Control. A verified
existing terminal returns without POST; report or readback uncertainty is
HOLD, with no automatic retry. The existing writer/owner trust and retention
boundary remains: this is not a proof of append-only comments nor an atomic
fence against external direct writers.

All three producer acceptance flags are required at the protected entry,
internal publication and initial writer boundary: valid initial publication
must have a safe retirement route and journal recovery. A partial rollback
to any False rejects new initial publication before effect. Exact EC and
journal integration/CI/review, verified protected environment/token/actor/
retention and serialized writer, and independent operational acceptance
remain prerequisites for real dispatch. The separate EC initial execution
and auto guards remain deny; no worker or Claim is authorized here.
The reviewed activation candidate pins all three producer flags True,
with each False case independently tested. No live dispatch is represented
by these source changes.
