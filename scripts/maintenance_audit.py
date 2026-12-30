#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import devflow_mcp_core, initial_supply_journal as journal  # noqa: E402
from tools.maintenance_audit import (  # noqa: E402
    AuditContractError,
    classify_repository,
)
from tools.github_issue_trust import is_trusted_issue_author  # noqa: E402
from tools.maintenance_triage import triage  # noqa: E402
from tools.operation_issue_metadata_preflight import (  # noqa: E402
    MetadataPreflightRejected,
    snapshot_issue,
)
from tools.maintenance_sync_check import (  # noqa: E402
    SyncCheckContractError,
    build_sync_check_plan,
    canonical_body_sha256,
    execute_sync_check,
)
from tools.maintenance_supply import (  # noqa: E402
    MaintenanceSupplyError,
    build_catalog_maintenance_candidate,
    build_existing_owner_candidate,
    extract_existing_admission,
    prepare_initial_owner_supply,
    prepare_initial_owner_retirement,
    reconcile_catalog_maintenance_projection_body,
    reconcile_control_projection_body,
)
from tools.maintenance_github import (  # noqa: E402
    CANDIDATE_BEGIN,
    CANDIDATE_END,
    DEVFLOW_REPOSITORY,
    GitHubReadError,
    GitHubReadTransport,
    LEDGER_SOURCE_UNAVAILABLE,
    collect_maintenance_selection,
    collect_maintenance_portfolio_selection,
    collect_maintenance_history,
    find_maintenance_ledger,
    collect_portfolio,
    collect_repository,
    discover_controls,
)
from tools.maintenance_completion_v2 import prepare_v2_completion  # noqa: E402
from tools.maintenance_ledger import (  # noqa: E402
    ActiveRun,
    complete_run,
    extract_active_run,
    ledger_work_status,
    render_run_comment,
    replace_active_run,
)


PORTFOLIO_SCHEMA = "maintenance-audit-portfolio.v1"
ERROR_SCHEMA = "maintenance-audit-error.v1"
# Initial publication lifecycle acceptance; the separate EC execution gate remains false.
INITIAL_SUPPLY_CONSUMER_ACCEPTED = True
# Protected retirement and effect-journal acceptance, required also for publication.
INITIAL_SUPPLY_RETIREMENT_ACCEPTED = True
INITIAL_SUPPLY_JOURNAL_ACCEPTED = True


def _utc_now() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _token_from_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise GitHubReadError(
            "required GitHub token environment variable is missing: "
            + name
        )
    return value


def _write(value: object, output: str | None) -> None:
    text_value = (
        json.dumps(
            value,
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        + "\n"
    )
    if output:
        Path(output).write_text(text_value, encoding="utf-8")
    else:
        sys.stdout.write(text_value)


def _source_failure_report(
    observation: dict[str, object],
) -> dict[str, object]:
    material = {
        "repository": observation.get("repository"),
        "control_ref": observation.get("control_ref"),
        "source_status": observation.get("source_status"),
    }
    report_id = (
        "sha256:"
        + hashlib.sha256(
            _canonical_json(material).encode("utf-8")
        ).hexdigest()
    )
    return {
        "schema_version": "maintenance-audit-report.v1",
        "report_id": report_id,
        "repository": observation.get("repository"),
        "control_ref": observation.get("control_ref"),
        "observed_at": observation.get("observed_at"),
        "disposition": "NEEDS_EVIDENCE",
        "reason_codes": ["REQUIRED_SOURCE_UNAVAILABLE"],
        "finding_classes": [
            "SOURCE_UNAVAILABLE_OR_AMBIGUOUS"
        ],
        "owner_class": "UNKNOWN",
        "evidence_refs": list(
            observation.get("evidence_refs") or []
        ),
        "recheck_trigger": "SOURCE_RECOVERED",
    }


def _classify_observation(
    observation: dict[str, object],
) -> dict[str, object]:
    required = {"control_count", "control", "owner"}
    if not required.issubset(observation):
        return _source_failure_report(observation)
    return classify_repository(observation)


def _repository(args: argparse.Namespace) -> int:
    token = _token_from_env(args.token_env)
    # The accepted source-first observer uses the existing read-only
    # get_control method; no PATCH is reachable from this audit command.
    transport = _SyncCheckGitHubTransport(token)
    observed_at = args.observed_at or _utc_now()
    control_ref = f"{DEVFLOW_REPOSITORY}#{args.control}"
    # Opt-in M3 read-only Consumer: use exactly the existing Work View
    # classifier and live source. Never change the operational Maintenance
    # classifier, owner selector, Claim/offer or any GitHub state.
    m3_view = None
    if args.m3_read_parity:
        try:
            service = devflow_mcp_core.DevflowService(
                devflow_mcp_core.GitHubReader(token=token),
            )
            m3_view = service.get_repository_work_view(args.repository)
        except Exception:
            # This GET-only advisory read may fail on malformed responses or
            # transport/parser errors. Keep the normal Maintenance report
            # available; never use this optional read for action authority.
            m3_view = None
    if args.m3_read_parity:
        # This optional diagnostic intentionally compares the *legacy*
        # manual Control owner against the M3 Work View; changing its owner
        # source would invalidate the parity being measured.
        observation = collect_repository(
            transport, args.repository, control_ref, observed_at,
            m3_work_view=m3_view,
        )
    else:
        # Normal read-only repository audit now agrees with the accepted
        # operator sync-check selection on original admitted Issues.
        observation = _sync_check_source_first_observation(
            transport, args.repository, control_ref, observed_at,
        )
    shadow = observation.pop("m3_shadow", None)
    report = _classify_observation(observation)
    if args.m3_read_parity:
        if not isinstance(shadow, dict):
            shadow = {
                "status": "MANUAL_CONTROL_FALLBACK",
                "reason": (
                    "MACHINE_SOURCE_UNAVAILABLE"
                    if m3_view is None
                    else "CONTROL_OR_OWNER_NOT_VERIFIED"
                ),
                "can_replace_manual_active_work": False,
            }
        report["m3_read_parity"] = {
            **shadow,
            "use_level": "READ_ONLY_DIAGNOSTIC",
            "can_authorize_execution": False,
        }
    _write(report, args.output)
    return 0


def _portfolio(args: argparse.Namespace) -> int:
    token = _token_from_env(args.token_env)
    transport = _SyncCheckGitHubTransport(token)
    observed_at = args.observed_at or _utc_now()
    controls = discover_controls(transport)
    observations = collect_portfolio(
        transport,
        controls,
        observed_at,
    )
    # Existing default portfolio observations use the manual Active Work
    # owner. Only already-admitted, trusted candidate-bearing Controls need
    # the source-first rescan: do not add an extra GET for all ordinary
    # Controls or expand work discovery to unregistered local Issues.
    # This command is read-only; it never reaches the sync-check executor.
    for index, observation in enumerate(observations):
        control = observation.get("control")
        if (
            observation.get("source_status") != "OK"
            or not isinstance(control, dict)
            or control.get("candidate_present") is not True
        ):
            continue
        repository = observation.get("repository")
        control_ref = control.get("ref")
        if not isinstance(repository, str) or not isinstance(control_ref, str):
            continue
        observations[index] = _sync_check_source_first_observation(
            transport, repository, control_ref, observed_at,
        )
    reports = [
        _classify_observation(observation)
        for observation in observations
    ]
    payload = {
        "schema_version": PORTFOLIO_SCHEMA,
        "observed_at": observed_at,
        "repository_count": len(reports),
        "reports": reports,
    }
    if args.triage:
        payload["triage"] = [
            asdict(triage(report))
            for report in reports
        ]
    _write(payload, args.output)
    return 0


def _select_maintenance(args: argparse.Namespace) -> int:
    token = _token_from_env(args.token_env)
    transport = GitHubReadTransport(token)
    observed_at = args.observed_at or _utc_now()
    result = collect_maintenance_selection(
        transport,
        args.repository,
        f"{DEVFLOW_REPOSITORY}#{args.control}",
        observed_at,
    )
    _write(result, args.output)
    return 0


def _select_maintenance_portfolio(args: argparse.Namespace) -> int:
    token = _token_from_env(args.token_env)
    transport = GitHubReadTransport(token)
    observed_at = args.observed_at or _utc_now()
    controls = discover_controls(transport)
    result = collect_maintenance_portfolio_selection(
        transport,
        controls,
        observed_at,
        previous_repository=args.previous_repository,
    )
    _write(result, args.output)
    return 0



def _split_issue_ref(value: str) -> tuple[str, int]:
    if "#" not in value:
        raise SyncCheckContractError("Issue reference is malformed")
    repository, number = value.rsplit("#", 1)
    if (
        "/" not in repository
        or not number.isdigit()
        or int(number) < 1
    ):
        raise SyncCheckContractError("Issue reference is malformed")
    return repository, int(number)


def _sections(body: str) -> dict[str, str]:
    result: dict[str, list[str]] = {}
    current: str | None = None
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    for line in normalized.split("\n"):
        if line.startswith("## "):
            current = line[3:].strip()
            result.setdefault(current, [])
        elif current is not None:
            result[current].append(line)
    return {
        key: "\n".join(lines).strip()
        for key, lines in result.items()
    }


def _scalar_section(sections: dict[str, str], name: str) -> str | None:
    value = sections.get(name)
    if value is None:
        return None
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    text = lines[0]
    if len(text) >= 2 and text[0] == text[-1] == "`":
        text = text[1:-1].strip()
    return text or None


def _candidate_snapshot_from_body(
    body: str,
) -> tuple[list[str], bool, bool]:
    begin = "<!-- DEVFLOW_EXECUTION_CANDIDATES_V1_BEGIN -->"
    end = "<!-- DEVFLOW_EXECUTION_CANDIDATES_V1_END -->"
    if body.count(begin) != 1 or body.count(end) != 1:
        raise SyncCheckContractError(
            "Control candidate projection block is missing or ambiguous"
        )
    start = body.index(begin) + len(begin)
    stop = body.index(end)
    if stop <= start:
        raise SyncCheckContractError(
            "Control candidate projection markers are out of order"
        )
    try:
        value = json.loads(body[start:stop].strip())
    except json.JSONDecodeError as exc:
        raise SyncCheckContractError(
            "Control candidate projection is invalid JSON"
        ) from exc
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or not isinstance(value.get("candidates"), list)
    ):
        raise SyncCheckContractError(
            "Control candidate projection schema is invalid"
        )
    tasks: list[str] = []
    human_gate = False
    external_wait = False
    for item in value["candidates"]:
        if not isinstance(item, dict) or not isinstance(item.get("task"), str):
            raise SyncCheckContractError(
                "Control candidate projection entry is invalid"
            )
        blocked = item.get("blocked")
        requires_confirmation = item.get("requires_user_confirmation")
        if not isinstance(blocked, bool) or not isinstance(
            requires_confirmation,
            bool,
        ):
            raise SyncCheckContractError(
                "candidate blocked/confirmation gates must be boolean"
            )
        tasks.append(item["task"])
        external_wait = external_wait or blocked
        human_gate = human_gate or requires_confirmation
    if len(set(tasks)) != len(tasks):
        raise SyncCheckContractError(
            "Control candidate projection contains duplicate task refs"
        )
    return tasks, human_gate, external_wait


def _candidate_tasks_from_body(body: str) -> list[str]:
    tasks, _human_gate, _external_wait = _candidate_snapshot_from_body(body)
    return tasks


def _control_source_trusted(transport, issue, repository, number):
    # Preserve the direct-author path; only a Control-specific call can use
    # the already accepted derived bootstrap trust chain and unique lookup.
    if is_trusted_issue_author(issue):
        return True
    service = devflow_mcp_core.DevflowService(transport)
    if not service.is_repository_control_trusted(issue, repository):
        return False
    resolved = service.get_repository_control(repository)
    return (resolved.get("issue_number") == number and
            resolved.get("sections") == devflow_mcp_core.parse_sections(
                str(issue.get("body") or ""), reject_duplicates=True))


