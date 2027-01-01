from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any, Mapping


ADMISSION_SCHEMA_VERSION = 1
PORTFOLIO_SCHEMA_VERSION = "execution-portfolio-metadata.v1"
SUPPLY_SCHEMA_VERSION = "maintenance-existing-owner-supply.v1"
CATALOG_SUPPLY_SCHEMA_VERSION = "maintenance-catalog-supply.v1"
CANDIDATE_BEGIN = "<!-- DEVFLOW_EXECUTION_CANDIDATES_V1_BEGIN -->"
CANDIDATE_END = "<!-- DEVFLOW_EXECUTION_CANDIDATES_V1_END -->"
PORTFOLIO_BEGIN = "<!-- DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1_BEGIN -->"
PORTFOLIO_END = "<!-- DEVFLOW_EXECUTION_PORTFOLIO_METADATA_V1_END -->"
_ALLOWED_WORK_CLASSES = frozenset(
    {"audit", "triage", "sync-check", "quickfix", "implementation"}
)
_SHA_PREFIX = "sha256:"
_CONFLICT_KEY = re.compile(
    r"^(repo:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|"
    r"component:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:[A-Za-z0-9_.:/-]+|"
    r"path-group:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:[A-Za-z0-9_.:/-]+|"
    r"(contract|schema|workflow):[A-Za-z0-9_.:/-]+)$"
)


class MaintenanceSupplyError(ValueError):
    pass


def _mapping(value: object, field: str) -> dict[str, Any]:
    if is_dataclass(value):
        value = asdict(value)
    if not isinstance(value, dict):
        raise MaintenanceSupplyError(f"{field} must be an object")
    return dict(value)


def _string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise MaintenanceSupplyError(f"{field} must be a non-empty string")
    return value


def _sha(value: object, field: str) -> str:
    text = _string(value, field)
    if (
        not text.startswith(_SHA_PREFIX)
        or len(text) != len(_SHA_PREFIX) + 64
        or any(ch not in "0123456789abcdef" for ch in text[len(_SHA_PREFIX):])
    ):
        raise MaintenanceSupplyError(f"{field} must be canonical sha256")
    return text


def _bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise MaintenanceSupplyError(f"{field} must be boolean")
    return value


def _timestamp(value: object, field: str) -> datetime:
    text = _string(value, field)
    if not text.endswith("Z"):
        raise MaintenanceSupplyError(f"{field} must be RFC3339 UTC")
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise MaintenanceSupplyError(
            f"{field} must be RFC3339 UTC"
        ) from exc


def _canonical_hash(value: object) -> str:
    raw = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return _SHA_PREFIX + hashlib.sha256(raw).hexdigest()


def _gated(*sources: Mapping[str, Any]) -> bool:
    for source in sources:
        for field in (
            "human_gate",
            "reviewer_gate",
            "external_wait",
            "security_gate",
        ):
            if field in source and _bool(source[field], field):
                return True
    return False


def _candidate_fingerprint(admission: Mapping[str, Any]) -> str:
    # Must be byte-for-byte compatible with
    # execution-coordinator.ranking.candidate_fingerprint(ClaimCandidate).
    roles = admission.get("roles")
    if (
        not isinstance(roles, list)
        or len(roles) != 1
        or not isinstance(roles[0], dict)
        or roles[0].get("role") != "implementer"
    ):
        raise MaintenanceSupplyError(
            "maintenance supply requires exactly one implementer role"
        )
    payload = {
        "task": admission["task"],
        "role": "implementer",
        "entry_ref": admission["entry_ref"],
        "conflict_keys": admission["conflict_keys"],
        "scope_ready": admission["scope_ready"],
        "blocked": admission["blocked"],
        "requires_user_confirmation": admission[
            "requires_user_confirmation"
        ],
    }
    raw = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return _SHA_PREFIX + hashlib.sha256(raw).hexdigest()


def build_existing_owner_candidate(
    decision: object,
    owner_snapshot: object,
    control_snapshot: object,
) -> dict[str, object] | None:
    decision_map = _mapping(decision, "decision")
    owner = _mapping(owner_snapshot, "owner_snapshot")
    control = _mapping(control_snapshot, "control_snapshot")

    action = decision_map.get("action")
    if action not in {"PUBLISH_EXISTING_OWNER", "PLAN_SYNC_CHECK"}:
        return None
    owner_ref = decision_map.get("owner_ref")
    if owner_ref is None:
        return None
    owner_ref = _string(owner_ref, "decision.owner_ref")
    work_class = _string(
        decision_map.get("work_class"),
        "decision.work_class",
    )
    if work_class not in _ALLOWED_WORK_CLASSES:
        return None

    repository = _string(
        control.get("repository"),
        "control_snapshot.repository",
    )
    control_ref = _string(
        control.get("control_ref"),
        "control_snapshot.control_ref",
    )
    if owner.get("repository") != repository:
        return None
    if owner.get("task_ref") != owner_ref:
        return None
    if not owner_ref.startswith(repository + "#"):
        return None

    if control.get("trusted") is not True:
        return None
    if control.get("repository_state") != "ACTIVE":
        return None
    if owner.get("trusted") is not True:
        return None
    if owner.get("is_pull_request") is not False:
        return None
    if str(owner.get("state") or "").upper() != "OPEN":
        return None
    if owner.get("work_status") != "READY_FOR_IMPLEMENTATION":
        return None
    if owner.get("scope_ready") is not True:
        return None
    if owner.get("blocked") is not False:
        return None
    if owner.get("requires_user_confirmation") is not False:
        return None
    if _gated(control, owner):
        return None

    body_sha = _sha(
        owner.get("body_sha256"),
        "owner_snapshot.body_sha256",
    )
    expected_body_sha = control.get("expected_owner_body_sha256")
    if expected_body_sha is not None:
        if _sha(
            expected_body_sha,
            "control_snapshot.expected_owner_body_sha256",
        ) != body_sha:
            return None

    observed_at = _string(
        control.get("observed_at"),
        "control_snapshot.observed_at",
    )
    fresh_until = _string(
        control.get("fresh_until"),
        "control_snapshot.fresh_until",
    )
    if _timestamp(fresh_until, "control_snapshot.fresh_until") <= _timestamp(
        observed_at,
        "control_snapshot.observed_at",
    ):
        return None
    publisher_attempt = _string(
        control.get("publisher_execution_attempt_id"),
        "control_snapshot.publisher_execution_attempt_id",
    )

    entry_ref = _string(owner.get("entry_ref"), "owner_snapshot.entry_ref")
    expected_entry = (
        "https://github.com/"
        + owner_ref.rsplit("#", 1)[0]
        + "/issues/"
        + owner_ref.rsplit("#", 1)[1]
    )
    if entry_ref != expected_entry:
        return None

    conflict_keys_value = owner.get("conflict_keys", ())
    if not isinstance(conflict_keys_value, (list, tuple)) or not all(
        isinstance(item, str) and item
        for item in conflict_keys_value
    ):
        raise MaintenanceSupplyError(
            "owner_snapshot.conflict_keys must be an array of strings"
        )
    conflict_keys = sorted(set(conflict_keys_value))
    if len(conflict_keys) != len(conflict_keys_value):
        return None
    if any(_CONFLICT_KEY.fullmatch(item) is None for item in conflict_keys):
        return None

    admission: dict[str, object] = {
        "task": owner_ref,
        "task_body_sha256": body_sha,
        "task_work_status": "READY_FOR_IMPLEMENTATION",
        "entry_ref": entry_ref,
        "scope_ready": True,
        "blocked": False,
        "requires_user_confirmation": False,
        "conflict_keys": conflict_keys,
        "roles": [
            {
                "role": "implementer",
                "next_action_tag": "IMPLEMENT",
            }
        ],
    }
    work_order_ref = owner.get("work_order_ref")
    if work_order_ref is not None:
        admission["work_order_ref"] = _string(
            work_order_ref,
            "owner_snapshot.work_order_ref",
        )

    fingerprint = _candidate_fingerprint(admission)
    required_capabilities = owner.get("required_capabilities", ())
    required_environment = owner.get("required_environment", ())
    for value, field in (
        (required_capabilities, "required_capabilities"),
        (required_environment, "required_environment"),
    ):
        if not isinstance(value, (list, tuple)) or not all(
            isinstance(item, str) and item for item in value
        ):
            raise MaintenanceSupplyError(
                f"owner_snapshot.{field} must be an array of strings"
            )

    portfolio: dict[str, object] = {
        "task": owner_ref,
        "role": "implementer",
        "work_class": work_class,
        "task_body_sha256": body_sha,
        "candidate_fingerprint": fingerprint,
        "controller_urgency": None,
        "dependency_ready": True,
        "dependency_order": 0,
        "readiness_class": "IMPLEMENT",
        "ready_at": None,
        "required_capabilities": sorted(set(required_capabilities)),
        "required_environment": sorted(set(required_environment)),
        "observed_at": observed_at,
        "fresh_until": fresh_until,
    }

    logical = {
        "repository": repository,
        "control_ref": control_ref,
        "admission": admission,
        "work_class": work_class,
        "required_capabilities": portfolio["required_capabilities"],
        "required_environment": portfolio["required_environment"],
    }
    publication_id = _canonical_hash(logical)

    return {
        "schema_version": SUPPLY_SCHEMA_VERSION,
        "publication_id": publication_id,
        "repository": repository,
        "control_ref": control_ref,
        "candidate_fingerprint": fingerprint,
        "admission": admission,
        "portfolio": portfolio,
        "publisher_execution_attempt_id": publisher_attempt,
    }


