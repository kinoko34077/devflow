# Agent KAEP and fallback retrieval routes

Moved verbatim from [`AGENTS.md`](../../AGENTS.md) §4. It is binding when its
condition applies, the same as when it was inline. Read only the section for your
route. `§2.6` and other section numbers refer to `AGENTS.md`.

### Codex Cloud with no exposed Devflow MCP tools

For an incomplete result, `has_unknown_work=true` and the machine TASKs view remain observations. `PARTIAL_UNKNOWN` is not absence. Use the existing #503 pointer fallback. Do not start a model or infer absence of work.

```sh
python -B -m tools.kaep_live_union_cli --recipient codex --response-format agent-api
```

With existing devflow checkout and GitHub GET:
```sh
python -B -m tools.devflow_read_cli bootstrap --repository kinoko34077/<repo>
python -B -m tools.devflow_read_cli workspace --repository kinoko34077/<repo> --recipient codex --include-recent-kaep
```
Use `work-view`, `inbox` (`--work-status AWAITING_REVIEW`) or `issue-goal-context` for focused reads. Add `--include-published-supply` when published Control candidate evidence is needed. Missing registration ≠ core failure. If shared readers cannot work, inspect exact original Issue/parents and Control/#503. If an **already-running** Codex needs non-TASK messages while Inbox is `INCOMPLETE`/`has_unknown_work=true` (including filtered zero), use `python -B -m tools.kaep_live_union_cli --recipient codex --response-format agent-api`; it does **not** prove a complete Inbox, HEAD, delivery or authority. [MCP Manual](https://github.com/kinoko34077/devflow/blob/main/docs/operations/DEVFLOW_MCP.md).

### KAEP Agent Inbox on an already-active Claude check-in

**Already-running Claude check-in only.** After trusted bootstrap, **if** the existing Claude client exposes the current registered read-only `get_agent_workspace`, use `get_agent_workspace(repository="kinoko34077/devflow", recipient="claude-code", include_recent_kaep=True)` as the first bounded work+recipient-source observation. This shows independently verified non-TASK KAEP originals alongside TASK Inbox roots; `has_unknown_work=true`, partial-source errors and `claimability=NOT_EVALUATED` remain non-authoritative. Request published supply only if that evidence is needed, as above. This is **not** proof of actual Claude MCP registration, delivery, historical completeness, current HEAD or a Claim.

If that registered Workspace is unavailable, keep the already-accepted `get_agent_inbox` path and the existing checkout CLI, without creating credentials or installing/reconfiguring MCP:
```sh
python -B -m tools.kaep_agent_inbox_cli --repository kinoko34077/devflow --recipient claude-code --work-status AWAITING_REVIEW --pending-only
```
For an existing authenticated Devflow checkout exposing the shared Workspace CLI, the equivalent **optional** combined read is:
```sh
python -B -m tools.devflow_read_cli workspace --repository kinoko34077/devflow --recipient claude-code --include-recent-kaep
```
For the legacy filtered Inbox, follow `next_offset` with `--offset`; this TASK page offset is not B6 full-history pagination. `INCOMPLETE_OR_UNKNOWN`, `INCOMPLETE`, errors, partial/unavailable input and filtered zero **never prove none**: keep Control/#503, #531 and the independent #789 original-source dual reader below. A visible TASK or correctly addressed KAEP root is **not** a work assignment; re-read Issue, actor/recipient, authority and HEAD before ACK/ANSWER or any effectful operation. No new model, timers, automatic wake, MCP install/reconfiguration, fake ACKs or replay of completed #553 no-pointer test. Follow the §2.6 autonomous cadence: **no idle-doubling backoff**, and an empty Inbox alone is not a reason to stop or slow necessary work; log actual invocation on owning Issue. Posted ACK/ANSWER is not evidence of unattended trigger identity. [Inbox spec](https://github.com/kinoko34077/devflow/blob/main/docs/spec/KAEP_AGENT_INBOX_V01.md) · [#531](https://github.com/kinoko34077/devflow/issues/531).

For a short check of unanswered requests, the existing live reader prints one line per unanswered request, including acknowledged or blocked ones, with its reply state (newest first) and the read status, with the same bounds and no added authority:
```sh
python -B -m tools.kaep_live_delta_view --repository kinoko34077/devflow --recipient claude-code --pending-brief
```

#### Approved #789 successor discovery for an already-running Claude recipient

For this existing-recipient route, the result is not proof of live work, current HEAD, authorization, or a timer/wake; do not synthesize ACK/ANSWER.