class _SyncCheckGitHubTransport(GitHubReadTransport):
    def get_control(
        self,
        repository: str,
        control_ref: str,
    ) -> dict[str, object]:
        control_repo, number = _split_issue_ref(control_ref)
        issue = self.get_issue(control_repo, number)
        expected_title = f"[REPO] {repository.rsplit('/', 1)[-1]}"
        if (
            str(issue.get("state") or "").lower() != "open"
            or issue.get("title") != expected_title
            or not is_trusted_issue_author(issue)
        ):
            raise SyncCheckContractError(
                "Control is not the trusted open canonical Repository Control"
            )
        body = str(issue.get("body") or "")
        sections = _sections(body)
        if _scalar_section(sections, "Repository") != repository:
            raise SyncCheckContractError(
                "Control repository identity mismatch"
            )
        next_action = sections.get("Next Action", "")
        control_human_gate = (
            "[USER_DECISION]" in next_action
            or "[HUMAN_GATE]" in next_action
        )
        repository_active = (
            _scalar_section(sections, "Repository State") == "ACTIVE"
        )
        candidate_tasks, human_gate, external_wait = (
            _candidate_snapshot_from_body(body)
        )
        return {
            "repository": repository,
            "control_ref": control_ref,
            "body": body,
            "body_sha256": canonical_body_sha256(body),
            "candidate_tasks": candidate_tasks,
            "producer_active": False,
            "human_gate": human_gate or control_human_gate,
            "reviewer_gate": False,
            "external_wait": external_wait or not repository_active,
            "security_gate": False,
        }

    def get_owner(
        self,
        repository: str,
        owner_ref: str,
    ) -> dict[str, object]:
        owner_repo, number = _split_issue_ref(owner_ref)
        if owner_repo != repository:
            raise SyncCheckContractError(
                "owner repository does not match audit repository"
            )
        issue = self.get_issue(owner_repo, number)
        if not is_trusted_issue_author(issue):
            raise SyncCheckContractError(
                "owning Issue is not trusted"
            )
        body = str(issue.get("body") or "")
        sections = _sections(body)
        work_status = (_scalar_section(sections, "Work Status") or "").upper()
        state = str(issue.get("state") or "UNKNOWN").upper()
        terminal = state == "CLOSED" or work_status == "DONE"
        runnable = work_status in {
            "READY_FOR_IMPLEMENTATION",
            "AWAITING_REVIEW",
            "WORK_ORDER_READY",
        }
        return {
            "repository": repository,
            "owner_ref": owner_ref,
            "body_sha256": canonical_body_sha256(body),
            "state": state,
            "terminal": terminal,
            "runnable": runnable,
            "producer_active": work_status == "IMPLEMENTING",
            "human_gate": False,
            "reviewer_gate": work_status == "AWAITING_REVIEW",
            "external_wait": work_status in {"BLOCKED", "WAIT"},
            "security_gate": False,
        }

    def update_issue_body(
        self,
        repository: str,
        number: int,
        expected_body_sha256: str,
        body: str,
        *,
        expected_control_repository: str | None = None,
        allow_initial_bootstrap_control: bool = False,
        expected_initial_raw_sha256: str | None = None,
        initial_publish_clock: dict[str, str] | None = None,
    ) -> bool:
        # Existing authenticated native GET is the last observation before PATCH.
        # A #487 snapshot is a freshness/target *check*, never writer permission,
        # a lock, or an atomic expected-old-body condition on GitHub Issue PATCH.
        if allow_initial_bootstrap_control is not False and (
                allow_initial_bootstrap_control is not True
                or expected_control_repository is None
                or repository != DEVFLOW_REPOSITORY
                or not INITIAL_SUPPLY_CONSUMER_ACCEPTED
                or not INITIAL_SUPPLY_RETIREMENT_ACCEPTED
                or not INITIAL_SUPPLY_JOURNAL_ACCEPTED
                or not isinstance(expected_initial_raw_sha256,str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}",expected_initial_raw_sha256) is None
                or not _initial_apply_environment_ok()):
            return False
        live = self.get_issue(repository, number)
        live_body = live.get("body")
        if not isinstance(live_body, str):
            return False
        if expected_control_repository is not None:
            if repository != DEVFLOW_REPOSITORY:
                return False
            try:
                observation = snapshot_issue(
                    {
                        "repository": repository,
                        "number": live.get("number"),
                        "updated_at": live.get("updated_at"),
                        "state": live.get("state"),
                        "body": live_body,
                    },
                    repository=repository,
                    number=number,
                )
            except MetadataPreflightRejected:
                return False
            expected_title = (
                "[REPO] " + expected_control_repository.rsplit("/", 1)[-1]
            )
            trusted = (
                _control_source_trusted(self, live, expected_control_repository, number)
                if allow_initial_bootstrap_control else is_trusted_issue_author(live)
            )
            if (
                live.get("title") != expected_title
                or not trusted
                or _scalar_section(_sections(observation.body), "Repository")
                != expected_control_repository
                or not isinstance(body, str)
                or _scalar_section(_sections(body), "Repository")
                != expected_control_repository
            ):
                return False
        if expected_initial_raw_sha256 is not None and (
                allow_initial_bootstrap_control is not True or not INITIAL_SUPPLY_JOURNAL_ACCEPTED
                or journal.raw_digest(live_body) != expected_initial_raw_sha256):
            return False
        if canonical_body_sha256(live_body) != expected_body_sha256:
            return False
        if body == live_body:
            return True  # Explicit read-only NO_OP; never emit a redundant PATCH.

        payload = json.dumps({"body": body}).encode("utf-8")
        request = urllib.request.Request(
            self._url(f"/repos/{repository}/issues/{number}"),
            data=payload,
            method="PATCH",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "kinotch-devflow-maintenance-write",
            },
        )
        if initial_publish_clock is not None and (
                allow_initial_bootstrap_control is not True or not _initial_publication_clock_ok(initial_publish_clock)):
            return False  # Pending intent remains reconciliation HOLD; never replay.
        try:
            with self._opener(request, timeout=self._timeout) as response:
                raw = response.read()
                if raw:
                    value = json.loads(raw.decode("utf-8"))
                    if not isinstance(value, dict):
                        return False
        except urllib.error.HTTPError as exc:
            raise GitHubReadError(
                f"GitHub bounded Issue update failed with HTTP {exc.code}"
            ) from None
        except urllib.error.URLError as exc:
            reason = str(exc.reason).replace(self._token, "[REDACTED]")
            raise GitHubReadError(
                f"GitHub bounded Issue update failed: {reason}"
            ) from None
        return True

    def update_control_body(
        self,
        repository: str,
        control_ref: str,
        expected_body_sha256: str,
        body: str,
    ) -> bool:
        control_repo, number = _split_issue_ref(control_ref)
        return self.update_issue_body(
            control_repo,
            number,
            expected_body_sha256,
            body,
            expected_control_repository=repository,
        )

    def post_issue_comment(
        self,
        repository: str,
        number: int,
        body: str,
    ) -> bool:
        if not isinstance(body, str) or not body.strip():
            raise MaintenanceSupplyError(
                "Issue comment body must be non-empty"
            )
        payload = json.dumps({"body": body}).encode("utf-8")
        request = urllib.request.Request(
            self._url(
                f"/repos/{repository}/issues/{number}/comments"
            ),
            data=payload,
            method="POST",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "kinotch-devflow-maintenance-run",
            },
        )
        try:
            with self._opener(
                request,
                timeout=self._timeout,
            ) as response:
                raw = response.read()
                if not raw:
                    return False
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError):
                    return False
                return isinstance(value, dict)
        except urllib.error.HTTPError as exc:
            raise GitHubReadError(
                f"GitHub Issue comment failed with HTTP {exc.code}"
            ) from None
        except urllib.error.URLError:
            raise GitHubReadError(
                "GitHub Issue comment transport failed"
            ) from None

    def post_supply_transition(self, body: str) -> bool:
        if not isinstance(body, str) or not body.strip():
            raise MaintenanceSupplyError(
                "supply transition body must be non-empty"
            )
        payload = json.dumps({"body": body}).encode("utf-8")
        request = urllib.request.Request(
            self._url(
                "/repos/kinoko34077/devflow/issues/209/comments"
            ),
            data=payload,
            method="POST",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "kinotch-devflow-maintenance-supply",
            },
        )
        try:
            with self._opener(
                request,
                timeout=self._timeout,
            ) as response:
                raw = response.read()
                if not raw:
                    return False
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError):
                    return False
                return isinstance(value, dict)
        except urllib.error.HTTPError as exc:
            raise GitHubReadError(
                f"GitHub #209 transition comment failed with HTTP {exc.code}"
            ) from None
        except urllib.error.URLError:
            raise GitHubReadError(
                "GitHub #209 transition comment transport failed"
            ) from None



_SYNC_CHECK_MAX_ADMITTED_CANDIDATES = 16


def _sync_check_source_unavailable(
    repository: str, control_ref: str, observed_at: str, reason: str,
) -> dict[str, object]:
    # No eligible write can be planned from a missing or ambiguous source.
    return {
        "repository": repository,
        "control_ref": control_ref,
        "observed_at": observed_at,
        "source_status": "UNAVAILABLE",
        "source_error": reason,
        "evidence_refs": [control_ref],
    }


def _sync_check_source_first_observation(
    transport: _SyncCheckGitHubTransport,
    repository: str,
    control_ref: str,
    observed_at: str,
    *,
    candidate_owner: str | None = None,
) -> dict[str, object]:
    # Explicit operator scope retains #1008's unchanged exact-target behavior.
    if candidate_owner is not None:
        return collect_repository(
            transport, repository, control_ref, observed_at,
            candidate_owner_ref=candidate_owner,
        )

    legacy = collect_repository(transport, repository, control_ref, observed_at)
    # Read only the existing Control-admitted candidate set; no inventory
    # discovery, new supply, claim, or change to the global M3 authority flag.
    try:
        control = transport.get_control(repository, control_ref)
    except SyncCheckContractError:
        # A legacy Control may have no candidate projection at all. Preserve
        # its previously verified manual read-only result in that exact case;
        # never conflate an absent block with a malformed/partial one.
        if legacy.get("source_status") == "OK":
            try:
                control_repo, number = _split_issue_ref(control_ref)
                issue = transport.get_issue(control_repo, number)
                body = issue.get("body")
                if (
                    isinstance(body, str)
                    and CANDIDATE_BEGIN not in body
                    and CANDIDATE_END not in body
                    and issue.get("state") == "open"
                    and issue.get("title")
                    == f"[REPO] {repository.rsplit('/', 1)[-1]}"
                    and is_trusted_issue_author(issue)
                    and _scalar_section(_sections(body), "Repository")
                    == repository
                ):
                    return legacy
            except (GitHubReadError, SyncCheckContractError, ValueError):
                pass
        return _sync_check_source_unavailable(
            repository, control_ref, observed_at, "CONTROL_SOURCE_UNAVAILABLE",
        )
    except GitHubReadError:
        return _sync_check_source_unavailable(
            repository, control_ref, observed_at, "CONTROL_SOURCE_UNAVAILABLE",
        )
    candidates = control.get("candidate_tasks")
    if not isinstance(candidates, list):
        return _sync_check_source_unavailable(
            repository, control_ref, observed_at, "CANDIDATE_SOURCE_INVALID",
        )
    if len(candidates) <= 1:
        return legacy
    if (
        len(candidates) > _SYNC_CHECK_MAX_ADMITTED_CANDIDATES
        or len(set(str(ref) for ref in candidates)) != len(candidates)
        or not all(
            isinstance(ref, str) and ref.startswith(repository + "#")
            for ref in candidates
        )
    ):
        return _sync_check_source_unavailable(
            repository, control_ref, observed_at, "CANDIDATE_SCOPE_AMBIGUOUS",
        )

    eligible: list[dict[str, object]] = []
    for ref in candidates:
        observed = collect_repository(
            transport, repository, control_ref, observed_at,
            candidate_owner_ref=ref,
        )
        # One missing/untrusted original Issue invalidates the uniqueness
        # proof. Never select a terminal task from a partial candidate set.
        if observed.get("source_status") != "OK":
            return observed
        classified = _classify_observation(observed)
        if classified.get("disposition") == "NEEDS_EVIDENCE":
            return observed
        if (
            classified.get("disposition") == "AUTO_ADVANCE"
            and classified.get("next_transition")
            == "WITHDRAW_STALE_CONTROL_CANDIDATE"
            and isinstance(observed.get("owner"), dict)
            and observed["owner"].get("state") == "CLOSED"
            and observed["owner"].get("runnable") is False
        ):
            # An open Issue displaying DONE cannot pass the actual executor.
            # Count only owners that meet the authoritative closed condition.
            eligible.append(observed)
    if len(eligible) == 1:
        return eligible[0]
    if len(eligible) > 1:
        return _sync_check_source_unavailable(
            repository, control_ref, observed_at, "MULTIPLE_TERMINAL_CANDIDATES",
        )
    # No admitted terminal candidate: preserve the existing read-only report
    # and do not manufacture a new maintenance action.
    return legacy


def _sync_check(args: argparse.Namespace) -> int:
    token = _token_from_env(args.token_env)
    transport = _SyncCheckGitHubTransport(token)
    observed_at = args.observed_at or _utc_now()
    control_ref = f"{DEVFLOW_REPOSITORY}#{args.control}"
    observation = _sync_check_source_first_observation(
        transport,
        args.repository,
        control_ref,
        observed_at,
        candidate_owner=args.candidate_owner,
    )
    report = _classify_observation(observation)
    owner_ref = report.get("owner_ref")
    if not isinstance(owner_ref, str):
        payload = {
            "schema_version": "maintenance-sync-check-result.v1",
            "report": report,
            "plan": None,
            "result": None,
        }
        _write(payload, args.output)
        return 0

    control_snapshot = transport.get_control(
        args.repository,
        control_ref,
    )
    owner_snapshot = transport.get_owner(
        args.repository,
        owner_ref,
    )
    plan = build_sync_check_plan(
        report,
        control_snapshot,
        owner_snapshot,
    )
    if plan is None:
        payload = {
            "schema_version": "maintenance-sync-check-result.v1",
            "report": report,
            "plan": None,
            "result": None,
        }
        _write(payload, args.output)
        return 0

    payload: dict[str, object] = {
        "schema_version": "maintenance-sync-check-result.v1",
        "report": report,
        "plan": asdict(plan),
        "result": None,
    }
    if args.apply:
        payload["result"] = asdict(
            execute_sync_check(plan, transport)
        )
    _write(payload, args.output)
    return 0