def _supply_task(value: Mapping[str, Any]) -> str | None:
    admission = value.get("admission")
    if not isinstance(admission, dict):
        return None
    task = admission.get("task")
    return task if isinstance(task, str) else None


def reconcile_existing_owner_supply(
    existing_projection: object,
    desired_candidate: object,
    *,
    task_ref: str | None = None,
) -> dict[str, object]:
    if not isinstance(existing_projection, list):
        raise MaintenanceSupplyError(
            "existing_projection must be an array"
        )
    existing: list[dict[str, Any]] = []
    for item in existing_projection:
        existing.append(_mapping(item, "existing supply"))

    desired: dict[str, Any] | None
    if desired_candidate is None:
        desired = None
    else:
        desired = _mapping(desired_candidate, "desired_candidate")

    target = task_ref
    if desired is not None:
        target = _supply_task(desired)
    if target is None:
        raise MaintenanceSupplyError(
            "task_ref is required when desired_candidate is null"
        )

    active: list[dict[str, Any]] = []
    superseded: list[str] = []
    matched_same = False
    desired_id = (
        _sha(desired.get("publication_id"), "desired publication_id")
        if desired is not None
        else None
    )

    for item in existing:
        if _supply_task(item) != target:
            active.append(item)
            continue
        item_id = _sha(
            item.get("publication_id"),
            "existing publication_id",
        )
        if desired_id is not None and item_id == desired_id:
            if not matched_same:
                active.append(item)
                matched_same = True
            continue
        superseded.append(item_id)

    if desired is not None and not matched_same:
        active.append(desired)

    active.sort(
        key=lambda item: (
            str(item.get("repository") or ""),
            str(_supply_task(item) or ""),
            str(item.get("publication_id") or ""),
        )
    )
    return {
        "active": active,
        "superseded_ids": sorted(set(superseded)),
    }


def published_by_attempt(
    supply: object,
    execution_attempt_id: str,
) -> bool:
    value = _mapping(supply, "supply")
    return (
        value.get("publisher_execution_attempt_id")
        == execution_attempt_id
    )


def _parse_projection_block(
    body: str,
    *,
    start_marker: str,
    end_marker: str,
    repository: str,
    control_ref: str,
    schema_version: object,
    array_key: str,
) -> tuple[dict[str, Any], int, int]:
    if body.count(start_marker) != 1 or body.count(end_marker) != 1:
        raise MaintenanceSupplyError(
            "Control projection block is missing or ambiguous"
        )
    start = body.index(start_marker) + len(start_marker)
    end = body.index(end_marker)
    if end <= start:
        raise MaintenanceSupplyError(
            "Control projection markers are out of order"
        )
    payload = body[start:end].strip()
    try:
        value = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise MaintenanceSupplyError(
            "Control projection contains invalid JSON"
        ) from exc
    if not isinstance(value, dict):
        raise MaintenanceSupplyError(
            "Control projection must be an object"
        )
    if set(value) != {
        "schema_version",
        "source_ref",
        "repository",
        array_key,
    }:
        raise MaintenanceSupplyError(
            "Control projection contains unsupported outer fields"
        )
    if (type(value.get("schema_version")) is not type(schema_version)
            or value.get("schema_version") != schema_version):
        raise MaintenanceSupplyError(
            "Control projection schema version mismatch"
        )
    if value.get("source_ref") != control_ref:
        raise MaintenanceSupplyError(
            "Control projection source_ref mismatch"
        )
    if value.get("repository") != repository:
        raise MaintenanceSupplyError(
            "Control projection repository mismatch"
        )
    if not isinstance(value.get(array_key), list):
        raise MaintenanceSupplyError(
            f"Control projection {array_key} must be an array"
        )
    return value, start, end


def observe_published_admissions(
    body: str, *, repository: str, control_ref: str,
) -> list[dict[str, Any]] | None:
    """Read only the existing Control candidate publication, with one validator.

    None means no accepted source projection; [] means an explicit, validated
    empty publication. This is NOT current worker eligibility or runtime Claim.
    """
    if not isinstance(body, str):
        raise MaintenanceSupplyError("Control body must be a string")
    # Missing marker is a missing supply observation, not a proof of zero work.
    if CANDIDATE_BEGIN not in body and CANDIDATE_END not in body:
        return None
    projection, _start, _end = _parse_projection_block(
        body, start_marker=CANDIDATE_BEGIN,
        end_marker=CANDIDATE_END, repository=repository,
        control_ref=control_ref, schema_version=ADMISSION_SCHEMA_VERSION,
        array_key="candidates",
    )
    result: list[dict[str, Any]] = []
    for item in projection["candidates"]:
        if not isinstance(item, dict):
            raise MaintenanceSupplyError("candidate projection entries must be objects")
        task = item.get("task")
        if not isinstance(task, str) or not task.startswith(repository + "#"):
            raise MaintenanceSupplyError("candidate task does not belong to repository")
        checked = extract_existing_admission(
            body, repository=repository, control_ref=control_ref, task_ref=task,
        )
        if checked is None:
            raise MaintenanceSupplyError("candidate projection lost an original task")
        result.append(checked)
    return result



def reject_initial_portfolio_origin(body: str, *, repository: str, control_ref: str) -> None:
    """Ordinary readers/writers may not downgrade an initial-origin projection."""
    from .marker_json import parse_json_object_block
    try:
        raw = parse_json_object_block(body, PORTFOLIO_BEGIN, PORTFOLIO_END,
                                      label="Control portfolio projection")
    except ValueError as exc:
        raise MaintenanceSupplyError(str(exc)) from exc
    if raw is None:
        return
    portfolio, _, _ = _parse_projection_block(
        body, start_marker=PORTFOLIO_BEGIN, end_marker=PORTFOLIO_END,
        repository=repository, control_ref=control_ref,
        schema_version=PORTFOLIO_SCHEMA_VERSION, array_key="entries")
    if not all(isinstance(item, dict) for item in portfolio["entries"]):
        raise MaintenanceSupplyError("portfolio projection entries must be objects")
    if any("initial_publication_id" in item for item in portfolio["entries"]):
        raise MaintenanceSupplyError("initial origin requires explicit reviewed retirement")