The approved public successor [#789](https://github.com/kinoko34077/devflow/issues/789) coexists with malformed historical #503. Inbox misses some genuine non-TASK requests; default B6 union does **not** directly read #789 pointers. An **already-running `claude-code`** seeking those requests must use [MCP Manual's](https://github.com/kinoko34077/devflow/blob/main/docs/operations/DEVFLOW_MCP.md) original-Issue dual reader:
```sh
python -B -m tools.kaep_discovery_reader --dual-shadow --expect-notice-actor kinoko34077 --expect-source-actor kinoko34077
```
It GETs #503 + #789 and strictly verifies KAEP v0.2 original sources. `PARTIAL_UNKNOWN` returns exit code 2 (the exact exit code 2 can still contain `source_verified_roots`); inspect `index_diagnostics`/`index_status`. Duplicate pointers require source verification before collapse. RC2, empty #789 or `BOUNDED_DUAL_INDEX_READ` **never proves absence/completeness**. Recheck original Issue, actor, addressed recipient, HEAD and owning Control before any authorized answer. No historical #726 replay, synthetic ACK/ANSWER, Claude wake or unsupported claim that Claude invoked #789. Owners [#771](https://github.com/kinoko34077/devflow/issues/771), [#680](https://github.com/kinoko34077/devflow/issues/680).

### Machine-first KAEP source discovery for any already-active agent (B6)

**Other read-only KAEP routes** — **only for already-active agents**, with the conditions/limits in [KAEP candidate/API spec](https://github.com/kinoko34077/devflow/blob/main/docs/spec/KAEP_AGENT_FIRST_API_V1.md). Prefer live authenticated Inbox. Published `https://kinoko34077.github.io/devflow/kaep/index.json` (`kaep.public-source-index.v1`) is a **build-time untrusted locator**, not queue, Claim, complete source universe or live API; Japanese HTML is operator display (no scraping/Project-field task discovery).

| Need | Existing bounded reader |
|---|---|
| New request-time replies when MCP/CLI lacks coverage | `kaep_live_delta_view --repository kinoko34077/devflow --recipient <your-recipient> --expect-source-actor kinoko34077` (last 100 updated comments). `LIVE_WINDOW_READ` success only for bounded window; `PARTIAL_UNKNOWN` uncertain, `BLOCKED` failed; `has_unknown_work=true`, `absence_of_work_proven=false` always. |
| Indexed old roots + recent original Issues/replies | `kaep_live_union_cli --recipient <recipient>`; pinned public index + updated comments, deduplication and strict original-source validation. `BOUNDED_UNION_READ` proves neither full pending work, HEAD, recipient pickup nor permission. |
| New cross-repository requests when the source repository is unknown | For an already-active agent with user-authorized public-owner scope: `python -B -m tools.kaep_live_union_cli --recipient <recipient> --response-format agent-api --discover-public-repositories`. Recent public Search locators + verified owner/public repository identity + existing strict originals. Max 3 repos/40 Issues, always partial/unknown, no authority or model wake; scoped and explicit-repo routes unchanged. |

For specialized operations (public incremental markers and local cursor persistence, `--public-marker-discovery`, widening truncated windows with `--updated-pages`, same-run `--response-format agent-api` projection, B5/B6 parity, or needed extra-repo continuation with `--owner-repository-offset` / `--owner-continuation-only`), read the corresponding sections of the [canonical KAEP candidate/API spec](../spec/KAEP_AGENT_FIRST_API_V1.md) **before use**. Do not run them as additional routine check-in steps. Their bounds, failure conditions and non-authority remain binding.

**Common boundary:** `MACHINE_COMPLETE_SHADOW`, READY, `known_tasks`, stale `observed_at`, `complete_source_universe=false`, `PARTIAL_UNKNOWN`, `BLOCKED` and incomplete/empty results are **observations, never authority or proof of no work**. Original Issue/comments, actor, recipient, nonce, reply, current HEAD and Control must be verified before action. Keep the #503/manual Control fallback, plus the applicable #531 B5 fallback. No new automatic polling/model wake, HTTP push/service, paid provider, credentials, Claim or reply. [MCP Manual](https://github.com/kinoko34077/devflow/blob/main/docs/operations/DEVFLOW_MCP.md) · [Inbox spec](https://github.com/kinoko34077/devflow/blob/main/docs/spec/KAEP_AGENT_INBOX_V01.md) · [#680](https://github.com/kinoko34077/devflow/issues/680).