def _owner_supply_snapshot(
    transport: _SyncCheckGitHubTransport,
    repository: str,
    owner_ref: str,
    admission: dict[str, object],
) -> dict[str, object]:
    owner_repo, number = _split_issue_ref(owner_ref)
    if owner_repo != repository:
        raise MaintenanceSupplyError(
            "owner repository does not match publication repository"
        )
    if admission.get("task") != owner_ref:
        raise MaintenanceSupplyError(
            "existing candidate admission does not match owner"
        )
    roles = admission.get("roles")
    if roles != [
        {
            "role": "implementer",
            "next_action_tag": "IMPLEMENT",
        }
    ]:
        raise MaintenanceSupplyError(
            "maintenance supply requires an existing implementer/IMPLEMENT admission"
        )

    issue = transport.get_issue(owner_repo, number)
    body = str(issue.get("body") or "")
    if not body.strip():
        raise MaintenanceSupplyError(
            "owning Issue body must be non-empty"
        )
    trusted = is_trusted_issue_author(issue)

    work_order_ref = admission.get("work_order_ref")
    if work_order_ref is not None:
        work_order_repo, work_order_number = _split_issue_ref(
            str(work_order_ref)
        )
        if work_order_repo != DEVFLOW_REPOSITORY:
            raise MaintenanceSupplyError(
                "work_order_ref must identify a devflow Work Order"
            )
        work_order = transport.get_issue(
            work_order_repo,
            work_order_number,
        )
        if (
            str(work_order.get("state") or "").lower() != "open"
            or "pull_request" in work_order
            or not is_trusted_issue_author(work_order)
            or not str(work_order.get("title") or "")
            .strip()
            .startswith("[WORK ORDER]")
        ):
            raise MaintenanceSupplyError(
                "work_order_ref does not resolve to a trusted open [WORK ORDER] Issue"
            )

    return {
        "task_ref": owner_ref,
        "repository": repository,
        "body_sha256": canonical_body_sha256(body),
        "state": str(issue.get("state") or "UNKNOWN").upper(),
        "work_status": admission.get("task_work_status"),
        "scope_ready": admission.get("scope_ready"),
        "blocked": admission.get("blocked"),
        "requires_user_confirmation": admission.get(
            "requires_user_confirmation"
        ),
        "conflict_keys": tuple(
            admission.get("conflict_keys") or ()
        ),
        "work_order_ref": admission.get("work_order_ref"),
        "trusted": trusted,
        "is_pull_request": "pull_request" in issue,
        "entry_ref": admission.get("entry_ref"),
        "human_gate": admission.get(
            "requires_user_confirmation"
        ),
        "reviewer_gate": False,
        "external_wait": admission.get("blocked"),
        "security_gate": False,
        "required_capabilities": (),
        "required_environment": (),
    }