def extract_existing_admission(
    body: str,
    *,
    repository: str,
    control_ref: str,
    task_ref: str,
) -> dict[str, Any] | None:
    if not isinstance(body, str):
        raise MaintenanceSupplyError("Control body must be a string")
    repository = _string(repository, "repository")
    control_ref = _string(control_ref, "control_ref")
    task_ref = _string(task_ref, "task_ref")
    if not task_ref.startswith(repository + "#"):
        raise MaintenanceSupplyError(
            "task_ref must belong to the projected repository"
        )

    projection, _start, _end = _parse_projection_block(
        body,
        start_marker=CANDIDATE_BEGIN,
        end_marker=CANDIDATE_END,
        repository=repository,
        control_ref=control_ref,
        schema_version=ADMISSION_SCHEMA_VERSION,
        array_key="candidates",
    )
    candidates = projection["candidates"]
    allowed = {
        "task",
        "task_body_sha256",
        "task_work_status",
        "entry_ref",
        "scope_ready",
        "blocked",
        "requires_user_confirmation",
        "conflict_keys",
        "work_order_ref",
        "roles",
    }
    required = {
        "task",
        "task_body_sha256",
        "task_work_status",
        "entry_ref",
        "scope_ready",
        "blocked",
        "requires_user_confirmation",
        "roles",
    }
    seen: set[str] = set()
    matched: dict[str, Any] | None = None
    for item in candidates:
        if not isinstance(item, dict):
            raise MaintenanceSupplyError(
                "candidate projection entries must be objects"
            )
        unknown = set(item) - allowed
        missing = required - set(item)
        if unknown or missing:
            raise MaintenanceSupplyError(
                "candidate projection has unsupported or missing fields"
            )
        task = _string(item.get("task"), "candidate.task")
        if task in seen:
            raise MaintenanceSupplyError(
                "candidate projection contains duplicate task envelopes"
            )
        seen.add(task)
        _sha(
            item.get("task_body_sha256"),
            "candidate.task_body_sha256",
        )
        _string(
            item.get("task_work_status"),
            "candidate.task_work_status",
        )
        entry_ref = _string(
            item.get("entry_ref"),
            "candidate.entry_ref",
        )
        issue_number = task.rsplit("#", 1)[1]
        expected_entry = (
            "https://github.com/"
            + task.rsplit("#", 1)[0]
            + "/issues/"
            + issue_number
        )
        if entry_ref != expected_entry:
            raise MaintenanceSupplyError(
                "candidate entry_ref does not identify the exact task"
            )
        for field in (
            "scope_ready",
            "blocked",
            "requires_user_confirmation",
        ):
            _bool(item.get(field), f"candidate.{field}")

        conflict_keys = item.get("conflict_keys", [])
        if not isinstance(conflict_keys, list) or not all(
            isinstance(value, str) and value
            for value in conflict_keys
        ):
            raise MaintenanceSupplyError(
                "candidate conflict_keys must be an array of strings"
            )
        if len(conflict_keys) != len(set(conflict_keys)):
            raise MaintenanceSupplyError(
                "candidate conflict_keys must be unique"
            )
        if "work_order_ref" in item:
            _string(
                item.get("work_order_ref"),
                "candidate.work_order_ref",
            )

        roles = item.get("roles")
        if not isinstance(roles, list) or not roles:
            raise MaintenanceSupplyError(
                "candidate roles must be a non-empty array"
            )
        role_names: list[str] = []
        for role in roles:
            if not isinstance(role, dict) or set(role) != {
                "role",
                "next_action_tag",
            }:
                raise MaintenanceSupplyError(
                    "candidate role entry is malformed"
                )
            role_name = _string(
                role.get("role"),
                "candidate.role",
            )
            _string(
                role.get("next_action_tag"),
                "candidate.next_action_tag",
            )
            role_names.append(role_name)
        if len(role_names) != len(set(role_names)):
            raise MaintenanceSupplyError(
                "candidate roles must be unique"
            )

        if task == task_ref:
            matched = dict(item)

    reject_initial_portfolio_origin(body, repository=repository, control_ref=control_ref)
    return matched


