#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.repository_bootstrap import (  # noqa: E402
    BootstrapContext,
    BootstrapError,
    BootstrapExecutor,
    GitHubApi,
    GitHubApiError,
    is_trusted_issue_author,
    normalize_request,
    parse_request_body,
)
from tools import github_issue_trust  # noqa: E402
from tools.reference_seed_handoff import encode_prepared_seed, decode_prepared_seed  # noqa: E402
from tools.reference_seed_provider import make_reference_seed_provider  # noqa: E402
from tools.reference_verify_native import prepared_reference_host, NativeVerifyError  # noqa: E402
import subprocess

DEVFLOW_REPOSITORY = "kinoko34077/devflow"
TITLE_PREFIX = "[REPO CREATE] "


class EventError(BootstrapError):
    pass


class StaleIssueSnapshotError(EventError):
    def __init__(self, message: str, current_issue: dict[str, Any]):
        super().__init__(message)
        self.current_issue = current_issue


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EventError(f"cannot read GitHub event JSON: {type(exc).__name__}") from exc
    if not isinstance(value, dict):
        raise EventError("GitHub event root must be an object")
    return value


def _event_path(value: str | None) -> Path:
    resolved = value or os.environ.get("GITHUB_EVENT_PATH")
    if not resolved:
        raise EventError("GITHUB_EVENT_PATH or --event is required")
    return Path(resolved)


def _event_identity(event: dict[str, Any]) -> tuple[dict[str, Any], str, int, str]:
    issue = event.get("issue")
    repository = event.get("repository")
    if not isinstance(issue, dict) or not isinstance(repository, dict):
        raise EventError("GitHub event must contain issue and repository objects")
    full_name = repository.get("full_name")
    if full_name != DEVFLOW_REPOSITORY:
        raise EventError("GitHub event repository identity does not match devflow")
    number = issue.get("number")
    if type(number) is not int or number <= 0:
        raise EventError("GitHub event Issue number is invalid")
    expected_url = f"https://github.com/{DEVFLOW_REPOSITORY}/issues/{number}"
    html_url = issue.get("html_url")
    if html_url != expected_url:
        raise EventError("GitHub event Issue URL does not match observed identity")
    return issue, full_name, number, expected_url


def _current_issue_snapshot(
    event: dict[str, Any],
    api: GitHubApi,
) -> tuple[dict[str, Any], str, int, str]:
    event_issue, repository, number, issue_url = _event_identity(event)
    try:
        current = api.get_issue(repository, number)
    except GitHubApiError as exc:
        raise EventError(f"current Issue revalidation failed: {exc}") from None
    current_number = current.get("number")
    current_id = current.get("id")
    event_id = event_issue.get("id")
    if (
        type(current_number) is not int
        or current_number <= 0
        or current_number != number
        or current.get("html_url") != issue_url
        or type(event_id) is not int
        or event_id <= 0
        or type(current_id) is not int
        or current_id <= 0
        or current_id != event_id
    ):
        raise EventError("current Issue identity does not match the triggering event")
    if current.get("state") != "open":
        raise StaleIssueSnapshotError("current Issue is closed", current)
    event_revision = event_issue.get("updated_at")
    if (
        not isinstance(event_revision, str)
        or not event_revision
        or current.get("updated_at") != event_revision
        or current.get("title") != event_issue.get("title")
        or current.get("body") != event_issue.get("body")
    ):
        raise StaleIssueSnapshotError(
            "current Issue revision differs from the triggering event snapshot",
            current,
        )
    return current, repository, number, issue_url