def _control_supply_snapshot(
    transport: _SyncCheckGitHubTransport,
    repository: str,
    control_ref: str,
    *,
    owner_ref: str,
    observed_at: str,
    attempt_id: str,
) -> tuple[dict[str, object], str, dict[str, object] | None]:
    control_repo, number = _split_issue_ref(control_ref)
    issue = transport.get_issue(control_repo, number)
    expected_title = f"[REPO] {repository.rsplit('/', 1)[-1]}"
    body = str(issue.get("body") or "")
    sections = _sections(body)
    managed = _scalar_section(sections, "Repository")
    if (
        managed != repository
        or str(issue.get("state") or "").lower() != "open"
        or issue.get("title") != expected_title
        or not is_trusted_issue_author(issue)
    ):
        raise MaintenanceSupplyError(
            "Control is not the trusted open canonical Repository Control"
        )
    next_action = sections.get("Next Action", "")
    admission = extract_existing_admission(
        body,
        repository=repository,
        control_ref=control_ref,
        task_ref=owner_ref,
    )
    observed = dt.datetime.fromisoformat(
        observed_at.replace("Z", "+00:00")
    )
    fresh_until = (
        observed + dt.timedelta(hours=1)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    snapshot: dict[str, object] = {
        "repository": repository,
        "control_ref": control_ref,
        "repository_state": (
            _scalar_section(sections, "Repository State")
            or ""
        ),
        "trusted": is_trusted_issue_author(issue),
        "human_gate": (
            "[USER_DECISION]" in next_action
            or "[HUMAN_GATE]" in next_action
        ),
        "external_wait": False,
        "observed_at": observed_at,
        "fresh_until": fresh_until,
        "publisher_execution_attempt_id": attempt_id,
    }
    if admission is not None:
        snapshot["expected_owner_body_sha256"] = admission[
            "task_body_sha256"
        ]
    return snapshot, body, admission


def _initial_review_json(text):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise MaintenanceSupplyError("initial review has duplicate JSON fields")
            value[key] = item
        return value
    return json.loads(text, object_pairs_hook=unique)


def _plan_initial_supply(args: argparse.Namespace) -> int:
    """Read-only entry point; never calls the Control mutation transport."""
    review = _initial_review_json(Path(args.review).read_text(encoding="utf-8"))
    transport = GitHubReadTransport(_token_from_env(args.token_env))
    result = _collect_initial_supply_plan(transport, review, args.attempt_id)
    _write(result, args.output)
    return 0


def _bounded_initial_page(transport, path, *, max_pages=1, repository_id=None):
    from tools.maintenance_github import _next_link
    import urllib.parse
    rows = []
    for page in range(1, max_pages+1):
        request_path = path if page == 1 else path + f"&page={page}"
        payload, headers = transport._request(request_path)
        if not isinstance(payload, list) or len(payload) > 100:
            raise MaintenanceSupplyError("initial review source page incomplete or oversized")
        if not all(isinstance(item, dict) for item in payload):
            raise MaintenanceSupplyError("initial review source object malformed")
        rows.extend(payload)
        link = headers.get("Link")
        if link is not None and not isinstance(link, str):
            raise MaintenanceSupplyError("initial review source pagination malformed")
        next_link = _next_link(link) if link else None
        if link and 'rel="next"' in link and next_link is None:
            raise MaintenanceSupplyError("initial review source pagination malformed")
        if next_link is None:
            return rows
        if page == max_pages or len(payload) != 100:
            raise MaintenanceSupplyError("initial review source page incomplete or oversized")
        parts = urllib.parse.urlsplit(next_link)
        canonical = path.split("?", 1)[0]
        suffix = re.fullmatch(r"/repos/kinoko34077/[A-Za-z0-9_.-]+(/.*)", canonical)
        alternatives = {canonical}
        if suffix and type(repository_id) is int and repository_id > 0:
            alternatives.add(f"/repositories/{repository_id}" + suffix[1])
        if (parts.scheme != "https" or parts.netloc != "api.github.com" or parts.fragment
                or parts.path not in alternatives
                or urllib.parse.parse_qs(parts.query, keep_blank_values=True) !=
                    {"per_page":["100"], "page":[str(page+1)]}):
            raise MaintenanceSupplyError("initial review source pagination target mismatch")
        # Never dispatch arbitrary Link destinations: fixed exact endpoint only.
    raise MaintenanceSupplyError("initial review source page incomplete or oversized")


def _initial_source_evidence(transport, service, repository, owner_number, dependencies, *, repository_id=None):
    def identity(value, field):
        if type(value) is not int or value < 1:
            raise MaintenanceSupplyError("invalid initial source " + field)
        return value

    def timestamp(value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
            raise MaintenanceSupplyError("invalid initial source timestamp")
        dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value

    def sha(value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
            raise MaintenanceSupplyError("invalid initial source commit")
        return value

    def digest(rows):
        return "sha256:" + hashlib.sha256(_canonical_json(rows).encode("utf-8")).hexdigest()

    comments = []
    for item in _bounded_initial_page(transport,
            f"/repos/{repository}/issues/{owner_number}/comments?per_page=100", max_pages=5, repository_id=repository_id):
        user = item.get("user")
        if (not isinstance(user, dict) or not isinstance(item.get("body"), str)
                or item.get("issue_url") != f"https://api.github.com/repos/{repository}/issues/{owner_number}"):
            raise MaintenanceSupplyError("initial source comment identity mismatch")
        comments.append({"id":identity(item.get("id"),"comment id"),
            "user_id":identity(user.get("id"),"comment author"),
            "created_at":timestamp(item.get("created_at")),
            "updated_at":timestamp(item.get("updated_at")), "body":item["body"]})
    if len({row["id"] for row in comments}) != len(comments):
        raise MaintenanceSupplyError("duplicate initial source comment")
    prs = []
    for item in _bounded_initial_page(transport,
            f"/repos/{repository}/pulls?state=open&per_page=100"):
        user, head, base = item.get("user"), item.get("head"), item.get("base")
        if (not all(isinstance(x, dict) for x in (user, head, base))
                or not isinstance(base.get("repo"), dict) or base["repo"].get("full_name") != repository
                or item.get("state") != "open" or type(item.get("draft")) is not bool
                or not isinstance(item.get("title"),str) or not item["title"].strip()
                or "body" not in item or (item["body"] is not None and not isinstance(item["body"],str))):
            raise MaintenanceSupplyError("initial source PR identity mismatch")
        prs.append({"number":identity(item.get("number"),"PR number"),
            "user_id":identity(user.get("id"),"PR author"),
            "created_at":timestamp(item.get("created_at")), "updated_at":timestamp(item.get("updated_at")),
            "state":"open","draft":item["draft"],"head_sha":sha(head.get("sha")),
            "base_sha":sha(base.get("sha")), "title":item["title"], "body":item["body"]})
    if len({row["number"] for row in prs}) != len(prs):
        raise MaintenanceSupplyError("duplicate initial source PR")
    if not isinstance(dependencies,list) or len(dependencies)>100:
        raise MaintenanceSupplyError("initial source dependency list invalid")
    checked=[]
    for dep in dependencies:
        if (not isinstance(dep,dict) or set(dep)!={"repository","number","body_sha256","state"}
                or not isinstance(dep["repository"],str)
                or not re.fullmatch(r"kinoko34077/[A-Za-z0-9_.-]+",dep["repository"])):
            raise MaintenanceSupplyError("initial dependency identity invalid")
        d_repo=dep["repository"]; number=identity(dep["number"],"dependency number")
        d_info=transport.get_repository(d_repo)
        d_owner=d_info.get("owner")
        if (d_info.get("full_name")!=d_repo or d_info.get("private") is not False
                or d_info.get("visibility")!="public" or not isinstance(d_owner,dict)
                or d_owner.get("id")!=79015263
                or service.get_repository_control(d_repo).get("repository")!=d_repo):
            raise MaintenanceSupplyError("initial dependency public managed source not verified")
        d_issue=transport.get_issue(d_repo,number)
        if not isinstance(d_issue.get("body"),str) or not is_trusted_issue_author(d_issue):
            raise MaintenanceSupplyError("initial dependency owner unknown")
        checked.append({"repository":d_repo,"number":number,
                        "body_sha256":canonical_body_sha256(d_issue["body"]),"state":d_issue["state"]})
    if len({(row["repository"],row["number"]) for row in checked})!=len(checked):
        raise MaintenanceSupplyError("duplicate initial dependency")
    return {"observed_at":_utc_now(), "owner_comments_sha256":digest(sorted(comments,key=lambda x:x["id"])),
            "open_pull_requests_sha256":digest(sorted(prs,key=lambda x:x["number"])),
            "dependencies":checked}


def _collect_initial_supply_plan(transport, review, attempt_id, *, review_body_sha256=None,
                                 plan_observed_at=None):
    if not isinstance(review, dict):
        raise MaintenanceSupplyError("initial review must be an object")
    repository = review.get("repository")
    control_ref = review.get("control_ref")
    owner_ref = review.get("task_ref")
    if not all(isinstance(v, str) for v in (repository, control_ref, owner_ref)):
        raise MaintenanceSupplyError("initial review identity unavailable")
    control_repo, control_number = _split_issue_ref(control_ref)
    owner_repo, owner_number = _split_issue_ref(owner_ref)
    if control_repo != DEVFLOW_REPOSITORY or owner_repo != repository:
        raise MaintenanceSupplyError("initial review identity mismatch")
    service = devflow_mcp_core.DevflowService(transport)
    resolved = service.get_repository_control(repository)
    if resolved.get("issue_number") != control_number:
        raise MaintenanceSupplyError("initial review is not unique canonical Control")
    current = transport.get_issue(control_repo, control_number)
    body = current.get("body")
    if (not isinstance(body, str) or current.get("state") != "open"
            or current.get("title") != f"[REPO] {repository.split('/', 1)[1]}"
            or not service.is_repository_control_trusted(current, repository)):
        raise MaintenanceSupplyError("initial review Control trust unavailable")
    sections = devflow_mcp_core.parse_sections(body, reject_duplicates=True)
    if (sections.get("Repository", "").strip() != repository
            or sections != resolved.get("sections")):
        raise MaintenanceSupplyError("initial review Control changed")
    if review.get("admission_basis") == "LEGACY_REVIEWED":
        approval_ref = review.get("owner_approval_ref")
        match = re.fullmatch(
            r"https://github.com/kinoko34077/devflow/issues/209#issuecomment-([1-9][0-9]*)",
            approval_ref if isinstance(approval_ref, str) else "")
        if match is None:
            raise MaintenanceSupplyError("legacy admission requires source approval reference")
        approval = transport.get_json(f"/repos/{DEVFLOW_REPOSITORY}/issues/comments/{match[1]}")
        if (not isinstance(approval, dict) or approval.get("id") != int(match[1])
                or approval.get("html_url") != approval_ref
                or approval.get("issue_url") != f"https://api.github.com/repos/{DEVFLOW_REPOSITORY}/issues/209"
                or not is_trusted_issue_author(approval)
                or not isinstance(approval.get("body"), str) or not approval["body"].strip()
                or not isinstance(approval.get("updated_at"), str)
                or approval["updated_at"] != approval.get("created_at")
                or approval["updated_at"] > review.get("reviewed_at", "")
                or canonical_body_sha256(approval["body"]) != review.get("owner_approval_body_sha256")):
            raise MaintenanceSupplyError("legacy admission approval source unavailable or changed")
    repository_snapshot = transport.get_repository(repository)
    branch = repository_snapshot.get("default_branch")
    if not isinstance(branch, str) or not branch or branch != review.get("branch"):
        raise MaintenanceSupplyError("initial review default branch unknown or changed")
    import urllib.parse
    head = transport.get_json(f"/repos/{repository}/git/ref/heads/{urllib.parse.quote(branch, safe='')}")
    if not isinstance(head, dict) or head.get("ref") != f"refs/heads/{branch}" or not isinstance(head.get("object"), dict):
        raise MaintenanceSupplyError("initial review HEAD unavailable")
    evidence = review.get("source_evidence")
    if not isinstance(evidence,dict):
        raise MaintenanceSupplyError("initial source evidence missing")
    current_evidence = _initial_source_evidence(transport, service, repository, owner_number,
                                                evidence.get("dependencies"),
                                                repository_id=repository_snapshot.get("id"))
    for field in ("owner_comments_sha256", "open_pull_requests_sha256", "dependencies"):
        if evidence.get(field) != current_evidence[field]:
            raise MaintenanceSupplyError("initial source comments, PR or dependencies changed; re-review")
    current_observation = _utc_now()
    observed_at = current_observation if plan_observed_at is None else plan_observed_at
    if plan_observed_at is not None:
        # Pin only planned timestamps across intent POST; still re-observe live
        # source inputs and enforce real current review expiry.
        try:
            actual = dt.datetime.fromisoformat(current_observation.replace("Z", "+00:00"))
            planned = dt.datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            reviewed = dt.datetime.fromisoformat(review["reviewed_at"].replace("Z", "+00:00"))
            if (not observed_at.endswith("Z") or not 0 <= (actual-planned).total_seconds() <= 300
                    or not reviewed <= actual < reviewed + dt.timedelta(hours=1)):
                raise ValueError
        except (ValueError,TypeError,KeyError,AttributeError):
            raise MaintenanceSupplyError("initial intent replan freshness unavailable; HOLD") from None
    fresh_until = (dt.datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
                   + dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    next_action = sections.get("Next Action", "")
    control = {
        "repository": repository, "control_ref": control_ref, "trusted": True,
        "repository_state": sections.get("Repository State"),
        "work_status": sections.get("Work Status"),
        "human_gate": (review.get("human_gate") is not False
                       or "[USER_DECISION]" in next_action or "[HUMAN_GATE]" in next_action),
        "reviewer_gate": review.get("reviewer_gate"),
        "external_wait": review.get("external_wait"),
        "security_gate": review.get("security_gate"),
        "publisher_execution_attempt_id": attempt_id,
        "observed_at": observed_at, "fresh_until": fresh_until,
        "branch": branch, "head_sha": head["object"].get("sha"),
    }
    result = prepare_initial_owner_supply(
        review=review, repository_snapshot=repository_snapshot,
        owner_issue=transport.get_issue(repository, owner_number),
        control_body=body, control_snapshot=control, review_body_sha256=review_body_sha256)
    result["journal_before_raw_sha256"] = journal.raw_digest(body)
    return result


def _initial_review_receipt(transport, comment_id):
    """Exact trusted, unedited, structured #209 review; not Issue prose."""
    if type(comment_id) is not int or comment_id < 1:
        raise MaintenanceSupplyError("invalid initial review comment identifier")
    receipt = transport.get_json(f"/repos/{DEVFLOW_REPOSITORY}/issues/comments/{comment_id}")
    url = f"https://github.com/{DEVFLOW_REPOSITORY}/issues/209#issuecomment-{comment_id}"
    if (not isinstance(receipt, dict) or receipt.get("id") != comment_id
            or receipt.get("html_url") != url
            or receipt.get("issue_url") != f"https://api.github.com/repos/{DEVFLOW_REPOSITORY}/issues/209"
            or not is_trusted_issue_author(receipt) or
            receipt.get("created_at") != receipt.get("updated_at")):
        raise MaintenanceSupplyError("initial review receipt identity or freshness invalid")
    marker = "<!-- devflow-initial-supply-review:v1 -->"
    body = receipt.get("body")
    if not isinstance(body, str) or not body.startswith(marker + "\n"):
        raise MaintenanceSupplyError("structured initial review receipt required")
    payload = _initial_review_json(body[len(marker):].strip())
    if not isinstance(payload, dict) or "review_ref" in payload:
        raise MaintenanceSupplyError("initial review receipt payload malformed")
    created_at = receipt.get("created_at")
    reviewed_at = payload.get("reviewed_at")
    if not all(isinstance(value, str) and value.endswith("Z")
               for value in (created_at, reviewed_at)):
        raise MaintenanceSupplyError("initial review receipt time unavailable")
    created = dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    reviewed = dt.datetime.fromisoformat(reviewed_at.replace("Z", "+00:00"))
    if not 0 <= (created - reviewed).total_seconds() <= 300:
        raise MaintenanceSupplyError("initial review receipt time mismatch")
    payload["review_ref"] = url
    return payload, canonical_body_sha256(body)


def _initial_apply_environment_ok() -> bool:
    return all(os.environ.get(key) == value for key, value in {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": DEVFLOW_REPOSITORY, "GITHUB_REF": "refs/heads/main",
        "GITHUB_ACTOR_ID": "79015263", "GITHUB_ACTOR": "kinoko34077",
        "GITHUB_TRIGGERING_ACTOR": "kinoko34077",
    }.items())


def _require_initial_review_target(args, review):
    if (review.get("repository") != args.repository
            or review.get("control_ref") != f"{DEVFLOW_REPOSITORY}#{args.control}"
            or review.get("task_ref") != args.owner
            or review.get("work_class") != args.work_class):
        raise MaintenanceSupplyError("initial review receipt target mismatch")


def _publish_initial_supply(args: argparse.Namespace) -> int:
    """Protected existing publisher call site; no Claim or consumer effects."""
    if args.apply and not _initial_apply_environment_ok():
        raise MaintenanceSupplyError("initial apply requires owner protected publish workflow")
    if args.apply and not (INITIAL_SUPPLY_CONSUMER_ACCEPTED and INITIAL_SUPPLY_RETIREMENT_ACCEPTED
                           and INITIAL_SUPPLY_JOURNAL_ACCEPTED):
        raise MaintenanceSupplyError("initial apply HOLD: consumer, retirement and journal not all accepted")
    transport = _SyncCheckGitHubTransport(_token_from_env(args.token_env))
    review, review_body_sha256 = _initial_review_receipt(transport, args.initial_review_comment)
    _require_initial_review_target(args, review)
    plan = _collect_initial_supply_plan(transport, review, args.attempt_id,
                                        review_body_sha256=review_body_sha256)
    if not args.apply:
        _write(plan, args.output)
        return 0
    if not INITIAL_SUPPLY_CONSUMER_ACCEPTED:
        raise MaintenanceSupplyError(
            "initial apply HOLD: canonical consumer review-binding enforcement not yet accepted")
    return _apply_initial_supply_verified(transport, args, review, review_body_sha256)


def _journal_history(transport, control_ref):
    repo = transport.get_repository(DEVFLOW_REPOSITORY)
    repo_id = repo.get("id")
    if type(repo_id) is not int or repo_id <= 0 or repo.get("full_name") != DEVFLOW_REPOSITORY:
        raise MaintenanceSupplyError("initial journal repository identity unavailable")
    rows = _bounded_initial_page(transport,
        f"/repos/{DEVFLOW_REPOSITORY}/issues/209/comments?per_page=100",
        max_pages=5, repository_id=repo_id)
    return journal.parse_history(rows, control_ref=control_ref, now=_utc_now())


def _journal_intent(args, plan, action):
    publication_id = plan["supply"]["publication_id"] if action=="PUBLISH" else plan["publication_id"]
    publisher = args.attempt_id if action=="PUBLISH" else plan["publisher_execution_attempt_id"]
    return journal.intent_for(action=action, task=args.owner, control_ref=f"{DEVFLOW_REPOSITORY}#{args.control}",
        publication_id=publication_id, binding_sha256=plan["binding_sha256"],
        publisher_attempt=publisher, operation_attempt=args.attempt_id, review_ref=plan["review_ref"],
        before_raw_sha256=plan["journal_before_raw_sha256"],
        after_raw_sha256=journal.raw_digest(plan["proposed_control_body"]))


def _journal_begin(transport, intent):
    history = _journal_history(transport,intent["control_ref"])
    if history["pending"] or intent["operation_id"] in history["intents"] or any(
            old["operation_execution_attempt_id"] == intent["operation_execution_attempt_id"]
            for old in history["intents"].values()):
        raise MaintenanceSupplyError("initial journal prior attempt or unresolved intent; reconciliation HOLD")
    active=history["active_publication"]
    if (intent["action"]=="PUBLISH" and active is not None) or (
            intent["action"]=="RETIRE" and (active is None or any(
                intent[key]!=active[key] for key in ("task","publication_id","binding_sha256",
                                                    "publisher_execution_attempt_id","review_ref")))):
        raise MaintenanceSupplyError("initial journal prior publication lifecycle unresolved; reconciliation HOLD")
    if not transport.post_supply_transition(journal.render_intent(intent)):
        raise MaintenanceSupplyError("initial intent write unknown; reconciliation HOLD")
    _journal_assert_pending(transport,intent)


def _journal_assert_pending(transport,intent):
    history = _journal_history(transport,intent["control_ref"])
    if (history["pending"] != [intent["operation_id"]]
            or history["intents"].get(intent["operation_id"]) != intent):
        raise MaintenanceSupplyError("initial intent readback unknown; reconciliation HOLD")


def _journal_terminal_observed(transport,intent):
    history = _journal_history(transport,intent["control_ref"])
    return (not history["pending"] and intent["operation_id"] in history["terminal_ids"]
            and history["intents"].get(intent["operation_id"]) == intent)


def _initial_publication_clock_ok(clock):
    """Last local UTC check immediately before initial publication PATCH."""
    try:
        if (not isinstance(clock,dict) or set(clock)!={"reviewed_at","observed_at","fresh_until"}
                or any(not isinstance(value,str) or not value.endswith("Z") for value in clock.values())):
            return False
        now = dt.datetime.fromisoformat(_utc_now().replace("Z","+00:00"))
        reviewed, observed, expires = (
            dt.datetime.fromisoformat(clock[key][:-1]+"+00:00")
            for key in ("reviewed_at","observed_at","fresh_until"))
        return (reviewed <= observed <= now < min(expires,reviewed+dt.timedelta(hours=1))
                and now < observed+dt.timedelta(seconds=300))
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        return False


def _apply_initial_supply_verified(transport, args, review, review_body_sha256):
    """Source-only writer candidate; not called by the current protected entry.
    Do not connect until the canonical consumer enforces initial binding.
    """
    if not INITIAL_SUPPLY_CONSUMER_ACCEPTED:
        raise MaintenanceSupplyError("initial apply HOLD: consumer binding not accepted")
    if not INITIAL_SUPPLY_JOURNAL_ACCEPTED:
        raise MaintenanceSupplyError("initial journal HOLD: reconciliation not accepted")
    if not INITIAL_SUPPLY_RETIREMENT_ACCEPTED:
        raise MaintenanceSupplyError("initial retirement HOLD: reversible publication not accepted")
    if args.apply is not True or not _initial_apply_environment_ok():
        raise MaintenanceSupplyError("initial apply requires owner protected publish workflow")
    # Re-read receipt and exact live evidence immediately before the existing
    # serialized writer. Dynamic Claim and lease are solely the consumer's
    # responsibility, as is mandatory pre-implementation Session/PR recheck.
    _require_initial_review_target(args, review)
    if _initial_review_receipt(transport, args.initial_review_comment) != (review, review_body_sha256):
        raise MaintenanceSupplyError("initial review receipt changed")
    plan = _collect_initial_supply_plan(transport, review, args.attempt_id,
                                        review_body_sha256=review_body_sha256)
    if plan["initial_binding"] is None or plan["binding_sha256"] is None:
        raise MaintenanceSupplyError("initial binding missing before effect")
    intent = _journal_intent(args,plan,"PUBLISH")
    _journal_begin(transport,intent)
    if _initial_review_receipt(transport,args.initial_review_comment) != (review,review_body_sha256):
        raise MaintenanceSupplyError("initial intent receipt changed; reconciliation HOLD")
    fresh = _collect_initial_supply_plan(transport,review,args.attempt_id,
        review_body_sha256=review_body_sha256,plan_observed_at=plan["supply"]["portfolio"]["observed_at"])
    if _journal_intent(args,fresh,"PUBLISH") != intent:
        raise MaintenanceSupplyError("initial intent live plan changed; reconciliation HOLD")
    plan = fresh
    _journal_assert_pending(transport,intent)
    edited = plan["proposed_control_body"]
    if not transport.update_issue_body(
            DEVFLOW_REPOSITORY, args.control, plan["expected_control_body_sha256"],
            edited, expected_control_repository=args.repository,
            allow_initial_bootstrap_control=True, expected_initial_raw_sha256=intent["before_raw_sha256"],
            initial_publish_clock={"reviewed_at":review["reviewed_at"],
                "observed_at":plan["supply"]["portfolio"]["observed_at"],
                "fresh_until":plan["supply"]["portfolio"]["fresh_until"]}):
        raise MaintenanceSupplyError("Control or publication freshness changed before initial publication; reconciliation HOLD")
    current = transport.get_issue(DEVFLOW_REPOSITORY, args.control)
    if (current.get("body") != edited or not devflow_mcp_core.DevflowService(transport)
            .is_repository_control_trusted(current, args.repository)):
        raise MaintenanceSupplyError("post-write initial Control readback mismatch")
    payload = {"status":"INITIAL_SUPPLY_PUBLISHED", "applied":True,
               "authority_granted":False, "review_ref":review["review_ref"],
               "publication_id":plan["supply"]["publication_id"],
               "publisher_attempt_id":args.attempt_id, "live_conflicts":"NOT_EVALUATED"}
    marker, terminal = journal.terminal_for(intent)
    transition = marker + "\n" + json.dumps(terminal, sort_keys=True, ensure_ascii=False)
    try:
        payload["transition_recorded"] = (transport.post_supply_transition(transition)
            and _journal_terminal_observed(transport,intent))
    except Exception:
        payload["transition_recorded"] = False
    if not payload["transition_recorded"]:
        payload["status"] = "PUBLICATION_RECONCILE_HOLD"
    _write(payload, args.output)
    return 0 if payload["transition_recorded"] else 2


def _initial_retirement_transition(transport, comment_id, review):
    if type(comment_id) is not int or comment_id < 1:
        raise MaintenanceSupplyError("initial retirement transition identity invalid")
    comment = transport.get_json(f"/repos/{DEVFLOW_REPOSITORY}/issues/comments/{comment_id}")
    expected_url = f"https://github.com/{DEVFLOW_REPOSITORY}/issues/209#issuecomment-{comment_id}"
    marker = "<!-- devflow-initial-supply-transition:v1 -->\n"
    if (not isinstance(comment, dict) or type(comment.get("id")) is not int
            or comment["id"] != comment_id or comment.get("html_url") != expected_url
            or comment.get("issue_url") != f"https://api.github.com/repos/{DEVFLOW_REPOSITORY}/issues/209"
            or not is_trusted_issue_author(comment) or comment.get("user", {}).get("login") != "kinoko34077"
            or comment.get("created_at") != comment.get("updated_at")
            or not isinstance(comment.get("body"), str) or not comment["body"].startswith(marker)):
        raise MaintenanceSupplyError("initial retirement original transition unavailable; reconcile HOLD")
    try:
        created = dt.datetime.fromisoformat(comment["created_at"].replace("Z", "+00:00"))
        reviewed = dt.datetime.fromisoformat(review["reviewed_at"].replace("Z", "+00:00"))
        now = dt.datetime.fromisoformat(_utc_now().replace("Z", "+00:00"))
        if not (comment["created_at"].endswith("Z") and reviewed <= created <= now):
            raise ValueError
        value = _initial_review_json(comment["body"][len(marker):].strip())
        if not isinstance(value, dict):
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise MaintenanceSupplyError("initial retirement transition malformed; reconcile HOLD") from None
    return value, created


def _initial_retirement_runtime(repository, task_ref):
    """Existing persisted EC read, with no writer token and no fallback."""
    try:
        from execution_coordinator.model import Claim, CoordinatorState, ExecutionState
        from execution_coordinator.query import StateReadResult

        result = devflow_mcp_core.load_coordinator_state(
            devflow_mcp_core.GitHubReader(token=""), require_persisted_snapshot=True)
        if (not isinstance(result, StateReadResult) or not isinstance(result.state, CoordinatorState)
                or type(result.state.schema_version) is not int or result.state.schema_version != 1
                or not isinstance(result.state.claims, dict)
                or not isinstance(result.source_updated_at, str) or not result.source_updated_at.endswith("Z")
                or dt.datetime.fromisoformat(result.source_updated_at[:-1] + "+00:00")
                   > dt.datetime.now(dt.timezone.utc)):
            raise ValueError
        for active in result.state.claims.values():
            if (not isinstance(active, Claim) or not isinstance(active.state, ExecutionState)
                    or not isinstance(active.task, str) or not isinstance(active.conflict_keys, tuple)
                    or any(not isinstance(key, str) for key in active.conflict_keys)):
                raise ValueError
            if (active.task.casefold() == task_ref.casefold()
                    or active.task.casefold().startswith(repository.casefold() + "#")
                    or any(key.casefold() == "repo:" + repository.casefold()
                           or key.casefold().startswith(("component:" + repository.casefold() + ":",
                                                        "path-group:" + repository.casefold() + ":"))
                           for key in active.conflict_keys)):
                raise MaintenanceSupplyError("initial retirement active or expired-unswept related Claim; HOLD")
        return result.source_updated_at
    except MaintenanceSupplyError:
        raise
    except Exception:
        raise MaintenanceSupplyError("initial retirement persisted runtime unavailable or unknown; HOLD") from None


def _collect_initial_retirement_plan(transport, args):
    """Retirement plan; observed absence is not an atomic lock."""
    control_ref = f"{DEVFLOW_REPOSITORY}#{args.control}"
    review, digest = _initial_review_receipt(transport, args.initial_review_comment)
    _require_initial_review_target(args, review)
    if args.work_class != "implementation":
        raise MaintenanceSupplyError("initial retirement work class invalid")
    transition, transition_created = _initial_retirement_transition(transport, args.initial_transition_comment, review)
    service = devflow_mcp_core.DevflowService(transport)
    resolved = service.get_repository_control(args.repository)
    current = transport.get_issue(DEVFLOW_REPOSITORY, args.control)
    body = current.get("body")
    if (resolved.get("issue_number") != args.control or not isinstance(body, str)
            or current.get("number") != args.control or current.get("state") != "open"
            or current.get("html_url") != f"https://github.com/{DEVFLOW_REPOSITORY}/issues/{args.control}"
            or current.get("title") != f"[REPO] {args.repository.split('/',1)[1]}"
            or not service.is_repository_control_trusted(current, args.repository)
            or devflow_mcp_core.parse_sections(body, reject_duplicates=True) != resolved.get("sections")):
        raise MaintenanceSupplyError("initial retirement canonical Control trust unavailable")
    repo = transport.get_repository(args.repository)
    principal = repo.get("owner")
    if (repo.get("full_name") != args.repository or repo.get("private") is not False
            or repo.get("visibility") != "public" or not isinstance(principal, dict)
            or principal.get("id") != 79015263 or principal.get("login") != "kinoko34077"):
        raise MaintenanceSupplyError("initial retirement repository not public numeric owner")
    owner_repo, number = _split_issue_ref(args.owner)
    if owner_repo != args.repository:
        raise MaintenanceSupplyError("initial retirement owner target invalid")
    owner = transport.get_issue(owner_repo, number)
    if (owner.get("number") != number or owner.get("html_url") != f"https://github.com/{owner_repo}/issues/{number}"
            or owner.get("state") not in {"open", "closed"} or "pull_request" in owner
            or not is_trusted_issue_author(owner) or not isinstance(owner.get("body"), str)):
        raise MaintenanceSupplyError("initial retirement owner identity unavailable")
    plan = prepare_initial_owner_retirement(control_body=body, repository=args.repository,
        control_ref=control_ref, task_ref=args.owner, review=review, review_body_sha256=digest,
        transition=transition, retirer_attempt_id=args.attempt_id, observed_at=_utc_now())
    if transition_created < dt.datetime.fromisoformat(plan["published_at"].replace("Z", "+00:00")):
        raise MaintenanceSupplyError("initial retirement transition predates publication; reconcile HOLD")
    plan["coordinator_source_updated_at"] = _initial_retirement_runtime(args.repository, args.owner)
    plan["review_ref"] = review["review_ref"]
    plan["journal_before_raw_sha256"] = journal.raw_digest(body)
    return plan


def _apply_initial_retirement_verified(transport, args):
    """Protected retirement adapter; acceptance gates deny production effects."""
    if not INITIAL_SUPPLY_RETIREMENT_ACCEPTED or not INITIAL_SUPPLY_CONSUMER_ACCEPTED or not INITIAL_SUPPLY_JOURNAL_ACCEPTED:
        raise MaintenanceSupplyError("initial retirement HOLD: source-only adapter not accepted")
    if args.apply is not True or not _initial_apply_environment_ok():
        raise MaintenanceSupplyError("initial retirement requires owner protected publish workflow")
    plan = _collect_initial_retirement_plan(transport, args)
    intent = _journal_intent(args,plan,"RETIRE")
    _journal_begin(transport,intent)
    fresh = _collect_initial_retirement_plan(transport,args)
    if _journal_intent(args,fresh,"RETIRE") != intent:
        raise MaintenanceSupplyError("initial retirement live plan changed; reconciliation HOLD")
    plan = fresh
    _journal_assert_pending(transport,intent)
    edited = plan["proposed_control_body"]
    if not transport.update_issue_body(DEVFLOW_REPOSITORY, args.control,
            plan["expected_control_body_sha256"], edited,
            expected_control_repository=args.repository, allow_initial_bootstrap_control=True,
            expected_initial_raw_sha256=intent["before_raw_sha256"]):
        raise MaintenanceSupplyError("Control changed before initial retirement")
    current = transport.get_issue(DEVFLOW_REPOSITORY, args.control)
    if (current.get("body") != edited or not devflow_mcp_core.DevflowService(transport)
            .is_repository_control_trusted(current, args.repository)):
        raise MaintenanceSupplyError("post-write initial retirement readback mismatch; reconcile HOLD")
    payload = {"status":"INITIAL_SUPPLY_RETIRED", "applied":True, "authority_granted":False,
        "publication_id":plan["publication_id"], "retirer_execution_attempt_id":args.attempt_id}
    marker, terminal = journal.terminal_for(intent)
    transition = marker + "\n" + json.dumps(terminal, sort_keys=True, ensure_ascii=False)
    try:
        payload["transition_recorded"] = (transport.post_supply_transition(transition)
            and _journal_terminal_observed(transport,intent))
    except Exception:
        payload["transition_recorded"] = False
    if not payload["transition_recorded"]:
        payload["status"] = "RETIREMENT_RECONCILE_HOLD"
    _write(payload, args.output)
    return 0 if payload["transition_recorded"] else 2


def _publish_initial_retirement(args: argparse.Namespace) -> int:
    if args.apply:
        if not _initial_apply_environment_ok():
            raise MaintenanceSupplyError("initial retirement requires owner protected publish workflow")
        if not (INITIAL_SUPPLY_RETIREMENT_ACCEPTED and INITIAL_SUPPLY_CONSUMER_ACCEPTED
                and INITIAL_SUPPLY_JOURNAL_ACCEPTED):
            raise MaintenanceSupplyError("initial retirement HOLD: source-only adapter not accepted")
        return _apply_initial_retirement_verified(
            _SyncCheckGitHubTransport(_token_from_env(args.token_env)), args)
    # Planning is GET-only; it cannot accidentally call the protected writer.
    plan = _collect_initial_retirement_plan(GitHubReadTransport(_token_from_env(args.token_env)), args)
    _write(plan, args.output)
    return 0


def _initial_reconciliation_plan(transport, args):
    """Classify one exact existing intent. No write or inferred new authority."""
    operation_id = args.initial_reconcile_operation_id
    if (not isinstance(operation_id, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", operation_id) is None
            or args.work_class != "implementation"):
        raise MaintenanceSupplyError("initial reconciliation target invalid")
    owner_repo, _ = _split_issue_ref(args.owner)
    if owner_repo != args.repository:
        raise MaintenanceSupplyError("initial reconciliation owner target mismatch")
    control_ref = f"{DEVFLOW_REPOSITORY}#{args.control}"
    history = _journal_history(transport, control_ref)
    intent = history["intents"].get(operation_id)
    if (intent is None or intent["task"] != args.owner
            or intent["operation_execution_attempt_id"] != args.attempt_id):
        raise MaintenanceSupplyError("initial reconciliation intent unknown or target mismatch; HOLD")
    # A terminal already verified from immutable history must never be re-POSTed.
    if operation_id in history["terminal_ids"]:
        return intent, "TERMINAL_ALREADY_RECORDED"
    if history["pending"] != [operation_id]:
        raise MaintenanceSupplyError("initial reconciliation pending intent ambiguous; HOLD")
    service = devflow_mcp_core.DevflowService(transport)
    resolved = service.get_repository_control(args.repository)
    current = transport.get_issue(DEVFLOW_REPOSITORY, args.control)
    body = current.get("body")
    if (resolved.get("issue_number") != args.control or not isinstance(body, str)
            or current.get("number") != args.control or current.get("state") != "open"
            or current.get("html_url") != f"https://github.com/{DEVFLOW_REPOSITORY}/issues/{args.control}"
            or current.get("title") != f"[REPO] {args.repository.split('/', 1)[1]}"
            or not service.is_repository_control_trusted(current, args.repository)
            or devflow_mcp_core.parse_sections(body, reject_duplicates=True) != resolved.get("sections")):
        raise MaintenanceSupplyError("initial reconciliation canonical Control unknown; HOLD")
    principal = transport.get_repository(args.repository)
    if (not isinstance(principal, dict) or principal.get("full_name") != args.repository or principal.get("private") is not False
            or principal.get("visibility") != "public" or not isinstance(principal.get("owner"), dict)
            or principal["owner"].get("id") != 79015263 or principal["owner"].get("login") != "kinoko34077"):
        raise MaintenanceSupplyError("initial reconciliation repository identity unknown; HOLD")
    return intent, journal.reconcile_observation(intent, body, canonical_control_verified=True)


def _reconcile_initial_supply(args: argparse.Namespace) -> int:
    """Exact owner-requested terminal record only; never re-PATCH the Control."""
    if args.apply:
        if not _initial_apply_environment_ok():
            raise MaintenanceSupplyError("initial reconciliation requires owner protected publish workflow")
        if not (INITIAL_SUPPLY_RETIREMENT_ACCEPTED and INITIAL_SUPPLY_CONSUMER_ACCEPTED
                and INITIAL_SUPPLY_JOURNAL_ACCEPTED):
            raise MaintenanceSupplyError("initial reconciliation HOLD: source-only adapter not accepted")
        transport = _SyncCheckGitHubTransport(_token_from_env(args.token_env))
    else:
        # Public observation only, without the owner writer credential.
        transport = GitHubReadTransport(token="")
    intent, observation = _initial_reconciliation_plan(transport, args)
    payload = {"status": observation, "applied": False, "authority_granted": False,
               "operation_id": intent["operation_id"], "transition_recorded":
               observation == "TERMINAL_ALREADY_RECORDED"}
    if not args.apply or observation != "AFTER_MATCH_RECONCILIATION_EVIDENCE_ONLY":
        _write(payload, args.output)
        return 0 if observation in ("AFTER_MATCH_RECONCILIATION_EVIDENCE_ONLY",
                                   "TERMINAL_ALREADY_RECORDED") else 2
    if intent["action"] == "RETIRE":
        _initial_retirement_runtime(args.repository, args.owner)
    # Re-read complete history, exact target and whole Control body once, under
    # the existing protected queue. Direct writers remain outside that queue.
    fresh_intent, fresh = _initial_reconciliation_plan(transport, args)
    if fresh_intent != intent or fresh != observation:
        if fresh_intent == intent and fresh == "TERMINAL_ALREADY_RECORDED":
            payload.update(status=fresh, transition_recorded=True)
            _write(payload, args.output)
            return 0
        raise MaintenanceSupplyError("initial reconciliation evidence changed; HOLD")
    marker, terminal = journal.terminal_for(intent)
    transition = marker + "\n" + json.dumps(terminal, sort_keys=True, ensure_ascii=False)
    try:
        payload["transition_recorded"] = (transport.post_supply_transition(transition)
                                          and _journal_terminal_observed(transport, intent))
    except Exception:
        payload["transition_recorded"] = False
    payload["status"] = ("INITIAL_RECONCILIATION_TERMINAL_RECORDED"
                         if payload["transition_recorded"] else "RECONCILIATION_REPORT_HOLD")
    _write(payload, args.output)
    return 0 if payload["transition_recorded"] else 2


def _publish_supply(args: argparse.Namespace) -> int:
    review = getattr(args, "initial_review_comment", None)
    transition = getattr(args, "initial_transition_comment", None)
    reconcile = getattr(args, "initial_reconcile_operation_id", None)
    if reconcile is not None:
        if review is not None or transition is not None:
            raise MaintenanceSupplyError("initial reconciliation inputs are exclusive")
        return _reconcile_initial_supply(args)
    if transition is not None:
        if review is None:
            raise MaintenanceSupplyError("initial retirement requires exact review and transition")
        return _publish_initial_retirement(args)
    if review is not None:
        return _publish_initial_supply(args)

    token = _token_from_env(args.token_env)
    transport = _SyncCheckGitHubTransport(token)
    observed_at = args.observed_at or _utc_now()
    control_ref = f"{DEVFLOW_REPOSITORY}#{args.control}"

    control_snapshot, control_body, admission = _control_supply_snapshot(
        transport,
        args.repository,
        control_ref,
        owner_ref=args.owner,
        observed_at=observed_at,
        attempt_id=args.attempt_id,
    )

    desired = None
    if admission is not None:
        owner_snapshot = _owner_supply_snapshot(
            transport,
            args.repository,
            args.owner,
            admission,
        )
        decision = {
            "action": "PUBLISH_EXISTING_OWNER",
            "report_id": (
                "sha256:"
                + hashlib.sha256(
                    (
                        args.repository
                        + "\0"
                        + args.owner
                        + "\0"
                        + args.work_class
                    ).encode("utf-8")
                ).hexdigest()
            ),
            "disposition": "AUTO_ADVANCE",
            "work_class": args.work_class,
            "owner_ref": args.owner,
            "reason_codes": ("EXISTING_OWNER_SUPPLY",),
        }
        desired = build_existing_owner_candidate(
            decision,
            owner_snapshot,
            control_snapshot,
        )

    edited, changed = reconcile_control_projection_body(
        control_body,
        desired,
        task_ref=args.owner,
    )
    payload: dict[str, object] = {
        "schema_version": "maintenance-supply-publication.v1",
        "repository": args.repository,
        "control_ref": control_ref,
        "owner_ref": args.owner,
        "work_class": args.work_class,
        "changed": changed,
        "desired_publication_id": (
            desired.get("publication_id")
            if isinstance(desired, dict)
            else None
        ),
        "applied": False,
    }
    if not changed or not args.apply:
        _write(payload, args.output)
        return 0

    expected = canonical_body_sha256(control_body)
    if not transport.update_control_body(
        args.repository,
        control_ref,
        expected,
        edited,
    ):
        raise MaintenanceSupplyError(
            "Control changed before bounded supply publication"
        )
    observed = transport.get_control(
        args.repository,
        control_ref,
    )
    if observed.get("body") != edited:
        raise MaintenanceSupplyError(
            "post-write Control body differs from intended supply projection"
        )

    action = "published" if desired is not None else "withdrawn"
    transition = (
        "## Stage-2 maintenance supply transition\n\n"
        f"- repository: `{args.repository}`\n"
        f"- owner: `{args.owner}`\n"
        f"- work_class: `{args.work_class}`\n"
        f"- action: **{action}**\n"
        f"- publisher attempt: `{args.attempt_id}`\n"
        "- authority: exact existing machine-readable candidate admission + "
        "owning Issue freshness; publication is not a runtime claim and cannot "
        "be consumed by the same execution attempt."
    )
    payload["applied"] = True
    payload["action"] = action
    try:
        transition_recorded = transport.post_supply_transition(
            transition
        )
    except GitHubReadError as exc:
        payload["transition_recorded"] = False
        payload["reporting_error"] = str(exc)
        _write(payload, args.output)
        return 2
    if not transition_recorded:
        payload["transition_recorded"] = False
        payload["reporting_error"] = (
            "supply changed but #209 transition comment was not confirmed"
        )
        _write(payload, args.output)
        return 2
    payload["transition_recorded"] = True
    _write(payload, args.output)
    return 0



def _selection_from_active_run(
    repository: str,
    control_ref: str,
    ledger_ref: str,
    active: ActiveRun,
) -> dict[str, object]:
    return {
        "schema_version": "maintenance-selection.v1",
        "repository": repository,
        "control_ref": control_ref,
        "ledger_ref": ledger_ref,
        "status": "SELECTED",
        "reason_code": "ACTIVE_MAINTENANCE_RUN",
        "catalog_digest": active.catalog_digest,
        "code_sha": None,
        "selected": {
            "run_id": active.run_id,
            "slot_id": active.slot_id,
            "generation": active.generation,
            "lens": "",
            "depth": active.depth,
            "coverage_key": active.coverage_key,
            "scope": {},
            "fingerprint": active.fingerprint,
            "score": sum(value for _name, value in active.score_breakdown),
            "score_breakdown": [
                {"name": name, "value": value}
                for name, value in active.score_breakdown
            ],
        },
    }


def _active_run_from_selection(
    selection: dict[str, object],
    attempt_id: str,
    observed_at: str,
) -> ActiveRun:
    selected = selection.get("selected")
    if not isinstance(selected, dict):
        raise MaintenanceSupplyError(
            "maintenance selection is missing selected slot"
        )
    breakdown = selected.get("score_breakdown")
    if not isinstance(breakdown, list):
        raise MaintenanceSupplyError(
            "maintenance selection score breakdown is missing"
        )
    components: list[tuple[str, int]] = []
    for item in breakdown:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "value"}
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("value"), int)
            or isinstance(item.get("value"), bool)
        ):
            raise MaintenanceSupplyError(
                "maintenance selection score breakdown is malformed"
            )
        components.append((item["name"], item["value"]))

    generation = selected.get("generation")
    if not isinstance(generation, int) or isinstance(generation, bool):
        raise MaintenanceSupplyError(
            "maintenance selection generation is invalid"
        )
    return ActiveRun(
        repository=str(selection.get("repository") or ""),
        run_id=str(selected.get("run_id") or ""),
        slot_id=str(selected.get("slot_id") or ""),
        generation=generation,
        catalog_digest=str(selection.get("catalog_digest") or ""),
        fingerprint=str(selected.get("fingerprint") or ""),
        depth=str(selected.get("depth") or ""),
        coverage_key=str(selected.get("coverage_key") or ""),
        selected_at=observed_at,
        publisher_attempt_id=attempt_id,
        score_breakdown=tuple(components),
    )


def _catalog_ledger_snapshot(
    issue: dict[str, object],
    repository: str,
    ledger_ref: str,
    body: str,
    active: ActiveRun,
) -> dict[str, object]:
    return {
        "task_ref": ledger_ref,
        "repository": repository,
        "body_sha256": canonical_body_sha256(body),
        "state": str(issue.get("state") or "UNKNOWN").upper(),
        "work_status": ledger_work_status(body),
        "trusted": is_trusted_issue_author(issue),
        "is_pull_request": "pull_request" in issue,
        "entry_ref": (
            "https://github.com/"
            + ledger_ref.rsplit("#", 1)[0]
            + "/issues/"
            + ledger_ref.rsplit("#", 1)[1]
        ),
        "active_run": asdict(active),
    }


class StrictMaintenanceAdmissionError(MaintenanceSupplyError):
    """Verified strict publication pre-effect refusal, not unknown outcome."""


def _maintenance_plan_sha256(selection: dict[str, object]) -> str:
    fields = ("repository", "control_ref", "ledger_ref", "code_sha", "catalog_digest")
    selected_fields = ("run_id", "slot_id", "generation", "lens", "depth", "coverage_key", "fingerprint")
    selected = selection.get("selected")
    if not isinstance(selected, dict) or selection.get("status") != "SELECTED":
        raise StrictMaintenanceAdmissionError("STRICT_PLAN_NOT_SELECTED")
    try:
        value = {key: selection[key] for key in fields}
        value["selected"] = {key: selected[key] for key in selected_fields}
    except KeyError as exc:
        raise StrictMaintenanceAdmissionError("STRICT_PLAN_FIELDS_MISSING") from exc
    if not isinstance(value["code_sha"], str) or re.fullmatch(r"[0-9a-f]{40}", value["code_sha"]) is None:
        raise StrictMaintenanceAdmissionError("STRICT_PLAN_HEAD_INVALID")
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _strict_plan_control(transport, selection, expected_plan_sha256):
    if (not isinstance(expected_plan_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_plan_sha256) is None
            or _maintenance_plan_sha256(selection) != expected_plan_sha256):
        raise StrictMaintenanceAdmissionError("STRICT_PLAN_CHANGED")
    repo, control_ref = selection["repository"], selection["control_ref"]
    control = transport.get_control(repo, control_ref)
    if (control.get("repository") != repo or control.get("control_ref") != control_ref
            or type(control.get("candidate_tasks")) is not list
            or control["candidate_tasks"]
            or any(control.get(key) is not False for key in
                   ("producer_active", "human_gate", "reviewer_gate", "external_wait", "security_gate"))
            or not isinstance(control.get("body"), str)
            or control.get("body_sha256") != canonical_body_sha256(control["body"])):
        raise StrictMaintenanceAdmissionError("STRICT_ORDINARY_SUPPLY_NOT_EMPTY_OR_UNVERIFIED")
    branch = transport.get_default_branch(repo)
    commit = branch.get("commit") if isinstance(branch, dict) else None
    if not isinstance(commit, dict) or commit.get("sha") != selection["code_sha"]:
        raise StrictMaintenanceAdmissionError("STRICT_PLAN_HEAD_CHANGED")
    return control["body"]


def execute_catalog_maintenance_publication(
    transport: _SyncCheckGitHubTransport,
    selection: dict[str, object],
    *,
    attempt_id: str,
    observed_at: str,
    apply: bool,
    expected_plan_sha256: str | None = None,
) -> dict[str, object]:
    repository = selection.get("repository")
    control_ref = selection.get("control_ref")
    ledger_ref = selection.get("ledger_ref")
    if not all(
        isinstance(value, str) and value
        for value in (repository, control_ref, ledger_ref)
    ):
        raise MaintenanceSupplyError(
            "maintenance selection identities are incomplete"
        )
    ledger_repo, ledger_number = _split_issue_ref(ledger_ref)
    if ledger_repo != repository:
        raise MaintenanceSupplyError(
            "maintenance Ledger does not belong to selected repository"
        )

    issue = transport.get_issue(ledger_repo, ledger_number)
    if (
        str(issue.get("state") or "").lower() != "open"
        or issue.get("title") != "[MAINTENANCE] Audit Ledger"
        or not is_trusted_issue_author(issue)
        or "pull_request" in issue
    ):
        raise MaintenanceSupplyError(
            "maintenance Ledger is not the trusted open canonical Ledger"
        )
    ledger_body = str(issue.get("body") or "")
    if not ledger_body.strip():
        raise MaintenanceSupplyError("maintenance Ledger body is empty")

    desired_active = _active_run_from_selection(
        selection,
        attempt_id,
        observed_at,
    )
    current_active = extract_active_run(ledger_body, repository)
    strict_control_body = None
    if expected_plan_sha256 is not None:
        if current_active is not None:
            raise StrictMaintenanceAdmissionError("STRICT_ACTIVE_RUN_EXISTS")
        strict_control_body = _strict_plan_control(transport, selection, expected_plan_sha256)
    if current_active is not None:
        stable_fields = (
            "repository",
            "run_id",
            "slot_id",
            "generation",
            "catalog_digest",
            "fingerprint",
            "depth",
            "coverage_key",
        )
        if any(
            getattr(current_active, field) != getattr(desired_active, field)
            for field in stable_fields
        ):
            raise MaintenanceSupplyError(
                "a different maintenance run is already active"
            )
        if current_active.publisher_attempt_id != attempt_id:
            # The original publisher is the durable 3C exclusion identity.
            # A successor may consume the existing candidate, not republish it
            # under another attempt while the same run remains active.
            raise MaintenanceSupplyError(
                "active maintenance run belongs to a different publisher attempt; "
                "reconcile using the original publisher attempt or resolve the active Ledger through its existing lifecycle"
            )
        desired_active = current_active

    edited_ledger, ledger_changed = replace_active_run(
        ledger_body,
        desired_active,
    )
    effective_ledger_body = edited_ledger
    if apply and ledger_changed:
        if not transport.update_issue_body(
            ledger_repo,
            ledger_number,
            canonical_body_sha256(ledger_body),
            edited_ledger,
        ):
            raise MaintenanceSupplyError(
                "maintenance Ledger changed before active-run publication"
            )
        confirmed = transport.get_issue(
            ledger_repo,
            ledger_number,
        )
        confirmed_body = str(confirmed.get("body") or "")
        if confirmed_body != edited_ledger:
            raise MaintenanceSupplyError(
                "post-write maintenance Ledger differs from intended active run"
            )
        issue = confirmed
        effective_ledger_body = confirmed_body

    control_snapshot, control_body, _existing_admission = (
        _control_supply_snapshot(
            transport,
            repository,
            control_ref,
            owner_ref=ledger_ref,
            observed_at=observed_at,
            attempt_id=attempt_id,
        )
    )
    if strict_control_body is not None and control_body != strict_control_body:
        # The Ledger may already have been written. Preserve the original
        # publisher and require existing reconciliation; never claim no effect.
        raise MaintenanceSupplyError("strict Control changed after Ledger preparation; active Ledger reconciliation required")
    control_snapshot.pop("expected_owner_body_sha256", None)
    ledger_snapshot = _catalog_ledger_snapshot(
        issue,
        repository,
        ledger_ref,
        effective_ledger_body,
        desired_active,
    )
    desired = build_catalog_maintenance_candidate(
        selection,
        ledger_snapshot,
        control_snapshot,
    )
    if desired is None:
        raise MaintenanceSupplyError(
            "active maintenance Ledger is not publishable"
        )
    edited_control, control_changed = (
        reconcile_catalog_maintenance_projection_body(
            control_body,
            desired,
            task_ref=ledger_ref,
        )
    )

    payload: dict[str, object] = {
        "schema_version": "maintenance-catalog-publication.v1",
        "repository": repository,
        "control_ref": control_ref,
        "ledger_ref": ledger_ref,
        "run_id": desired_active.run_id,
        "publication_id": desired["publication_id"],
        "ledger_changed": ledger_changed,
        "control_changed": control_changed,
        "applied": False,
        "transition_recorded": False,
        "reconciliation_required": False,
        "reason_code": None,
    }
    if expected_plan_sha256 is not None:
        payload["expected_maintenance_plan_sha256"] = expected_plan_sha256
        payload["publisher_attempt_id"] = attempt_id
    if not apply:
        return payload

    if control_changed:
        if not transport.update_control_body(
            repository,
            control_ref,
            canonical_body_sha256(control_body),
            edited_control,
        ):
            raise MaintenanceSupplyError(
                "Control changed before catalog maintenance publication"
            )
        observed = transport.get_control(repository, control_ref)
        if observed.get("body") != edited_control:
            raise MaintenanceSupplyError(
                "post-write Control differs from catalog maintenance publication"
            )

    payload["applied"] = True

    # Re-read the exact Ledger after Control publication. The candidate is
    # digest-bound to the Ledger body used above, so any concurrent Ledger
    # mutation after the first readback makes the just-published projection
    # stale and requires reconciliation rather than silent success.
    final_ledger = transport.get_issue(
        ledger_repo,
        ledger_number,
    )
    final_ledger_body = str(final_ledger.get("body") or "")
    if final_ledger_body != effective_ledger_body:
        payload["reconciliation_required"] = True
        payload["reason_code"] = (
            "LEDGER_DRIFT_AFTER_CONTROL_PUBLICATION"
        )
        return payload

    transition = (
        "## Standing maintenance supply transition\n\n"
        f"- repository: `{repository}`\n"
        f"- Ledger: `{ledger_ref}`\n"
        f"- run: `{desired_active.run_id}`\n"
        f"- action: `published`\n"
        f"- publication: `{desired['publication_id']}`\n"
    )
    if control_changed:
        recorded = transport.post_supply_transition(transition)
        payload["transition_recorded"] = recorded
        if not recorded:
            payload["reporting_error"] = (
                "Control publication succeeded but #209 transition recording failed"
            )
    else:
        payload["transition_recorded"] = True
    return payload


def _publish_maintenance(args: argparse.Namespace) -> int:
    token = _token_from_env(args.token_env)
    transport = _SyncCheckGitHubTransport(token)
    observed_at = args.observed_at or _utc_now()
    control_ref = f"{DEVFLOW_REPOSITORY}#{args.control}"
    expected = getattr(args, "expected_plan_sha256", None)

    def strict_hold(reason_code, run_id=None):
        payload = {"schema_version": "maintenance-catalog-publication.v1",
                   "repository": args.repository, "control_ref": control_ref,
                   "status": "NEEDS_EVIDENCE", "reason_code": reason_code,
                   "applied": False, "reconciliation_required": False,
                   "expected_maintenance_plan_sha256": expected,
                   "publisher_attempt_id": args.attempt_id}
        if run_id is not None:
            payload["run_id"] = run_id
        _write(payload, args.output)
        return 2

    if expected is not None and re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        return strict_hold("STRICT_PLAN_DIGEST_INVALID")

    ledger, ledger_error = find_maintenance_ledger(
        transport,
        args.repository,
    )
    if ledger_error is not None or ledger is None:
        if expected is not None:
            return strict_hold(ledger_error or "LEDGER_NOT_FOUND")
        payload = {
            "schema_version": "maintenance-catalog-publication.v1",
            "repository": args.repository,
            "control_ref": control_ref,
            "status": "NEEDS_EVIDENCE",
            "reason_code": ledger_error or "LEDGER_NOT_FOUND",
            "applied": False,
        }
        _write(payload, args.output)
        return 2 if ledger_error == LEDGER_SOURCE_UNAVAILABLE else 0

    ledger_ref = f"{args.repository}#{ledger['number']}"
    exact = transport.get_issue(
        args.repository,
        int(ledger["number"]),
    )
    ledger_body = str(exact.get("body") or "")
    active = extract_active_run(ledger_body, args.repository)
    if active is not None:
        if expected is not None:
            return strict_hold("STRICT_ACTIVE_RUN_EXISTS", active.run_id)
        selection = _selection_from_active_run(
            args.repository,
            control_ref,
            ledger_ref,
            active,
        )
    else:
        selection = collect_maintenance_selection(
            transport,
            args.repository,
            control_ref,
            observed_at,
        )
        if selection.get("status") != "SELECTED":
            if expected is not None:
                return strict_hold(selection.get("reason_code") or "STRICT_PLAN_NOT_SELECTED")
            if selection.get("reason_code") == LEDGER_SOURCE_UNAVAILABLE:
                _write({
                    **selection,
                    "schema_version": "maintenance-catalog-publication.v1",
                    "applied": False,
                }, args.output)
                return 2
            _write(selection, args.output)
            return 0

    try:
        payload = execute_catalog_maintenance_publication(
            transport,
            selection,
            attempt_id=args.attempt_id,
            observed_at=observed_at,
            apply=args.apply,
            expected_plan_sha256=expected,
        )
    except StrictMaintenanceAdmissionError as exc:
        selected = selection.get("selected")
        return strict_hold(str(exc), selected.get("run_id") if isinstance(selected, dict) else None)
    _write(payload, args.output)
    return 2 if (
        payload.get("reporting_error")
        or payload.get("reconciliation_required")
    ) else 0


def _withdraw_maintenance(args: argparse.Namespace) -> int:
    token = _token_from_env(args.token_env)
    transport = _SyncCheckGitHubTransport(token)
    observed_at = args.observed_at or _utc_now()
    control_ref = f"{DEVFLOW_REPOSITORY}#{args.control}"
    ledger, ledger_error = find_maintenance_ledger(
        transport,
        args.repository,
    )
    if ledger_error is not None or ledger is None:
        payload = {
            "schema_version": "maintenance-catalog-publication.v1",
            "repository": args.repository,
            "control_ref": control_ref,
            "status": "NEEDS_EVIDENCE",
            "reason_code": ledger_error or "LEDGER_NOT_FOUND",
            "applied": False,
        }
        _write(payload, args.output)
        return 2 if ledger_error == LEDGER_SOURCE_UNAVAILABLE else 0

    ledger_ref = f"{args.repository}#{ledger['number']}"
    _snapshot, control_body, _admission = _control_supply_snapshot(
        transport,
        args.repository,
        control_ref,
        owner_ref=ledger_ref,
        observed_at=observed_at,
        attempt_id=args.attempt_id,
    )
    edited, changed = reconcile_catalog_maintenance_projection_body(
        control_body,
        None,
        task_ref=ledger_ref,
    )
    payload: dict[str, object] = {
        "schema_version": "maintenance-catalog-publication.v1",
        "repository": args.repository,
        "control_ref": control_ref,
        "ledger_ref": ledger_ref,
        "action": "withdrawn",
        "changed": changed,
        "applied": False,
        "transition_recorded": False,
    }
    if not changed or not args.apply:
        _write(payload, args.output)
        return 0
    if not transport.update_control_body(
        args.repository,
        control_ref,
        canonical_body_sha256(control_body),
        edited,
    ):
        raise MaintenanceSupplyError(
            "Control changed before maintenance withdrawal"
        )
    observed = transport.get_control(
        args.repository,
        control_ref,
    )
    if observed.get("body") != edited:
        raise MaintenanceSupplyError(
            "post-write Control differs from maintenance withdrawal"
        )
    payload["applied"] = True
    transition = (
        "## Standing maintenance supply transition\n\n"
        f"- repository: `{args.repository}`\n"
        f"- Ledger: `{ledger_ref}`\n"
        "- action: `withdrawn`\n"
    )
    recorded = transport.post_supply_transition(transition)
    payload["transition_recorded"] = recorded
    if not recorded:
        payload["reporting_error"] = (
            "Control withdrawal succeeded but #209 transition recording failed"
        )
    _write(payload, args.output)
    return 2 if payload.get("reporting_error") else 0


def execute_maintenance_completion(
    transport: _SyncCheckGitHubTransport,
    *,
    repository: str,
    control_ref: str,
    ledger_ref: str,
    run_id: str,
    result: dict[str, object],
    attempt_id: str,
    apply: bool,
    record_format: str = "v1",
) -> dict[str, object]:
    if record_format not in ("v1", "v2"):
        raise MaintenanceSupplyError("unknown maintenance record format")
    ledger_repo, ledger_number = _split_issue_ref(ledger_ref)
    if ledger_repo != repository:
        raise MaintenanceSupplyError(
            "maintenance completion Ledger does not belong to repository"
        )

    issue = transport.get_issue(ledger_repo, ledger_number)
    if (
        str(issue.get("state") or "").lower() != "open"
        or issue.get("title") != "[MAINTENANCE] Audit Ledger"
        or not is_trusted_issue_author(issue)
        or "pull_request" in issue
    ):
        raise MaintenanceSupplyError(
            "maintenance completion requires the trusted open Ledger"
        )
    ledger_body = str(issue.get("body") or "")
    active = extract_active_run(ledger_body, repository)

    history = collect_maintenance_history(
        transport,
        repository,
        ledger_number,
    )
    existing = next(
        (record for record in history if record.run_id == run_id),
        None,
    )

    if active is None:
        if existing is not None:
            return {
                "schema_version": "maintenance-completion.v1",
                "repository": repository,
                "control_ref": control_ref,
                "ledger_ref": ledger_ref,
                "run_id": run_id,
                "applied": False,
                "already_completed": True,
                "reconciliation_required": False,
                "reason_code": "ALREADY_COMPLETED",
                "transition_recorded": True,
            }
        raise MaintenanceSupplyError(
            "run_id does not identify an active or completed maintenance run"
        )
    if active.run_id != run_id:
        raise MaintenanceSupplyError(
            "run_id does not match the active maintenance run"
        )

    record = existing if existing is not None else complete_run(
        active,
        result,
    )
    # v2 is opt-in only. It requires a fresh GitHub source read and exact
    # code/catalog fingerprint, never inferred from the active-run prose.
    # Once an immutable comment is durable, retries MUST only reconcile
    # the Ledger/Control, not create or mutate a new completion record.
    completion_comment = None
    if existing is None and record_format == "v2":
        completion_comment = prepare_v2_completion(
            transport, active, record, completion_attempt_id=attempt_id
        )

    if record.run_id != active.run_id:
        raise MaintenanceSupplyError(
            "completion record does not match active run_id"
        )

    cleared_body, ledger_changed = replace_active_run(
        ledger_body,
        None,
    )
    _snapshot, control_body, _admission = _control_supply_snapshot(
        transport,
        repository,
        control_ref,
        owner_ref=ledger_ref,
        observed_at=record.completed_at,
        attempt_id=attempt_id,
    )
    edited_control, control_changed = (
        reconcile_catalog_maintenance_projection_body(
            control_body,
            None,
            task_ref=ledger_ref,
        )
    )

    payload: dict[str, object] = {
        "schema_version": "maintenance-completion.v1",
        "repository": repository,
        "control_ref": control_ref,
        "ledger_ref": ledger_ref,
        "run_id": run_id,
        "result": record.result,
        "ledger_changed": ledger_changed,
        "control_changed": control_changed,
        "applied": False,
        "already_completed": existing is not None,
        "reconciliation_required": False,
        "reason_code": None,
        "transition_recorded": False,
    }
    if not apply:
        return payload

    if existing is None:
        if not transport.post_issue_comment(
            ledger_repo,
            ledger_number,
            completion_comment if completion_comment is not None else render_run_comment(record),
        ):
            raise MaintenanceSupplyError(
                "maintenance completion comment was not confirmed"
            )
        payload["applied"] = True
        if record_format == "v2":
            # A verified REST comment acknowledgement must be backed by the
            # real Ledger readback before clearing the active run.
            confirmed = [
                row for row in collect_maintenance_history(
                    transport, ledger_repo, ledger_number
                ) if row.run_id == run_id
            ]
            if len(confirmed) != 1 or confirmed[0] != record:
                payload["reconciliation_required"] = True
                payload["reason_code"] = "V2_COMMENT_READBACK_UNCONFIRMED"
                return payload
    else:
        payload["applied"] = True

    # Completion evidence is durable once the trusted run comment exists.
    # From this point onward, any body/projection failure is a typed
    # reconciliation requirement rather than grounds to erase history.
    live_ledger = transport.get_issue(
        ledger_repo,
        ledger_number,
    )
    live_ledger_body = str(live_ledger.get("body") or "")
    if ledger_changed:
        if not transport.update_issue_body(
            ledger_repo,
            ledger_number,
            canonical_body_sha256(live_ledger_body),
            cleared_body,
        ):
            payload["reconciliation_required"] = True
            payload["reason_code"] = (
                "LEDGER_CLEAR_FAILED_AFTER_COMPLETION"
            )
            return payload
        confirmed_ledger = transport.get_issue(
            ledger_repo,
            ledger_number,
        )
        if str(confirmed_ledger.get("body") or "") != cleared_body:
            payload["reconciliation_required"] = True
            payload["reason_code"] = (
                "LEDGER_CLEAR_DRIFT_AFTER_COMPLETION"
            )
            return payload

    # Re-read Control after durable Ledger completion so withdrawal is
    # fenced against the latest exact body, not the earlier planning read.
    _snapshot, fresh_control_body, _admission = (
        _control_supply_snapshot(
            transport,
            repository,
            control_ref,
            owner_ref=ledger_ref,
            observed_at=record.completed_at,
            attempt_id=attempt_id,
        )
    )
    edited_control, control_changed = (
        reconcile_catalog_maintenance_projection_body(
            fresh_control_body,
            None,
            task_ref=ledger_ref,
        )
    )
    payload["control_changed"] = control_changed
    if control_changed:
        if not transport.update_control_body(
            repository,
            control_ref,
            canonical_body_sha256(fresh_control_body),
            edited_control,
        ):
            payload["reconciliation_required"] = True
            payload["reason_code"] = (
                "CONTROL_WITHDRAWAL_FAILED_AFTER_COMPLETION"
            )
            return payload
        observed_control = transport.get_control(
            repository,
            control_ref,
        )
        if observed_control.get("body") != edited_control:
            payload["reconciliation_required"] = True
            payload["reason_code"] = (
                "CONTROL_WITHDRAWAL_DRIFT_AFTER_COMPLETION"
            )
            return payload

    transition = (
        "## Standing maintenance run completion\n\n"
        f"- repository: `{repository}`\n"
        f"- Ledger: `{ledger_ref}`\n"
        f"- run: `{run_id}`\n"
        f"- result: `{record.result}`\n"
        "- action: `completed-and-withdrawn`\n"
    )
    if control_changed:
        recorded = transport.post_supply_transition(transition)
        payload["transition_recorded"] = recorded
        if not recorded:
            payload["reporting_error"] = (
                "maintenance completion applied but #209 transition recording failed"
            )
    else:
        payload["transition_recorded"] = True
    return payload


def _complete_maintenance(args: argparse.Namespace) -> int:
    token = _token_from_env(args.token_env)
    transport = _SyncCheckGitHubTransport(token)
    completed_at = args.completed_at or _utc_now()
    control_ref = f"{DEVFLOW_REPOSITORY}#{args.control}"

    ledger, ledger_error = find_maintenance_ledger(
        transport,
        args.repository,
    )
    if ledger_error is not None or ledger is None:
        payload = {
            "schema_version": "maintenance-completion.v1",
            "repository": args.repository,
            "control_ref": control_ref,
            "run_id": args.run_id,
            "applied": False,
            "reconciliation_required": False,
            "reason_code": ledger_error or "LEDGER_NOT_FOUND",
        }
        _write(payload, args.output)
        return 2 if ledger_error == LEDGER_SOURCE_UNAVAILABLE else 0

    result = {
        "lens": args.lens,
        "result": args.result,
        "findings_summary": args.findings_summary,
        "completed_at": completed_at,
        "next_eligibility_reason": args.next_eligibility_reason,
        "evidence_refs": tuple(args.evidence_ref or ()),
    }
    payload = execute_maintenance_completion(
        transport,
        record_format=args.record_format,
        repository=args.repository,
        control_ref=control_ref,
        ledger_ref=f"{args.repository}#{ledger['number']}",
        run_id=args.run_id,
        result=result,
        attempt_id=args.attempt_id,
        apply=args.apply,
    )
    _write(payload, args.output)
    return 2 if (
        payload.get("reconciliation_required")
        or payload.get("reporting_error")
    ) else 0


def _summarize(args: argparse.Namespace) -> int:
    value = json.loads(
        Path(args.input).read_text(encoding="utf-8")
    )
    reports = value.get("reports") if isinstance(value, dict) else None
    if not isinstance(reports, list):
        reports = (
            [value]
            if isinstance(value, dict)
            and "disposition" in value
            else []
        )

    counts = Counter(
        str(report.get("disposition", "UNKNOWN"))
        for report in reports
        if isinstance(report, dict)
    )
    print("## Maintenance audit")
    print()
    print(f"Repositories: {len(reports)}")
    for disposition in sorted(counts):
        print(f"- {disposition}: {counts[disposition]}")

    findings: list[str] = []
    for report in reports:
        if not isinstance(report, dict):
            continue
        classes = report.get("finding_classes") or []
        if classes:
            findings.append(
                f"{report.get('repository')}: "
                + ", ".join(str(item) for item in classes)
            )
    if findings:
        print("\nFindings:")
        for item in findings:
            print(f"- {item}")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Stage-2 maintenance auditor"
    )
    sub = parser.add_subparsers(
        dest="command",
        required=True,
    )

    repository = sub.add_parser("repository")
    repository.add_argument("--repository", required=True)
    repository.add_argument(
        "--control",
        required=True,
        type=int,
    )
    repository.add_argument(
        "--token-env",
        default="GITHUB_TOKEN",
    )
    repository.add_argument("--observed-at")
    repository.add_argument(
        "--m3-read-parity",
        action="store_true",
        help="opt-in read-only M3 Work View vs legacy owner/status diagnostic; never changes Maintenance action authority",
    )
    repository.add_argument("--output")
    repository.set_defaults(func=_repository)

    portfolio = sub.add_parser("portfolio")
    portfolio.add_argument(
        "--token-env",
        default="MAINTENANCE_AUDIT_TOKEN",
    )
    portfolio.add_argument("--observed-at")
    portfolio.add_argument(
        "--triage",
        action="store_true",
        help="include deterministic triage decisions",
    )
    portfolio.add_argument("--output")
    portfolio.set_defaults(func=_portfolio)

    select_maintenance = sub.add_parser("select-maintenance")
    select_maintenance.add_argument("--repository", required=True)
    select_maintenance.add_argument("--control", required=True, type=int)
    select_maintenance.add_argument(
        "--token-env",
        default="MAINTENANCE_AUDIT_TOKEN",
    )
    select_maintenance.add_argument("--observed-at")
    select_maintenance.add_argument("--output")
    select_maintenance.set_defaults(func=_select_maintenance)

    select_maintenance_portfolio = sub.add_parser(
        "select-maintenance-portfolio"
    )
    select_maintenance_portfolio.add_argument(
        "--token-env",
        default="MAINTENANCE_AUDIT_TOKEN",
    )
    select_maintenance_portfolio.add_argument(
        "--previous-repository",
    )
    select_maintenance_portfolio.add_argument("--observed-at")
    select_maintenance_portfolio.add_argument("--output")
    select_maintenance_portfolio.set_defaults(
        func=_select_maintenance_portfolio
    )

    sync_check = sub.add_parser("sync-check")
    sync_check.add_argument("--repository", required=True)
    sync_check.add_argument(
        "--control",
        required=True,
        type=int,
    )
    sync_check.add_argument(
        "--token-env",
        default="MAINTENANCE_SYNC_TOKEN",
    )
    sync_check.add_argument("--observed-at")
    sync_check.add_argument("--output")
    sync_check.add_argument(
        "--candidate-owner",
        help="exact currently registered Control candidate Issue ref; "
             "read/withdraw only this candidate, without rewriting Active Work",
    )
    sync_check.add_argument(
        "--apply",
        action="store_true",
        help="apply the single allowlisted Control projection repair",
    )
    sync_check.set_defaults(func=_sync_check)

    initial = sub.add_parser("plan-initial-supply")
    initial.add_argument("--review", required=True)
    initial.add_argument("--attempt-id", required=True)
    initial.add_argument("--token-env", default="MAINTENANCE_AUDIT_TOKEN")
    initial.add_argument("--output")
    initial.set_defaults(func=_plan_initial_supply)

    publish = sub.add_parser("publish-supply")
    publish.add_argument("--repository", required=True)
    publish.add_argument(
        "--control",
        required=True,
        type=int,
    )
    publish.add_argument("--owner", required=True)
    publish.add_argument(
        "--work-class",
        required=True,
        choices=(
            "audit",
            "triage",
            "sync-check",
            "quickfix",
            "implementation",
        ),
    )
    publish.add_argument("--attempt-id", required=True)
    publish.add_argument(
        "--token-env",
        default="MAINTENANCE_SUPPLY_TOKEN",
    )
    publish.add_argument("--observed-at")
    publish.add_argument("--initial-review-comment", type=int,
                         help="exact trusted structured #209 initial-review comment id")
    publish.add_argument("--initial-transition-comment", type=int,
                         help="exact #209 original publication transition; requires initial review")
    publish.add_argument("--initial-reconcile-operation-id",
                         help="exact unresolved journal operation ID; excludes review and transition")
    publish.add_argument("--output")
    publish.add_argument(
        "--apply",
        action="store_true",
        help="apply bounded existing-owner supply publication/withdrawal",
    )
    publish.set_defaults(func=_publish_supply)

    publish_maintenance = sub.add_parser("publish-maintenance")
    publish_maintenance.add_argument("--repository", required=True)
    publish_maintenance.add_argument("--control", required=True, type=int)
    publish_maintenance.add_argument("--attempt-id", required=True)
    publish_maintenance.add_argument("--expected-plan-sha256")
    publish_maintenance.add_argument(
        "--token-env",
        default="MAINTENANCE_SUPPLY_TOKEN",
    )
    publish_maintenance.add_argument("--observed-at")
    publish_maintenance.add_argument("--output")
    publish_maintenance.add_argument("--apply", action="store_true")
    publish_maintenance.set_defaults(func=_publish_maintenance)

    withdraw_maintenance = sub.add_parser("withdraw-maintenance")
    withdraw_maintenance.add_argument("--repository", required=True)
    withdraw_maintenance.add_argument("--control", required=True, type=int)
    withdraw_maintenance.add_argument("--attempt-id", required=True)
    withdraw_maintenance.add_argument(
        "--token-env",
        default="MAINTENANCE_SUPPLY_TOKEN",
    )
    withdraw_maintenance.add_argument("--observed-at")
    withdraw_maintenance.add_argument("--output")
    withdraw_maintenance.add_argument("--apply", action="store_true")
    withdraw_maintenance.set_defaults(func=_withdraw_maintenance)

    complete_maintenance = sub.add_parser("complete-maintenance")
    complete_maintenance.add_argument("--repository", required=True)
    complete_maintenance.add_argument("--control", required=True, type=int)
    complete_maintenance.add_argument(
        "--record-format", choices=("v1", "v2"), default="v1",
        help="v2 requires exact current source/catalog identity; workflow default remains v1",
    )
    complete_maintenance.add_argument("--run-id", required=True)
    complete_maintenance.add_argument("--lens", required=True)
    complete_maintenance.add_argument(
        "--result",
        required=True,
        choices=(
            "CLEAN",
            "FINDINGS",
            "RECONCILED",
            "BLOCKED",
            "SUPERSEDED",
            "NEEDS_REAUDIT",
        ),
    )
    complete_maintenance.add_argument(
        "--findings-summary",
        default="",
    )
    complete_maintenance.add_argument("--completed-at")
    complete_maintenance.add_argument("--next-eligibility-reason")
    complete_maintenance.add_argument(
        "--evidence-ref",
        action="append",
        default=[],
    )
    complete_maintenance.add_argument("--attempt-id", required=True)
    complete_maintenance.add_argument(
        "--token-env",
        default="MAINTENANCE_SUPPLY_TOKEN",
    )
    complete_maintenance.add_argument("--output")
    complete_maintenance.add_argument("--apply", action="store_true")
    complete_maintenance.set_defaults(func=_complete_maintenance)

    summarize = sub.add_parser("summarize")
    summarize.add_argument("--input", required=True)
    summarize.set_defaults(func=_summarize)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (
        GitHubReadError,
        AuditContractError,
        SyncCheckContractError,
        MaintenanceSupplyError,
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        error = {
            "schema_version": ERROR_SCHEMA,
            "error": type(exc).__name__,
            "message": str(exc),
        }
        expected = getattr(args, "expected_plan_sha256", None)
        if expected is not None:
            error["expected_maintenance_plan_sha256"] = expected
            error["publisher_attempt_id"] = getattr(args, "attempt_id", None)
        output = getattr(args, "output", None)
        _write(error, output)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