def _replace_projection_payload(
    body: str,
    *,
    start: int,
    end: int,
    value: dict[str, Any],
) -> str:
    payload = (
        "\n"
        + json.dumps(
            value,
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    return body[:start] + payload + body[end:]


def reconcile_control_projection_body(
    body: str,
    desired_supply: object,
    *,
    task_ref: str,
) -> tuple[str, bool]:
    if not isinstance(body, str):
        raise MaintenanceSupplyError("Control body must be a string")
    task_ref = _string(task_ref, "task_ref")

    supply: dict[str, Any] | None
    if desired_supply is None:
        supply = None
        repository = task_ref.rsplit("#", 1)[0]
        control_ref = None
    else:
        supply = _mapping(desired_supply, "desired_supply")
        repository = _string(
            supply.get("repository"),
            "desired_supply.repository",
        )
        control_ref = _string(
            supply.get("control_ref"),
            "desired_supply.control_ref",
        )
        if _supply_task(supply) != task_ref:
            raise MaintenanceSupplyError(
                "desired supply task does not match task_ref"
            )

    if control_ref is None:
        # Withdrawal still validates the existing block identities and derives
        # the exact Control reference from the admission block.
        if body.count(CANDIDATE_BEGIN) != 1:
            raise MaintenanceSupplyError(
                "candidate projection block is missing or ambiguous"
            )
        start = body.index(CANDIDATE_BEGIN) + len(CANDIDATE_BEGIN)
        end = body.index(CANDIDATE_END)
        try:
            existing_outer = json.loads(body[start:end].strip())
        except json.JSONDecodeError as exc:
            raise MaintenanceSupplyError(
                "candidate projection contains invalid JSON"
            ) from exc
        if not isinstance(existing_outer, dict):
            raise MaintenanceSupplyError(
                "candidate projection must be an object"
            )
        control_ref = _string(
            existing_outer.get("source_ref"),
            "candidate projection source_ref",
        )
        if existing_outer.get("repository") != repository:
            raise MaintenanceSupplyError(
                "candidate projection repository mismatch"
            )

    candidate, cstart, cend = _parse_projection_block(
        body,
        start_marker=CANDIDATE_BEGIN,
        end_marker=CANDIDATE_END,
        repository=repository,
        control_ref=control_ref,
        schema_version=ADMISSION_SCHEMA_VERSION,
        array_key="candidates",
    )
    candidates = candidate["candidates"]
    if not all(isinstance(item, dict) for item in candidates):
        raise MaintenanceSupplyError(
            "candidate projection entries must be objects"
        )
    if any("initial_review_binding" in item for item in candidates):
        raise MaintenanceSupplyError("initial origin requires explicit reviewed retirement")
    reject_initial_portfolio_origin(body, repository=repository, control_ref=control_ref)
    candidate_tasks = [
        item.get("task") for item in candidates
    ]
    if not all(isinstance(item, str) and item for item in candidate_tasks):
        raise MaintenanceSupplyError(
            "candidate projection task is malformed"
        )
    if len(set(candidate_tasks)) != len(candidate_tasks):
        raise MaintenanceSupplyError(
            "candidate projection contains duplicate task envelopes"
        )
    existing_matches = [
        dict(item)
        for item in candidates
        if item.get("task") == task_ref
    ]
    next_candidates = [
        dict(item)
        for item in candidates
        if item.get("task") != task_ref
    ]
    if supply is not None:
        admission = supply.get("admission")
        if not isinstance(admission, dict):
            raise MaintenanceSupplyError(
                "desired supply admission is missing"
            )
        if len(existing_matches) != 1:
            raise MaintenanceSupplyError(
                "supply publication cannot manufacture a missing candidate admission"
            )
        if existing_matches[0] != admission:
            raise MaintenanceSupplyError(
                "desired supply admission must match the existing exact candidate projection"
            )
        next_candidates.append(existing_matches[0])
    next_candidates.sort(key=lambda item: str(item.get("task") or ""))
    candidate["candidates"] = next_candidates
    edited = _replace_projection_payload(
        body,
        start=cstart,
        end=cend,
        value=candidate,
    )

    portfolio, pstart, pend = _parse_projection_block(
        edited,
        start_marker=PORTFOLIO_BEGIN,
        end_marker=PORTFOLIO_END,
        repository=repository,
        control_ref=control_ref,
        schema_version=PORTFOLIO_SCHEMA_VERSION,
        array_key="entries",
    )
    entries = portfolio["entries"]
    if not all(isinstance(item, dict) for item in entries):
        raise MaintenanceSupplyError(
            "portfolio projection entries must be objects"
        )
    keys = [
        (item.get("task"), item.get("role"))
        for item in entries
    ]
    if not all(
        isinstance(task, str)
        and task
        and isinstance(role, str)
        and role
        for task, role in keys
    ):
        raise MaintenanceSupplyError(
            "portfolio projection identity is malformed"
        )
    if len(set(keys)) != len(keys):
        raise MaintenanceSupplyError(
            "portfolio projection contains duplicate task/role entries"
        )
    next_entries = [
        dict(item)
        for item in entries
        if item.get("task") != task_ref
    ]
    if supply is not None:
        metadata = supply.get("portfolio")
        if not isinstance(metadata, dict):
            raise MaintenanceSupplyError(
                "desired supply portfolio metadata is missing"
            )
        next_entries.append(dict(metadata))
    next_entries.sort(
        key=lambda item: (
            str(item.get("task") or ""),
            str(item.get("role") or ""),
        )
    )
    portfolio["entries"] = next_entries
    final = _replace_projection_payload(
        edited,
        start=pstart,
        end=pend,
        value=portfolio,
    )
    return final, final != body


def control_manual_sha256(body: str, repository: str, control_ref: str) -> str:
    """Exact nonprojection source digest; only canonical blocks may be excluded."""
    from .marker_json import marker_bounds, parse_json_object_block
    from .repository_projection_cache import parse_cached_projection
    from .human_portfolio_cache import parse_cached_human_portfolio
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    spans = []
    pairs = (
        (CANDIDATE_BEGIN, CANDIDATE_END, ADMISSION_SCHEMA_VERSION, "candidates"),
        (PORTFOLIO_BEGIN, PORTFOLIO_END, PORTFOLIO_SCHEMA_VERSION, "entries"),
        ("<!-- DEVFLOW_REPOSITORY_PROJECTION_V1_BEGIN -->", "<!-- DEVFLOW_REPOSITORY_PROJECTION_V1_END -->", None, None),
        ("<!-- DEVFLOW_HUMAN_PORTFOLIO_V1_BEGIN -->", "<!-- DEVFLOW_HUMAN_PORTFOLIO_V1_END -->", None, None),
    )
    for i, (begin, end, version, key) in enumerate(pairs):
        bounds = marker_bounds(text, begin, end, label="Control generated projection")
        if bounds is None:
            continue
        start, stop = bounds[0], bounds[1] + len(end)
        if ((start and text[start-1] != "\n")
                or text[start+len(begin):start+len(begin)+1] != "\n"
                or text[bounds[1]-1:bounds[1]] != "\n"
                or (stop<len(text) and text[stop]!="\n")):
            raise MaintenanceSupplyError("Control generated marker not standalone")
        if i < 2:
            parse_json_object_block(text, begin, end, label="Control supply projection")
            _parse_projection_block(text, start_marker=begin, end_marker=end,
                repository=repository, control_ref=control_ref, schema_version=version,
                array_key=key)
        elif i == 2:
            parse_cached_projection(text, repository)
        else:
            parse_cached_human_portfolio(text, repository)
        spans.append((start, stop))
    spans.sort()
    previous = 0
    kept = []
    for start, stop in spans:
        if start < previous:
            raise MaintenanceSupplyError("overlapping Control generated projections")
        kept.append(text[previous:start])
        previous = stop
    kept.append(text[previous:])
    # Normalize only blank lines at removed-block seams; preserve interior
    # whitespace, line indentation and manual content exactly.
    stable = "\n\n".join(part.strip("\n") for part in kept if part.strip("\n"))
    return _SHA_PREFIX + hashlib.sha256(stable.encode("utf-8")).hexdigest()


_INITIAL_REVIEW_FIELDS = {
    "repository", "control_ref", "task_ref", "owner_body_sha256",
    "control_body_sha256", "control_manual_sha256", "work_class", "required_capabilities",
    "required_environment", "conflict_keys", "dependency_ready",
    "conflict_clear", "human_gate", "reviewer_gate", "external_wait",
    "security_gate", "reviewed_at", "review_ref", "reviewed_scope",
    "risk", "fee_boundary", "branch", "head_sha", "reviewer_attempt_id",
    "admission_basis", "owner_approval_ref", "owner_approval_body_sha256",
    "scope_ready", "blocked",
    "requires_user_confirmation", "source_evidence",
}

def prepare_initial_owner_supply(
    *,
    review: object,
    repository_snapshot: object,
    owner_issue: object,
    control_body: str,
    control_snapshot: object,
    review_body_sha256: str | None = None,
) -> dict[str, object]:
    """Read-only plan for an explicitly reviewed Control with absent or empty supply.

    Input reviews are not authorization. Only a protected caller may use
    the proposed text after authenticating the reviewer and re-observing
    the complete inputs. Never relax the ordinary existing-owner publisher.
    """
    from .github_issue_trust import OWNER_ID, is_trusted_issue_author
    from .maintenance_sync_check import canonical_body_sha256
    from .repository_projection import parse_issue_metadata
    from .chat_worker_bootstrap import _tags

    r = _mapping(review, "review")
    repo = _mapping(repository_snapshot, "repository snapshot")
    issue = _mapping(owner_issue, "owner issue")
    control = _mapping(control_snapshot, "control snapshot")
    if set(r) != _INITIAL_REVIEW_FIELDS:
        raise MaintenanceSupplyError("initial review fields missing or unknown")
    repository = _string(r["repository"], "repository")
    task_ref = _string(r["task_ref"], "task_ref")
    control_ref = _string(r["control_ref"], "control_ref")
    if (not re.fullmatch(r"kinoko34077/[A-Za-z0-9_.-]+", repository)
            or not re.fullmatch(re.escape(repository) + r"#[1-9][0-9]*", task_ref)
            or not re.fullmatch(r"kinoko34077/devflow#[1-9][0-9]*", control_ref)):
        raise MaintenanceSupplyError("initial review identity mismatch")
    if (not re.fullmatch(r"https://github.com/kinoko34077/devflow/issues/209#issuecomment-[1-9][0-9]*",
                         _string(r["review_ref"], "review_ref"))
            or not 1 <= len(_string(r["reviewed_scope"], "reviewed_scope")) <= 2000
            or r["risk"] not in {"LOW", "MEDIUM"}
            or r["fee_boundary"] != "NO_ADDITIONAL_COST"):
        raise MaintenanceSupplyError("initial review scope, fee, risk or reference invalid")
    reviewer_attempt = _string(r["reviewer_attempt_id"], "reviewer_attempt_id")
    publisher_attempt = _string(control.get("publisher_execution_attempt_id"), "publisher_execution_attempt_id")
    if (reviewer_attempt == publisher_attempt or
            not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value)
                    for value in (reviewer_attempt, publisher_attempt))):
        raise MaintenanceSupplyError("initial review and publisher attempts must be distinct")
    branch = _string(r["branch"], "branch")
    if (branch != repo.get("default_branch") or control.get("branch") != branch
            or not re.fullmatch(r"[0-9a-f]{40}", _string(r["head_sha"], "head_sha"))
            or r["head_sha"] != control.get("head_sha")):
        raise MaintenanceSupplyError("initial review exact branch/HEAD mismatch")
    repo_owner = repo.get("owner")
    if (repo.get("full_name") != repository or repo.get("private") is not False
            or repo.get("visibility") != "public" or repo.get("archived") is not False
            or repo.get("disabled") is not False or not isinstance(repo_owner, dict)
            or repo_owner.get("id") != OWNER_ID or repo_owner.get("login") != "kinoko34077"):
        raise MaintenanceSupplyError("initial supply requires verified public active owner repository")
    if (control.get("repository") != repository or control.get("control_ref") != control_ref
            or control.get("trusted") is not True or control.get("repository_state") != "ACTIVE"
            or control.get("work_status") not in {"WORK_ORDER_READY", "READY_FOR_IMPLEMENTATION"}):
        raise MaintenanceSupplyError("initial supply requires verified runnable Control")
    for field in ("human_gate", "reviewer_gate", "external_wait", "security_gate"):
        if r[field] is not False or control.get(field) is not False:
            raise MaintenanceSupplyError("initial supply gate unknown or active")
    if (r["scope_ready"] is not True or r["blocked"] is not False
            or r["requires_user_confirmation"] is not False):
        raise MaintenanceSupplyError("initial review scope or Human gate unresolved")
    if r["dependency_ready"] is not True or r["conflict_clear"] is not True:
        raise MaintenanceSupplyError("initial supply dependency or conflict unresolved")
    if r["work_class"] != "implementation":
        raise MaintenanceSupplyError("initial supply must be bounded implementation")
    reviewed_at = _timestamp(r["reviewed_at"], "reviewed_at")
    observation = _timestamp(control.get("observed_at"), "observed_at")
    if not 0 <= (observation - reviewed_at).total_seconds() <= 3600:
        raise MaintenanceSupplyError("initial supply review unavailable or stale")
    source_evidence = _mapping(r["source_evidence"], "source_evidence")
    if set(source_evidence) != {"observed_at", "owner_comments_sha256",
                               "open_pull_requests_sha256", "dependencies"}:
        raise MaintenanceSupplyError("initial review source evidence fields invalid")
    if not 0 <= (reviewed_at - _timestamp(source_evidence["observed_at"], "source observed_at")).total_seconds() <= 300:
        raise MaintenanceSupplyError("initial review source evidence stale")
    for field in ("owner_comments_sha256", "open_pull_requests_sha256"):
        _sha(source_evidence[field], field)
    deps = source_evidence["dependencies"]
    if not isinstance(deps, list) or len(deps) > 100:
        raise MaintenanceSupplyError("initial review dependencies invalid")
    keys = set()
    for dep in deps:
        if (not isinstance(dep, dict) or set(dep) != {"repository", "number", "body_sha256", "state"}
                or not re.fullmatch(r"kinoko34077/[A-Za-z0-9_.-]+", _string(dep["repository"], "dependency repository"))
                or type(dep["number"]) is not int or dep["number"] < 1
                or dep["state"] not in {"open", "closed"}):
            raise MaintenanceSupplyError("initial review dependency identity invalid")
        _sha(dep["body_sha256"], "dependency body")
        key = (dep["repository"], dep["number"])
        if key in keys:
            raise MaintenanceSupplyError("duplicate initial review dependency")
        keys.add(key)
    body = issue.get("body")
    number = int(task_ref.rsplit("#", 1)[1])
    entry_ref = f"https://github.com/{repository}/issues/{number}"
    if (issue.get("number") != number or issue.get("html_url") != entry_ref
            or issue.get("state") != "open" or "pull_request" in issue
            or not is_trusted_issue_author(issue) or not isinstance(body, str)
            or not body.strip()):
        raise MaintenanceSupplyError("initial supply owner Issue not verified")
    owner_digest = canonical_body_sha256(body)
    if (r["owner_body_sha256"] != owner_digest
            or r["control_body_sha256"] != canonical_body_sha256(control_body)
            or r["control_manual_sha256"] != control_manual_sha256(control_body, repository, control_ref)):
        raise MaintenanceSupplyError("initial review exact body digest mismatch")
    metadata = parse_issue_metadata(body)
    if metadata is None:
        if (r["admission_basis"] != "LEGACY_REVIEWED"
                or not re.fullmatch(r"https://github.com/kinoko34077/devflow/issues/209#issuecomment-[1-9][0-9]*",
                                     _string(r["owner_approval_ref"], "owner_approval_ref"))
                or r["owner_approval_ref"] == r["review_ref"]):
            raise MaintenanceSupplyError("legacy owner requires explicit independent reviewed admission")
        _sha(r["owner_approval_body_sha256"], "legacy source approval body")
    elif (r["admission_basis"] != "MACHINE_TASK" or r["owner_approval_ref"] is not None
            or r["owner_approval_body_sha256"] is not None
            or not metadata.is_task
            or metadata.work_status not in {"WORK_ORDER_READY", "READY_FOR_IMPLEMENTATION"}
            or metadata.scope_ready is not True or metadata.requires_user_confirmation
            or metadata.external_wait or metadata.blocked_by
            or metadata.risk in {"HIGH", "CRITICAL"}
            or (metadata.risk is not None and metadata.risk != r["risk"])
            or metadata.implementation_ref is not None
            or metadata.next_action_tag not in {None, "IMPLEMENT"}):
        raise MaintenanceSupplyError("initial supply requires eligible trusted machine TASK")
    # Use a repository-wide conflict key for this narrow first admission,
    # preventing two uncoordinated initial admissions for the same repo.
    if r["conflict_keys"] != ["repo:" + repository]:
        raise MaintenanceSupplyError("initial supply requires repository conflict key")
    caps = _tags(r["required_capabilities"], "required_capabilities", "REVIEW_INVALID")
    environment = _tags(r["required_environment"], "required_environment", "REVIEW_INVALID")
    if not caps or not environment:
        raise MaintenanceSupplyError("initial supply requirements must be explicit")
    from .marker_json import parse_json_object_block
    existing_candidates = parse_json_object_block(
        control_body, CANDIDATE_BEGIN, CANDIDATE_END, label="candidate projection")
    existing_portfolio = parse_json_object_block(
        control_body, PORTFOLIO_BEGIN, PORTFOLIO_END, label="portfolio projection")
    if (existing_candidates is None) != (existing_portfolio is None):
        raise MaintenanceSupplyError("initial supply requires both projections absent or valid empty")
    if existing_candidates is not None:
        # Exact schema/source/repository and actual emptiness, not missing
        # data or merely an observed lack of currently runnable work.
        c, _, _ = _parse_projection_block(
            control_body, start_marker=CANDIDATE_BEGIN, end_marker=CANDIDATE_END,
            repository=repository, control_ref=control_ref,
            schema_version=ADMISSION_SCHEMA_VERSION, array_key="candidates")
        p, _, _ = _parse_projection_block(
            control_body, start_marker=PORTFOLIO_BEGIN, end_marker=PORTFOLIO_END,
            repository=repository, control_ref=control_ref,
            schema_version=PORTFOLIO_SCHEMA_VERSION, array_key="entries")
        if c["candidates"] != [] or p["entries"] != []:
            raise MaintenanceSupplyError("initial supply cannot replace existing nonempty projections")
    owner = {
        "task_ref": task_ref, "repository": repository, "body_sha256": owner_digest,
        "state": "OPEN", "work_status": "READY_FOR_IMPLEMENTATION",
        "scope_ready": True, "blocked": False, "requires_user_confirmation": False,
        "conflict_keys": r["conflict_keys"], "trusted": True, "is_pull_request": False,
        "entry_ref": entry_ref, "human_gate": r["human_gate"],
        "reviewer_gate": r["reviewer_gate"], "external_wait": r["external_wait"],
        "security_gate": r["security_gate"], "required_capabilities": caps,
        "required_environment": environment,
    }
    # A Work Order requires an independent canonical provenance GET; do not infer it here.
    if metadata is not None and metadata.work_order_ref:
        raise MaintenanceSupplyError("initial supply Work Order provenance requires review")
    # Freshness must not outlive either the reviewed evidence or source read.
    from datetime import timedelta
    review_expiry = reviewed_at + timedelta(hours=1)
    source_expiry = _timestamp(control.get("fresh_until"), "fresh_until")
    control["fresh_until"] = min(review_expiry, source_expiry).isoformat().replace("+00:00", "Z")
    if min(review_expiry, source_expiry) <= observation:
        raise MaintenanceSupplyError("initial review expired")
    supply = build_existing_owner_candidate(
        {"action": "PUBLISH_EXISTING_OWNER", "owner_ref": task_ref,
         "work_class": r["work_class"]}, owner, control)
    if supply is None:
        raise MaintenanceSupplyError("initial supply rejected by existing candidate builder")
    candidate = {"schema_version": ADMISSION_SCHEMA_VERSION, "source_ref": control_ref,
                 "repository": repository, "candidates": [supply["admission"]]}
    portfolio = {"schema_version": PORTFOLIO_SCHEMA_VERSION, "source_ref": control_ref,
                 "repository": repository, "entries": [supply["portfolio"]]}
    if existing_candidates is None:
        seeded = (control_body + "\n\n" + CANDIDATE_BEGIN + "\n" + json.dumps(candidate, indent=2)
                  + "\n" + CANDIDATE_END + "\n\n" + PORTFOLIO_BEGIN + "\n"
                  + json.dumps(portfolio, indent=2) + "\n" + PORTFOLIO_END + "\n")
    else:
        _, cstart, cend = _parse_projection_block(
            control_body, start_marker=CANDIDATE_BEGIN, end_marker=CANDIDATE_END,
            repository=repository, control_ref=control_ref,
            schema_version=ADMISSION_SCHEMA_VERSION, array_key="candidates")
        seeded = _replace_projection_payload(control_body, start=cstart, end=cend, value=candidate)
        _, pstart, pend = _parse_projection_block(
            seeded, start_marker=PORTFOLIO_BEGIN, end_marker=PORTFOLIO_END,
            repository=repository, control_ref=control_ref,
            schema_version=PORTFOLIO_SCHEMA_VERSION, array_key="entries")
        seeded = _replace_projection_payload(seeded, start=pstart, end=pend, value=portfolio)
    # Reuse existing strict parser and existing renderer for the exact candidate.
    if extract_existing_admission(seeded, repository=repository, control_ref=control_ref,
                                  task_ref=task_ref) != supply["admission"]:
        raise MaintenanceSupplyError("initial admission roundtrip mismatch")
    final, _ = reconcile_control_projection_body(seeded, supply, task_ref=task_ref)
    binding = None
    if review_body_sha256 is not None:
        # The second projection retains origin if only the candidate binding is
        # removed. The ID is derived by the existing builder before either
        # binding hash is calculated, so there is no circular dependency.
        bound_portfolio = {**supply["portfolio"], "initial_publication_id": supply["publication_id"]}
        p_outer, p_start, p_end = _parse_projection_block(
            final, start_marker=PORTFOLIO_BEGIN, end_marker=PORTFOLIO_END,
            repository=repository, control_ref=control_ref,
            schema_version=PORTFOLIO_SCHEMA_VERSION, array_key="entries")
        if p_outer["entries"] != [supply["portfolio"]]:
            raise MaintenanceSupplyError("initial binding portfolio mismatch")
        p_outer["entries"][0] = bound_portfolio
        final = _replace_projection_payload(final, start=p_start, end=p_end, value=p_outer)
        supply["portfolio"] = bound_portfolio
        binding = {
            "task": task_ref, "role": "implementer", "owner_body_sha256": owner_digest,
            "review_ref": r["review_ref"], "review_body_sha256": _sha(review_body_sha256, "review body"),
            "control_manual_sha256": r["control_manual_sha256"],
            "publisher_execution_attempt_id": publisher_attempt,
            "publication_id": supply["publication_id"], "head_sha": r["head_sha"],
            "branch": branch, "fee_boundary": r["fee_boundary"], "risk": r["risk"],
            "fresh_until": supply["portfolio"]["fresh_until"],
            "admission_sha256": _canonical_hash(supply["admission"]),
            "portfolio_sha256": _canonical_hash(supply["portfolio"]),
        }
        # Embed provenance in the candidate itself. Existing parsers reject
        # unknown candidate fields rather than accidentally consuming an
        # initial candidate as an ordinary unbound candidate.
        outer, start, end = _parse_projection_block(
            final, start_marker=CANDIDATE_BEGIN, end_marker=CANDIDATE_END,
            repository=repository, control_ref=control_ref,
            schema_version=ADMISSION_SCHEMA_VERSION, array_key="candidates")
        if outer["candidates"] != [supply["admission"]]:
            raise MaintenanceSupplyError("initial binding candidate mismatch")
        outer["candidates"][0]["initial_review_binding"] = binding
        final = _replace_projection_payload(final, start=start, end=end, value=outer)
    if control_manual_sha256(final, repository, control_ref) != r["control_manual_sha256"]:
        raise MaintenanceSupplyError("initial candidate changes nonprojection Control source")
    return {"status": "DRAFT_NOT_PUBLISHED", "applied": False,
            "authority_granted": False, "supply": supply,
            "review_ref": r["review_ref"], "reviewed_scope": r["reviewed_scope"],
            "head_sha": r["head_sha"], "branch": branch, "fee_boundary": r["fee_boundary"],
            "live_conflicts": "NOT_EVALUATED", "effect_blocked": True,
            "initial_binding": binding, "binding_sha256": _canonical_hash(binding) if binding else None,
            "expected_control_body_sha256": r["control_body_sha256"],
            "proposed_control_body": final}