def _write_output(path: Path, values: dict[str, str]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise EventError(f"GitHub output {key} must be one line")
            handle.write(f"{key}={value}\n")


def _trusted_event_actor(event: dict[str, Any]) -> bool:
    return github_issue_trust.is_trusted_issue_event_actor(
        event,
        event_name=os.environ.get("DEVFLOW_EVENT_NAME", ""),
        actor_id=os.environ.get("DEVFLOW_EVENT_ACTOR_ID", ""),
        actor_login=os.environ.get("DEVFLOW_EVENT_ACTOR_LOGIN", ""),
        triggering_actor=os.environ.get("DEVFLOW_EVENT_TRIGGERING_ACTOR", ""),
        repository=os.environ.get("DEVFLOW_EVENT_REPOSITORY", ""),
        expected_repository=DEVFLOW_REPOSITORY,
    )


def admit_event(event_path: Path, github_output: Path) -> int:
    try:
        event = _load_json(event_path)
    except BootstrapError:
        event = {}
    admitted = _trusted_event_actor(event)
    _write_output(github_output, {"admitted": "true" if admitted else "false"})
    print("repository-bootstrap actor admission: " + ("ADMITTED" if admitted else "SKIPPED"))
    return 0


def _comment_validation_failure(
    repository: str,
    issue_number: int,
    message: str,
) -> None:
    token = os.environ.get("DEVFLOW_TOKEN", "")
    if not token:
        return
    api = GitHubApi(token)
    bounded = message.replace("\r", " ").replace("\n", " ")[:600]
    api.comment_issue(
        repository,
        issue_number,
        "Repository-Bootstrap-State: FAILED\n"
        "Stage: VALIDATION\n"
        "Safe-Retry: yes\n"
        "Created/Observed Resources:\n"
        "- none\n"
        f"Failure: {bounded}\n"
        "Next-Action: Correct this trusted `[REPO CREATE]` request and edit/reopen the Issue to retry.",
    )


def _comment_stale_snapshot_failure(
    repository: str,
    issue_number: int,
    message: str,
) -> None:
    token = os.environ.get("DEVFLOW_TOKEN", "")
    if not token:
        return
    api = GitHubApi(token)
    bounded = message.replace("\r", " ").replace("\n", " ")[:600]
    api.comment_issue(
        repository,
        issue_number,
        "Repository-Bootstrap-State: FAILED\n"
        "Stage: VALIDATION\n"
        "Safe-Retry: yes\n"
        "Created/Observed Resources:\n"
        "- none\n"
        f"Failure: {bounded}\n"
        "Next-Action: Edit or reopen this current trusted request to create a fresh Issue event. "
        "Re-running this stale event snapshot is expected to fail freshness checks.",
    )


def validate_event(event_path: Path, github_output: Path) -> int:
    try:
        event = _load_json(event_path)
        if not _trusted_event_actor(event):
            raise EventError("initiating actor is not allowlisted")
        event_issue, repository, number, _ = _event_identity(event)
    except BootstrapError as exc:
        _write_output(
            github_output,
            {"candidate": "false", "valid": "false", "authorized": "false", "repository_name": ""},
        )
        print(f"repository-bootstrap event ignored: {exc}", file=sys.stderr)
        return 0

    event_title = event_issue.get("title")
    if not isinstance(event_title, str) or not event_title.startswith(TITLE_PREFIX):
        _write_output(
            github_output,
            {"candidate": "false", "valid": "false", "authorized": "false", "repository_name": ""},
        )
        return 0

    try:
        devflow_token = os.environ.get("DEVFLOW_TOKEN", "")
        if not devflow_token:
            raise EventError("DEVFLOW_TOKEN is required to revalidate the current Issue")
        issue, repository, number, _ = _current_issue_snapshot(
            event,
            GitHubApi(devflow_token),
        )
    except StaleIssueSnapshotError as exc:
        if (
            isinstance(exc.current_issue.get("title"), str)
            and exc.current_issue["title"].startswith(TITLE_PREFIX)
            and is_trusted_issue_author(exc.current_issue)
        ):
            try:
                _comment_stale_snapshot_failure(repository, number, str(exc))
            except Exception as comment_exc:
                print(
                    f"repository-bootstrap stale-snapshot comment could not be recorded: {type(comment_exc).__name__}",
                    file=sys.stderr,
                )
        _write_output(
            github_output,
            {"candidate": "false", "valid": "false", "authorized": "false", "repository_name": ""},
        )
        print(f"repository-bootstrap event ignored: {exc}", file=sys.stderr)
        return 0
    except BootstrapError as exc:
        _write_output(
            github_output,
            {"candidate": "false", "valid": "false", "authorized": "false", "repository_name": ""},
        )
        print(f"repository-bootstrap event ignored: {exc}", file=sys.stderr)
        return 0

    title = issue.get("title")
    if not isinstance(title, str) or not title.startswith(TITLE_PREFIX):
        _write_output(
            github_output,
            {"candidate": "false", "valid": "false", "authorized": "false", "repository_name": ""},
        )
        return 0

    authorized = is_trusted_issue_author(issue)
    if not authorized:
        _write_output(
            github_output,
            {"candidate": "true", "valid": "false", "authorized": "false", "repository_name": ""},
        )
        print("repository-bootstrap request author is not trusted", file=sys.stderr)
        return 0

    try:
        body = issue.get("body")
        raw = parse_request_body(body if isinstance(body, str) else "")
        request = normalize_request(raw, title)
    except BootstrapError as exc:
        _write_output(
            github_output,
            {"candidate": "true", "valid": "false", "authorized": "true", "repository_name": ""},
        )
        try:
            _comment_validation_failure(repository, number, str(exc))
        except Exception as comment_exc:
            print(
                f"repository-bootstrap validation failure comment could not be recorded: {type(comment_exc).__name__}",
                file=sys.stderr,
            )
        print(f"repository-bootstrap request invalid: {exc}", file=sys.stderr)
        return 0

    _write_output(
        github_output,
        {
            "candidate": "true",
            "valid": "true",
            "authorized": "true",
            "repository_name": request.repository.name,
            **({"reference_base": "true"} if request.reference_base is not None else {}),
        },
    )
    print(f"validated repository-bootstrap request for {request.repository.full_name}")
    return 0


def _record_missing_credential(
    repository: str,
    issue_number: int,
    token: str,
) -> None:
    if not token:
        return
    api = GitHubApi(token)
    api.comment_issue(
        repository,
        issue_number,
        "Repository-Bootstrap-State: FAILED\n"
        "Stage: VALIDATION\n"
        "Safe-Retry: after-human-decision\n"
        "Created/Observed Resources:\n"
        "- none\n"
        "Failure: approved repository bootstrap credential is not configured\n"
        "Next-Action: Human authorization is required before creating/configuring `REPOSITORY_BOOTSTRAP_TOKEN` or changing credential/permission state.",
    )


def _bootstrap_context(issue, repository, number, issue_url) -> BootstrapContext:
    return BootstrapContext(
        request_ref=f"{repository}#{number}",
        request_url=issue_url,
        devflow_repo=repository,
        request_issue_number=number,
        request_title=issue["title"],
        author_association=str(issue.get("author_association") or ""),
        author=issue.get("user") if isinstance(issue.get("user"), dict) else {},
        devflow_sha=os.environ.get("GITHUB_SHA", ""),
    )


def prepare_reference_event(event_path: Path, github_output: Path) -> int:
    """Only the read-only job may execute the admitted host and prepare data."""
    event = _load_json(event_path)
    if not _trusted_event_actor(event) or "REPOSITORY_BOOTSTRAP_TOKEN" in os.environ:
        raise EventError("read-only reference preparation context required")
    read_token = os.environ.get("DEVFLOW_TOKEN", "")
    if not read_token:
        raise EventError("read-only DEVFLOW_TOKEN is required")
    api = GitHubApi(read_token)
    issue, repository, number, issue_url = _current_issue_snapshot(event, api)
    if not is_trusted_issue_author(issue) or not issue["title"].startswith(TITLE_PREFIX):
        raise EventError("reference preparation requires a trusted request")
    request = normalize_request(parse_request_body(issue["body"]), issue["title"])
    if request.reference_base is None:
        raise EventError("reference preparation requires explicit adoption")
    context = _bootstrap_context(issue, repository, number, issue_url)
    try:
        with prepared_reference_host(dict(os.environ), for_seed=True) as (
            _run, pwsh, base, _staged, clean, _consumer, _pin, _host_sha, _digest, _engine
        ):
            provider = make_reference_seed_provider(
                pwsh, base / "project/src/reference-cli.ps1", host_env=clean,
                timeout_seconds=180,
            )
            files = provider(request, context)
        # An edit/close/identity change while the host ran invalidates all data.
        current, _, _, _ = _current_issue_snapshot(event, api)
        if not is_trusted_issue_author(current):
            raise EventError("reference request author changed")
        packet = encode_prepared_seed(request, current, os.environ, files)
    except (NativeVerifyError, OSError, ValueError, KeyError, TypeError,
            subprocess.SubprocessError):
        raise EventError("trusted reference preparation failed; no repository created") from None
    _write_output(github_output, {"packet": packet})
    print("reference seed prepared for current native run")
    return 0


def execute_event(event_path: Path) -> int:
    event = _load_json(event_path)
    if not _trusted_event_actor(event):
        raise EventError("execute-event initiating actor is not allowlisted")

    devflow_token = os.environ.get("DEVFLOW_TOKEN", "")
    if not devflow_token:
        raise EventError("DEVFLOW_TOKEN is required to revalidate the current Issue")
    devflow_api = GitHubApi(devflow_token)
    issue, repository, number, issue_url = _current_issue_snapshot(event, devflow_api)
    title = issue.get("title")
    body = issue.get("body")
    if not isinstance(title, str) or not title.startswith(TITLE_PREFIX):
        raise EventError("execute-event requires a [REPO CREATE] Issue")
    if not is_trusted_issue_author(issue):
        raise EventError("execute-event request author is not trusted")
    raw = parse_request_body(body if isinstance(body, str) else "")
    request = normalize_request(raw, title)

    # Recheck after parsing and immediately before accessing the external
    # repository-creation credential. An old rerun snapshot must not provision.
    issue, repository, number, issue_url = _current_issue_snapshot(event, devflow_api)
    if not is_trusted_issue_author(issue):
        raise EventError("execute-event request author is not trusted after final Issue revalidation")
    prepared = None
    if request.reference_base is not None:
        prepared = decode_prepared_seed(
            request, issue, os.environ, os.environ.get("REFERENCE_SEED_PACKET", ""))
    elif os.environ.get("REFERENCE_SEED_PACKET"):
        raise EventError("unexpected prepared seed for legacy request")
    context = _bootstrap_context(issue, repository, number, issue_url)
    bootstrap_token = os.environ.get("REPOSITORY_BOOTSTRAP_TOKEN", "")
    if not bootstrap_token:
        _record_missing_credential(repository, number, devflow_token)
        raise EventError("approved REPOSITORY_BOOTSTRAP_TOKEN is not configured")

    result = BootstrapExecutor(
        GitHubApi(bootstrap_token),
        devflow_api,
        **({"reference_seed_provider": lambda _req, _ctx: prepared} if prepared is not None else {}),
    ).execute(request, context)
    print(json.dumps(asdict(result), ensure_ascii=False, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="devflow repository-bootstrap.v1 event runner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    admit = subparsers.add_parser("admit-event")
    admit.add_argument("--event", help="GitHub event JSON path; defaults to GITHUB_EVENT_PATH")
    admit.add_argument("--github-output", required=True, help="GitHub Actions output file")

    validate = subparsers.add_parser("validate-event")
    validate.add_argument("--event", help="GitHub event JSON path; defaults to GITHUB_EVENT_PATH")
    validate.add_argument("--github-output", required=True, help="GitHub Actions output file")

    prepare = subparsers.add_parser("prepare-reference-event")
    prepare.add_argument("--event", help="GitHub event JSON path; defaults to GITHUB_EVENT_PATH")
    prepare.add_argument("--github-output", required=True, help="GitHub Actions output file")

    execute = subparsers.add_parser("execute-event")
    execute.add_argument("--event", help="GitHub event JSON path; defaults to GITHUB_EVENT_PATH")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        event_path = _event_path(args.event)
        if args.command == "admit-event":
            return admit_event(event_path, Path(args.github_output))
        if args.command == "validate-event":
            return validate_event(event_path, Path(args.github_output))
        if args.command == "prepare-reference-event":
            return prepare_reference_event(event_path, Path(args.github_output))
        if args.command == "execute-event":
            return execute_event(event_path)
        raise EventError(f"unknown command: {args.command}")
    except BootstrapError as exc:
        print(f"repository-bootstrap error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