def prepare_initial_owner_retirement(
    *, control_body: str, repository: str, control_ref: str, task_ref: str,
    review: object, review_body_sha256: str, transition: object,
    retirer_attempt_id: str, observed_at: str,
) -> dict[str, object]:
    """Pure historical-publication retirement plan; no execution authority.

    Caller authenticates the original receipt and transition and independently
    checks the current Control and persisted coordinator state. Unlike admission,
    retirement does not require the historical owner body/HEAD to remain current.
    """
    from datetime import timedelta
    from .maintenance_sync_check import canonical_body_sha256
    from .marker_json import parse_json_object_block
    from .chat_worker_bootstrap import _tags

    r = _mapping(review, "review")
    if (set(r) != _INITIAL_REVIEW_FIELDS
            or not re.fullmatch(r"kinoko34077/[A-Za-z0-9_.-]+", repository)
            or not re.fullmatch(re.escape(repository) + r"#[1-9][0-9]*", task_ref)
            or not re.fullmatch(r"kinoko34077/devflow#[1-9][0-9]*", control_ref)
            or (r["repository"], r["control_ref"], r["task_ref"]) != (repository, control_ref, task_ref)
            or not re.fullmatch(r"https://github.com/kinoko34077/devflow/issues/209#issuecomment-[1-9][0-9]*",
                                _string(r["review_ref"], "review ref"))
            or r["risk"] not in ("LOW", "MEDIUM") or r["fee_boundary"] != "NO_ADDITIONAL_COST"
            or r["work_class"] != "implementation"
            or not re.fullmatch(r"[0-9a-f]{40}", _string(r["head_sha"], "head"))
            or r["conflict_keys"] != ["repo:" + repository]
            or any(r[key] is not True for key in ("scope_ready", "dependency_ready", "conflict_clear"))
            or any(r[key] is not False for key in ("blocked", "requires_user_confirmation",
                "human_gate", "reviewer_gate", "external_wait", "security_gate"))):
        raise MaintenanceSupplyError("initial retirement receipt target or historical scope invalid")
    for key in ("owner_body_sha256", "control_body_sha256", "control_manual_sha256"):
        _sha(r[key], key)
    _string(r["branch"], "branch")
    # Validates standalone, disjoint, known marker payloads including duplicate
    # JSON keys, without requiring old manual meaning to still be unchanged.
    manual_before = control_manual_sha256(control_body, repository, control_ref)
    parsed = []
    for begin, end, schema, key in (
        (CANDIDATE_BEGIN, CANDIDATE_END, ADMISSION_SCHEMA_VERSION, "candidates"),
        (PORTFOLIO_BEGIN, PORTFOLIO_END, PORTFOLIO_SCHEMA_VERSION, "entries"),
    ):
        parse_json_object_block(control_body, begin, end, label="initial retirement projection")
        outer, start, stop = _parse_projection_block(control_body, start_marker=begin, end_marker=end,
            repository=repository, control_ref=control_ref, schema_version=schema, array_key=key)
        if len(outer[key]) != 1 or not isinstance(outer[key][0], dict):
            raise MaintenanceSupplyError("initial retirement requires a paired singleton publication")
        parsed.append((outer, start, stop, key))
    raw = parsed[0][0]["candidates"][0]
    entry = parsed[1][0]["entries"][0]
    binding = _mapping(raw.get("initial_review_binding"), "initial binding")
    publisher = _string(binding.get("publisher_execution_attempt_id"), "publisher attempt")
    if (publisher in (retirer_attempt_id, r["reviewer_attempt_id"])
            or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", _string(x, "attempt"))
                       for x in (publisher, retirer_attempt_id, r["reviewer_attempt_id"]))):
        raise MaintenanceSupplyError("initial retirement attempt conflict")
    review_time = _timestamp(r["reviewed_at"], "reviewed_at")
    published_time = _timestamp(entry.get("observed_at"), "published_at")
    expiry = _timestamp(entry.get("fresh_until"), "expiry")
    now = _timestamp(observed_at, "observed_at")
    if not review_time <= published_time < expiry <= review_time + timedelta(hours=1) or published_time > now:
        raise MaintenanceSupplyError("initial retirement historical timestamps invalid")
    # Reconstruct the historical publication via the same builder rather than
    # introduce a second admission validator or infer authority from prose.
    caps = _tags(r["required_capabilities"], "required_capabilities", "REVIEW_INVALID")
    environment = _tags(r["required_environment"], "required_environment", "REVIEW_INVALID")
    if not caps or not environment:
        raise MaintenanceSupplyError("initial retirement requirements invalid")
    owner = {
        "task_ref": task_ref, "repository": repository, "body_sha256": r["owner_body_sha256"],
        "state": "OPEN", "work_status": "READY_FOR_IMPLEMENTATION",
        "scope_ready": True, "blocked": False, "requires_user_confirmation": False,
        "conflict_keys": r["conflict_keys"], "trusted": True, "is_pull_request": False,
        "entry_ref": "https://github.com/" + repository + "/issues/" + task_ref.rsplit("#",1)[1],
        "required_capabilities": caps, "required_environment": environment,
    }
    old = build_existing_owner_candidate(
        {"action": "PUBLISH_EXISTING_OWNER", "owner_ref": task_ref, "work_class": "implementation"},
        owner, {"repository": repository, "control_ref": control_ref,
                "trusted": True, "repository_state": "ACTIVE", "observed_at": entry["observed_at"],
                "fresh_until": entry["fresh_until"], "publisher_execution_attempt_id": publisher})
    if old is None:
        raise MaintenanceSupplyError("initial retirement historical candidate invalid")
    expected_entry = {**old["portfolio"], "initial_publication_id": old["publication_id"]}
    expected_binding = {
        "task": task_ref, "role": "implementer", "owner_body_sha256": r["owner_body_sha256"],
        "review_ref": r["review_ref"], "review_body_sha256": _sha(review_body_sha256, "review body"),
        "control_manual_sha256": r["control_manual_sha256"],
        "publisher_execution_attempt_id": publisher, "publication_id": old["publication_id"],
        "head_sha": r["head_sha"], "branch": r["branch"], "fee_boundary": r["fee_boundary"],
        "risk": r["risk"], "fresh_until": entry["fresh_until"],
        "admission_sha256": _canonical_hash(old["admission"]),
        "portfolio_sha256": _canonical_hash(expected_entry),
    }
    expected_raw = {**old["admission"], "initial_review_binding": expected_binding}
    # Hash equality is type-sensitive (True != 1 in the canonical bytes).
    if (_canonical_hash(raw) != _canonical_hash(expected_raw)
            or _canonical_hash(entry) != _canonical_hash(expected_entry)):
        raise MaintenanceSupplyError("initial retirement pair or historical binding mismatch")
    binding_sha = _canonical_hash(expected_binding)
    expected_transition = {"task":task_ref, "control_ref":control_ref,
        "publication_id":old["publication_id"], "publisher_execution_attempt_id":publisher,
        "binding_sha256":binding_sha, "review_ref":r["review_ref"]}
    if _canonical_hash(_mapping(transition, "publisher transition")) != _canonical_hash(expected_transition):
        raise MaintenanceSupplyError("initial retirement publisher transition missing or mismatched")
    edited = control_body
    # Replace only the two marker payloads, descending by offset; preserve
    # every byte outside them, including current nonprojection edits.
    for outer, start, stop, key in sorted(parsed, key=lambda row: row[1], reverse=True):
        outer[key] = []
        edited = _replace_projection_payload(edited, start=start, end=stop, value=outer)
    if control_manual_sha256(edited, repository, control_ref) != manual_before:
        raise MaintenanceSupplyError("initial retirement changes nonprojection Control source")
    return {"status":"DRAFT_NOT_RETIRED", "applied":False, "authority_granted":False,
        "effect_blocked":True, "publication_id":old["publication_id"], "binding_sha256":binding_sha,
        "publisher_execution_attempt_id":publisher, "retirer_execution_attempt_id":retirer_attempt_id,
        "published_at":entry["observed_at"],
        "expected_control_body_sha256":canonical_body_sha256(control_body),
        "proposed_control_body":edited}


def build_catalog_maintenance_candidate(
    selection: object,
    ledger_snapshot: object,
    control_snapshot: object,
) -> dict[str, object] | None:
    selected_envelope = _mapping(selection, "selection")
    ledger = _mapping(ledger_snapshot, "ledger_snapshot")
    control = _mapping(control_snapshot, "control_snapshot")

    if selected_envelope.get("status") != "SELECTED":
        return None
    selected = selected_envelope.get("selected")
    if not isinstance(selected, dict):
        return None

    repository = selected_envelope.get("repository")
    control_ref = selected_envelope.get("control_ref")
    ledger_ref = selected_envelope.get("ledger_ref")
    if not all(isinstance(value, str) and value for value in (repository, control_ref, ledger_ref)):
        return None
    if ledger_ref.rsplit("#", 1)[0] != repository:
        return None
    if control.get("repository") != repository or control.get("control_ref") != control_ref:
        return None
    if control.get("trusted") is not True or control.get("repository_state") != "ACTIVE":
        return None
    if _gated(control):
        return None

    if ledger.get("task_ref") != ledger_ref or ledger.get("repository") != repository:
        return None
    if ledger.get("trusted") is not True or ledger.get("is_pull_request") is not False:
        return None
    if str(ledger.get("state") or "").upper() != "OPEN":
        return None
    if ledger.get("work_status") != "READY_FOR_IMPLEMENTATION":
        return None

    body_sha = ledger.get("body_sha256")
    try:
        body_sha = _sha(body_sha, "ledger_snapshot.body_sha256")
    except MaintenanceSupplyError:
        return None

    entry_ref = ledger.get("entry_ref")
    expected_entry = (
        "https://github.com/"
        + ledger_ref.rsplit("#", 1)[0]
        + "/issues/"
        + ledger_ref.rsplit("#", 1)[1]
    )
    if entry_ref != expected_entry:
        return None

    active = ledger.get("active_run")
    if not isinstance(active, dict):
        return None
    exact_pairs = {
        "run_id": selected.get("run_id"),
        "slot_id": selected.get("slot_id"),
        "generation": selected.get("generation"),
        "catalog_digest": selected_envelope.get("catalog_digest"),
        "fingerprint": selected.get("fingerprint"),
        "depth": selected.get("depth"),
        "coverage_key": selected.get("coverage_key"),
    }
    if any(active.get(field) != value for field, value in exact_pairs.items()):
        return None
    publisher_attempt = control.get("publisher_execution_attempt_id")
    if active.get("publisher_attempt_id") != publisher_attempt:
        return None

    observed_at = control.get("observed_at")
    fresh_until = control.get("fresh_until")
    try:
        _timestamp(observed_at, "control_snapshot.observed_at")
        _timestamp(fresh_until, "control_snapshot.fresh_until")
    except MaintenanceSupplyError:
        return None
    if _timestamp(fresh_until, "control_snapshot.fresh_until") <= _timestamp(
        observed_at,
        "control_snapshot.observed_at",
    ):
        return None

    selected_slot_id = selected.get("slot_id")
    if not isinstance(selected_slot_id, str) or not selected_slot_id:
        return None
    conflict_keys = sorted(
        {
            f"repo:{repository}",
            f"component:{repository}:maintenance/{selected_slot_id}",
        }
    )
    admission: dict[str, object] = {
        "task": ledger_ref,
        "task_body_sha256": body_sha,
        "task_work_status": "READY_FOR_IMPLEMENTATION",
        "entry_ref": entry_ref,
        "scope_ready": True,
        "blocked": False,
        "requires_user_confirmation": False,
        "conflict_keys": conflict_keys,
        "roles": [
            {
                "role": "implementer",
                "next_action_tag": "IMPLEMENT",
            }
        ],
    }
    fingerprint = _candidate_fingerprint(admission)
    portfolio: dict[str, object] = {
        "task": ledger_ref,
        "role": "implementer",
        "work_class": "audit",
        "task_body_sha256": body_sha,
        "candidate_fingerprint": fingerprint,
        "controller_urgency": None,
        "dependency_ready": True,
        "dependency_order": 0,
        "readiness_class": "IMPLEMENT",
        "ready_at": None,
        "required_capabilities": [],
        "required_environment": [],
        "observed_at": observed_at,
        "fresh_until": fresh_until,
    }
    logical = {
        "repository": repository,
        "control_ref": control_ref,
        "admission": admission,
        "portfolio": portfolio,
        "active_run": exact_pairs,
    }
    return {
        "schema_version": CATALOG_SUPPLY_SCHEMA_VERSION,
        "publication_id": _canonical_hash(logical),
        "repository": repository,
        "control_ref": control_ref,
        "candidate_fingerprint": fingerprint,
        "admission": admission,
        "portfolio": portfolio,
        "publisher_execution_attempt_id": publisher_attempt,
    }


def reconcile_catalog_maintenance_projection_body(
    body: str,
    desired_supply: object,
    *,
    task_ref: str,
) -> tuple[str, bool]:
    if not isinstance(body, str):
        raise MaintenanceSupplyError("Control body must be a string")
    task_ref = _string(task_ref, "task_ref")
    repository = task_ref.rsplit("#", 1)[0]

    supply: dict[str, Any] | None
    control_ref: str | None = None
    if desired_supply is None:
        supply = None
    else:
        supply = _mapping(desired_supply, "desired_supply")
        if supply.get("schema_version") != CATALOG_SUPPLY_SCHEMA_VERSION:
            raise MaintenanceSupplyError(
                "catalog maintenance supply schema mismatch"
            )
        if supply.get("repository") != repository or _supply_task(supply) != task_ref:
            raise MaintenanceSupplyError(
                "catalog maintenance supply identity mismatch"
            )
        control_ref = _string(
            supply.get("control_ref"),
            "desired_supply.control_ref",
        )

    if control_ref is None:
        if body.count(CANDIDATE_BEGIN) != 1 or body.count(CANDIDATE_END) != 1:
            raise MaintenanceSupplyError(
                "candidate projection block is missing or ambiguous"
            )
        start = body.index(CANDIDATE_BEGIN) + len(CANDIDATE_BEGIN)
        end = body.index(CANDIDATE_END)
        if end <= start:
            raise MaintenanceSupplyError(
                "candidate projection markers are out of order"
            )
        try:
            outer = json.loads(body[start:end].strip())
        except json.JSONDecodeError as exc:
            raise MaintenanceSupplyError(
                "candidate projection contains invalid JSON"
            ) from exc
        if not isinstance(outer, dict):
            raise MaintenanceSupplyError("candidate projection must be an object")
        control_ref = _string(
            outer.get("source_ref"),
            "candidate projection source_ref",
        )
        if outer.get("repository") != repository:
            raise MaintenanceSupplyError(
                "candidate projection repository mismatch"
            )

    candidate, cstart, cend = _parse_projection_block(
        body,
        start_marker=CANDIDATE_BEGIN,
        end_marker=CANDIDATE_END,
        repository=repository,
        control_ref=control_ref,
        schema_version=ADMISSION_SCHEMA_VERSION,
        array_key="candidates",
    )
    candidates = candidate["candidates"]
    if not all(isinstance(item, dict) for item in candidates):
        raise MaintenanceSupplyError(
            "candidate projection entries must be objects"
        )
    if any("initial_review_binding" in item for item in candidates):
        raise MaintenanceSupplyError("initial origin requires explicit reviewed retirement")
    reject_initial_portfolio_origin(body, repository=repository, control_ref=control_ref)
    tasks = [item.get("task") for item in candidates]
    if not all(isinstance(item, str) and item for item in tasks):
        raise MaintenanceSupplyError("candidate projection task is malformed")
    if len(set(tasks)) != len(tasks):
        raise MaintenanceSupplyError(
            "candidate projection contains duplicate task envelopes"
        )
    next_candidates = [
        dict(item) for item in candidates if item.get("task") != task_ref
    ]
    if supply is not None:
        admission = supply.get("admission")
        if not isinstance(admission, dict) or admission.get("task") != task_ref:
            raise MaintenanceSupplyError(
                "catalog maintenance admission is missing or mismatched"
            )
        next_candidates.append(dict(admission))
    next_candidates.sort(key=lambda item: str(item.get("task") or ""))
    candidate["candidates"] = next_candidates
    edited = _replace_projection_payload(
        body,
        start=cstart,
        end=cend,
        value=candidate,
    )

    portfolio, pstart, pend = _parse_projection_block(
        edited,
        start_marker=PORTFOLIO_BEGIN,
        end_marker=PORTFOLIO_END,
        repository=repository,
        control_ref=control_ref,
        schema_version=PORTFOLIO_SCHEMA_VERSION,
        array_key="entries",
    )
    entries = portfolio["entries"]
    if not all(isinstance(item, dict) for item in entries):
        raise MaintenanceSupplyError(
            "portfolio projection entries must be objects"
        )
    identities = [
        (item.get("task"), item.get("role")) for item in entries
    ]
    if not all(
        isinstance(task, str) and task
        and isinstance(role, str) and role
        for task, role in identities
    ):
        raise MaintenanceSupplyError(
            "portfolio projection identity is malformed"
        )
    if len(set(identities)) != len(identities):
        raise MaintenanceSupplyError(
            "portfolio projection contains duplicate task/role entries"
        )
    next_entries = [
        dict(item) for item in entries if item.get("task") != task_ref
    ]
    if supply is not None:
        metadata = supply.get("portfolio")
        if not isinstance(metadata, dict) or metadata.get("task") != task_ref:
            raise MaintenanceSupplyError(
                "catalog maintenance portfolio metadata is missing or mismatched"
            )
        next_entries.append(dict(metadata))
    next_entries.sort(
        key=lambda item: (
            str(item.get("task") or ""),
            str(item.get("role") or ""),
        )
    )
    portfolio["entries"] = next_entries
    final = _replace_projection_payload(
        edited,
        start=pstart,
        end=pend,
        value=portfolio,
    )
    return final, final != body
