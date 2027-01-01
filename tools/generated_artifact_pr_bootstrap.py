"""Source-neutral first-PR engine, deliberately NOT activated.

A future independently admitted writer must provide an authenticated narrow
transport and reviewed recipe. There is no CLI, token loading, registry entry,
scheduler or production activation. The public entry is READ ONLY.
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from tools.acceptance_evidence_preflight import acceptance_preflight
from tools.generated_artifact_contract import (
    _plan_verified_payload, _verify_payload, manifest_digest,
)
from tools.generated_artifact_packager import (
    materialize_source_replacements, package_generated_bytes,
)
from tools.generated_artifact_writer import (
    WritebackRejected, _build_verified_commit, _mapping,
    _read_files, _sha,
)


@dataclass(frozen=True)
class BootstrapRecipe:
    repository: str
    repository_id: int
    private: bool
    recipe_id: str
    owning_issue: int
    paths: tuple[str, ...]
    limits: dict[str, int]


def _read_base(api: Any, recipe: BootstrapRecipe, base: str) -> str:
    if (type(recipe.repository_id) is not int or recipe.repository_id <= 0
            or type(recipe.owning_issue) is not int or not 0 < recipe.owning_issue <= 999999999
            or type(recipe.private) is not bool
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", recipe.repository)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,59}", recipe.recipe_id)
            or getattr(api, "repository", None) != recipe.repository):
        raise WritebackRejected("invalid trusted recipe identity")
    repo = _mapping(api.get(""), "repository")
    if (repo.get("id") != recipe.repository_id or repo.get("full_name") != recipe.repository
            or repo.get("private") is not recipe.private
            or repo.get("visibility") != ("private" if recipe.private else "public")
            or repo.get("default_branch") != "main"):
        raise WritebackRejected("destination identity or visibility mismatch")
    main = _mapping(api.get("/branches/main"), "main")
    if (main.get("name") != "main" or main.get("protected") is not True
            or _mapping(main.get("commit"), "main.commit").get("sha") != _sha(base, "source base")):
        raise WritebackRejected("main protection or expected source base not established")
    if api.get("/rulesets") != []:
        raise WritebackRejected("rulesets require separate admission")
    commit = _mapping(api.get("/git/commits/" + base), "base commit")
    return _sha(_mapping(commit.get("tree"), "base.tree").get("sha"), "base tree")


def _receipt(recipe: BootstrapRecipe, base: str, files: list[dict]) -> str:
    return manifest_digest({
        "schema": "generated-pr-bootstrap.v1", "repository_id": recipe.repository_id,
        "repository": recipe.repository, "private": recipe.private, "recipe": recipe.recipe_id,
        "base": base, "owning_issue": recipe.owning_issue,
        "files": sorted(files, key=lambda f: f["path"]),
    })


def _message(receipt: str) -> str:
    return "chore: apply verified generated artifacts\n\nGenerated-PR-Bootstrap-V1: sha256:" + receipt


def _observe(api: Any, recipe: BootstrapRecipe, branch: str, base: str,
             receipt: str, verified: dict[str, bytes], changes: list[dict]) -> dict:
    refs = api.get("/git/matching-refs/heads/" + urllib.parse.quote(branch, safe="/"))
    if not isinstance(refs, list) or len(refs) > 1:
        raise WritebackRejected("ambiguous branch observation")
    name = "refs/heads/" + branch
    owner = recipe.repository.split("/")[0]
    prs = api.get("/pulls?state=all&head=" + urllib.parse.quote(owner + ":" + branch, safe=""))
    if not isinstance(prs, list) or len(prs) > 1:
        raise WritebackRejected("ambiguous PR observation")
    if not refs:
        if prs:
            raise WritebackRejected("PR exists without its exact branch")
        return {"status": "CREATE_BRANCH"}
    ref = _mapping(refs[0], "branch ref")
    if ref.get("ref") != name:
        raise WritebackRejected("branch prefix collision")
    head = _sha(_mapping(ref.get("object"), "ref.object").get("sha"), "branch head")
    live = _mapping(api.get("/branches/" + urllib.parse.quote(branch, safe="/")), "branch")
    if (live.get("name") != branch or live.get("protected") is not False
            or _mapping(live.get("commit"), "branch.commit").get("sha") != head):
        raise WritebackRejected("branch observation changed")
    _verify_commit(api, base, head, receipt, verified, changes)
    if not prs:
        return {"status": "CREATE_PR", "head": head}
    pr = _mapping(prs[0], "PR")
    h = _mapping(pr.get("head"), "PR head")
    b = _mapping(pr.get("base"), "PR base")
    if (pr.get("state") != "open" or h.get("ref") != branch or h.get("sha") != head
            or b.get("ref") != "main" or b.get("sha") != base
            or any(_mapping(x.get("repo"), "PR repository").get("id") != recipe.repository_id
                   or x["repo"].get("full_name") != recipe.repository for x in (h,b))
            or type(pr.get("number")) is not int or pr["number"] <= 0):
        raise WritebackRejected("existing PR closed, moved or belongs to another target")
    return {"status": "NO_OP_REPLAY", "head": head, "pr_number": pr["number"]}


def _verify_commit(api: Any, base: str, head: str, receipt: str,
                   verified: dict[str, bytes], changes: list[dict]) -> None:
    commit = _mapping(api.get("/git/commits/" + head), "candidate commit")
    if (commit.get("message") != _message(receipt)
            or not isinstance(commit.get("parents"), list) or len(commit["parents"]) != 1
            or _mapping(commit["parents"][0], "parent").get("sha") != base):
        raise WritebackRejected("branch receipt or parent mismatch")
    tree = _sha(_mapping(commit.get("tree"), "candidate tree").get("sha"), "candidate tree SHA")
    if _read_files(api, tree, list(verified)) != verified:
        raise WritebackRejected("candidate bytes do not match")
    compare = _mapping(api.get("/compare/" + base + "..." + head), "comparison")
    diff = compare.get("files")
    if (compare.get("status") != "ahead" or compare.get("ahead_by") != 1
            or not isinstance(diff, list) or len(diff) != len(changes)
            or any(not isinstance(f, dict) or f.get("status") not in ("added","modified") for f in diff)
            or {f.get("filename") for f in diff} != {f["path"] for f in changes}):
        raise WritebackRejected("candidate contains unexpected diff")


def _prepare(api: Any, recipe: BootstrapRecipe, base: str, files: list[dict],
             archive: bytes) -> tuple[dict, dict[str, bytes], str, str, str]:
    tree = _read_base(api, recipe, base)
    paths = list(recipe.paths)
    # Validate the exact trusted recipe and ZIP before any path-based Git reads.
    verified, manifest, total, limits = _verify_payload(
        paths, recipe.limits, files, archive, existing_files={})
    receipt = _receipt(recipe, base, list(manifest.values()))
    before = _read_files(api, tree, paths)
    # Reuse the immutable verified bytes, not a manifest or limits changed during reads.
    try:
        current_limits = dict(recipe.limits)
        unchanged = (_receipt(recipe, base, files) == receipt
                     and current_limits == limits
                     and all(type(value) is int for value in current_limits.values()))
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        unchanged = False
    if not unchanged:
        raise WritebackRejected("verified payload input changed during base observation")
    payload = _plan_verified_payload(verified, manifest, total, before)
    branch = "artifact/writeback-" + recipe.recipe_id + "/" + receipt
    return payload, verified, branch, tree, receipt


def plan_new_pr(api: Any, recipe: BootstrapRecipe, base: str, files: list[dict],
                archive: bytes) -> dict:
    """Authenticated reads only; never accepts a caller claim as write authority."""
    payload, verified, branch, tree, receipt = _prepare(api, recipe, base, files, archive)
    observed = ({"status": "NO_OP"} if payload["status"] == "NO_OP" else
                _observe(api, recipe, branch, base, receipt, verified, payload["changes"]))
    return {**payload, **observed, "branch": branch, "receipt": receipt,
            "writer_authorized": False, "writes_performed": False}



@dataclass(frozen=True)
class AcceptedNativeResult:
    """Typed response from the existing independently verifying source owner.

    This is not a wire format, worker claim, signature or writer admission.
    The trusted reader must derive it from actual terminal/released native
    state, exact retained source bytes, independent fixed oracle and acceptance
    records, and the attempt's prior-effect readback. Never construct it from
    a model's status or self-reported acceptance.
    """
    repository: str
    repository_id: int
    owning_issue: int
    source_head: str
    attempt_id: str
    terminal_status: str
    attempt_status: str
    changed_bytes: dict[str, bytes]
    accepted_sha256: dict[str, str]
    oracle_receipt_sha256: str
    acceptance_receipt_sha256: str
    prior_observation: str
    prior_pr_number: int | None = None


@dataclass(frozen=True)
class NativeEvidenceBinding:
    """In-memory correlation from the independently authenticated Owner."""
    repository: str
    repository_id: int
    owning_issue: int
    recipe_id: str
    source_head: str
    attempt_id: str
    snapshot_sha256: str
    accepted_sha256: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class NativeOwnerObservation:
    """Fixed trusted reader output, never a wire format or producer claim.

    The Owner must independently authenticate the source scope, native released
    terminal observation, actual fixed oracle and current acceptance decision,
    and prior-effect readback. Bindings are the Owner's verified correlations
    to those specific raw receipts, not synthesized from the model output.
    """
    stable_key: str
    source_sha256: dict[str, str]
    terminal_identity: dict[str, Any]
    snapshot_bytes: bytes
    retained_bytes: dict[str, bytes]
    oracle_binding: NativeEvidenceBinding
    oracle_bytes: bytes
    expected_oracle_image: str
    acceptance_binding: NativeEvidenceBinding
    acceptance_bytes: bytes
    acceptance_oracle_sha256: str
    observed_issue_body_sha256: str
    prior_binding: NativeEvidenceBinding
    prior_observation: str
    prior_pr_number: int | None = None


def _native_json(raw: bytes) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result
    try:
        if type(raw) is not bytes:
            raise ValueError("receipt not bytes")
        value = json.loads(raw, object_pairs_hook=unique)
        if type(value) is not dict:
            raise ValueError("receipt not object")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise WritebackRejected("invalid native receipt bytes") from None


def _native_digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def materialize_retained_text_candidate(
    paths: list[str], limits: dict[str, int], base_bytes: dict[str, bytes],
    retained: bytes, *, prompt_sha256: str, result_sha256: str,
) -> dict:
    """Turn retained structured text into unaccepted in-memory candidate bytes.

    The trusted caller owns W, the original bytes and both digests.
    prompt_sha256 is only a correlation value: this function cannot prove that
    the retained result came from that prompt. It does not accept, execute or
    write anything.
    """
    if any(type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest)
           for digest in (prompt_sha256, result_sha256)):
        raise WritebackRejected("invalid retained text digest")
    if type(retained) is not bytes or _native_digest(retained) != result_sha256:
        raise WritebackRejected("retained result digest mismatch")
    if b"\x00" in retained:
        raise WritebackRejected("retained result is not UTF-8 JSON text")
    changed = materialize_source_replacements(
        paths, limits, base_bytes, _native_json(retained))
    candidates = {**base_bytes, **changed}
    # Existing bounds/type check over all of W; the archive is not retained.
    package_generated_bytes(paths, limits, candidates)
    return {
        "candidate_bytes": candidates,
        "changed_paths": tuple(sorted(changed)),
        "prompt_sha256": prompt_sha256,
        "result_sha256": result_sha256,
    }


def read_accepted_native_result(
    recipe: BootstrapRecipe, base: str, attempt_id: str, *,
    read_verified_owner: Callable[[str], NativeOwnerObservation | None],
    now: datetime | None = None,
) -> AcceptedNativeResult:
    """Validate a fixed Owner's retained evidence and return the existing type.

    The reader owns authentication, freshness, authoritative current source
    and release/idle checks; this adapter only checks consistency and exact
    bytes. It does not turn an advisory preflight into Owner acceptance.
    """
    _sha(base, "native source base SHA")
    if type(attempt_id) is not str or not re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", attempt_id
    ):
        raise WritebackRejected("invalid native attempt locator")
    observed = read_verified_owner(attempt_id)
    if type(observed) is not NativeOwnerObservation:
        raise WritebackRejected("independent native Owner evidence unavailable")
    if (type(observed.stable_key) is not str
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", observed.stable_key)
            or type(observed.source_sha256) is not dict
            or type(observed.retained_bytes) is not dict
            or not observed.source_sha256
            or set(observed.source_sha256) != set(observed.retained_bytes)
            or not set(recipe.paths).issubset(observed.source_sha256)
            or any(type(k) is not str or type(v) is not str
                   or not re.fullmatch(r"[0-9a-f]{64}", v)
                   for k, v in observed.source_sha256.items())
            or any(type(raw) is not bytes for raw in observed.retained_bytes.values())):
        raise WritebackRejected("native source closure mismatch")
    snapshot = _native_json(observed.snapshot_bytes)
    actual_hashes = {p: _native_digest(raw) for p, raw in observed.retained_bytes.items()}
    changed = sorted(p for p, digest in actual_hashes.items()
                     if digest != observed.source_sha256[p])
    if (set(snapshot) != {"key", "head", "receipt", "source_hashes"}
            or snapshot["key"] != observed.stable_key or snapshot["head"] != base
            or snapshot["source_hashes"] != actual_hashes
            or not changed or not set(changed).issubset(recipe.paths)):
        raise WritebackRejected("native retained snapshot mismatch")
    receipt = snapshot["receipt"]
    identity = observed.terminal_identity
    if (type(receipt) is not dict or type(identity) is not dict
            or receipt.get("status") != "RETAINED_NATIVE_SOURCE_SNAPSHOT_ONLY"
            or receipt.get("identity") != identity
            or identity.get("attempt_id") != attempt_id
            or identity.get("status") != "done"
            or identity.get("execution_status") not in ("done", "succeeded")
            or identity.get("attempt_status") != "succeeded"
            or not all(type(identity.get(k)) is str and identity[k]
                       for k in ("card_id", "run_id", "session"))
            or type(receipt.get("effects")) is not int or receipt["effects"] != 0
            or receipt.get("can_authorize_execution") is not False
            or receipt.get("changed_paths") != changed
            or receipt.get("source_hashes") != actual_hashes):
        raise WritebackRejected("native terminal or retained receipt mismatch")
    pins = receipt.get("prior_receipt_sha256")
    if (type(pins) is not dict or not pins
            or any(type(v) is not str or not re.fullmatch(r"[0-9a-f]{64}", v)
                   for v in pins.values())):
        raise WritebackRejected("native retained receipt pins unavailable")
    # All exact approved recipe bytes are packaged (including unchanged paths),
    # while the actual non-empty changed set was independently checked above.
    accepted = {p: actual_hashes[p] for p in recipe.paths}
    binding = NativeEvidenceBinding(
        recipe.repository, recipe.repository_id, recipe.owning_issue, recipe.recipe_id,
        base, attempt_id, _native_digest(observed.snapshot_bytes), tuple(sorted(accepted.items())),
    )
    for item in (observed.oracle_binding, observed.acceptance_binding, observed.prior_binding):
        if (type(item) is not NativeEvidenceBinding or type(item.repository_id) is not int
                or type(item.owning_issue) is not int or item != binding):
            raise WritebackRejected("independent native evidence binding mismatch")
    oracle_digest = _check_owner_acceptance(recipe, observed, now)
    return AcceptedNativeResult(
        recipe.repository, recipe.repository_id, recipe.owning_issue, base, attempt_id,
        "done", "succeeded", {p: observed.retained_bytes[p] for p in recipe.paths},
        accepted, oracle_digest, _native_digest(observed.acceptance_bytes),
        observed.prior_observation, observed.prior_pr_number,
    )


def _check_owner_acceptance(recipe: BootstrapRecipe, observed: Any,
                            now: datetime | None) -> str:
    oracle = _native_json(observed.oracle_bytes)
    if (oracle.get("passed") is not True
            or type(oracle.get("test_count")) is not int or oracle["test_count"] <= 0
            or type(oracle.get("exit")) is not int or oracle["exit"] != 0
            or type(oracle.get("output_sha256")) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", oracle["output_sha256"])
            or type(observed.expected_oracle_image) is not str
            or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", observed.expected_oracle_image)
            or oracle.get("image") != observed.expected_oracle_image
            or oracle.get("network_none") is not True or oracle.get("read_only") is not True
            or oracle.get("credential_mounts") is not False):
        raise WritebackRejected("independent fixed oracle not established")
    oracle_digest = _native_digest(observed.oracle_bytes)
    if observed.acceptance_oracle_sha256 != oracle_digest:
        raise WritebackRejected("independent acceptance oracle mismatch")
    decision = acceptance_preflight(
        _native_json(observed.acceptance_bytes),
        task_ref=f"{recipe.repository}#{recipe.owning_issue}",
        observed_issue_body_sha256=observed.observed_issue_body_sha256,
        now=datetime.now(timezone.utc) if now is None else now,
    )
    # The trusted Owner's independent source-bound decision is required above;
    # this preflight is only a consistency check, never authority on its own.
    if (decision.get("status") != "VERIFIED_SCOPE_DECISION"
            or decision.get("scope_acceptance_satisfied") is not True):
        raise WritebackRejected("independent native acceptance not established")
    if not ((observed.prior_observation == "ABSENT" and observed.prior_pr_number is None)
            or (observed.prior_observation == "VERIFIED_REPLAY"
                and type(observed.prior_pr_number) is int and observed.prior_pr_number > 0)):
        raise WritebackRejected("native prior effect observation unavailable")
    return oracle_digest


@dataclass(frozen=True)
class PrimaryEvidenceBinding:
    """Exact independent Owner correlation for a SHA256 provider attempt."""
    repository: str
    repository_id: int
    owning_issue: int
    recipe_id: str
    source_head: str
    stable_key: str
    attempt_sha256: str
    snapshot_sha256: str
    accepted_sha256: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class PrimaryOwnerObservation:
    """Trusted Owner observation, not a wire format or producer assertion.

    The fixed Owner independently authenticates source, terminal attempt,
    original closure, locator, oracle, current acceptance and prior effect.
    No provider self-report can construct an accepted observation.
    """
    stable_key: str
    source_url: str
    source_sha256: str
    original_sha256: dict[str, str]
    locator: dict[str, Any]
    card_id: str
    result_sha256: str
    prompt_sha256: str
    oracle_modules: tuple[str, ...]
    snapshot_bytes: bytes
    retained_bytes: dict[str, bytes]
    oracle_binding: PrimaryEvidenceBinding
    oracle_bytes: bytes
    expected_oracle_image: str
    acceptance_binding: PrimaryEvidenceBinding
    acceptance_bytes: bytes
    acceptance_oracle_sha256: str
    observed_issue_body_sha256: str
    prior_binding: PrimaryEvidenceBinding
    prior_observation: str
    prior_pr_number: int | None = None


def _digest_valid(value: Any) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def plan_accepted_primary_pr(
    api: Any, recipe: BootstrapRecipe, base: str, attempt_sha256: str, *,
    read_verified_owner: Callable[[str], PrimaryOwnerObservation | None],
    now: datetime | None = None,
) -> dict:
    """Read-only primary-provider Owner adapter; no execution or writer admission."""
    _sha(base, "primary source base SHA")
    if not _digest_valid(attempt_sha256):
        raise WritebackRejected("invalid primary attempt locator")
    observed = read_verified_owner(attempt_sha256)
    if type(observed) is not PrimaryOwnerObservation:
        raise WritebackRejected("independent primary Owner evidence unavailable")
    original, retained = observed.original_sha256, observed.retained_bytes
    if (type(original) is not dict or type(retained) is not dict
            or not original or set(original) != set(retained)
            or not set(recipe.paths).issubset(original)
            or any(type(p) is not str or not _digest_valid(h) for p, h in original.items())
            or any(type(raw) is not bytes for raw in retained.values())):
        raise WritebackRejected("primary source closure mismatch")
    locator = observed.locator
    locator_hashes = {"proposal_sha256", "scope_sha256", "source_task_sha256",
                      "oracle_support_manifest_sha256"}
    if (type(observed.stable_key) is not str
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", observed.stable_key)
            or type(locator) is not dict
            or set(locator) != locator_hashes | {"can_execute", "stable_key"}
            or locator["can_execute"] is not False
            or locator["stable_key"] != observed.stable_key
            or not all(_digest_valid(locator[k]) for k in locator_hashes)
            or not all(_digest_valid(v) for v in (observed.source_sha256,
                                                 observed.result_sha256, observed.prompt_sha256))
            or type(observed.source_url) is not str or not observed.source_url
            or type(observed.card_id) is not str or not observed.card_id
            or type(observed.oracle_modules) is not tuple or not observed.oracle_modules
            or any(type(m) is not str or not m for m in observed.oracle_modules)):
        raise WritebackRejected("primary Owner identity incomplete")
    snapshot = _native_json(observed.snapshot_bytes)
    actual = {p: _native_digest(raw) for p, raw in retained.items()}
    changed = sorted(p for p, digest in actual.items() if digest != original[p])
    if not changed or not set(changed).issubset(recipe.paths):
        raise WritebackRejected("primary retained change outside exact recipe")
    accepted = {p: actual[p] for p in recipe.paths}
    candidate = {p: retained[p] for p in recipe.paths}
    files, archive = package_generated_bytes(list(recipe.paths), recipe.limits, candidate)
    expected = {
        "status": "PRIMARY_RETAINED_CANDIDATE_OWNER_ARTIFACT_RETAINED",
        "stable_key": observed.stable_key, "source_head": base, "locator": locator,
        "source_url": observed.source_url, "source_sha256": observed.source_sha256,
        "card_id": observed.card_id, "result_sha256": observed.result_sha256,
        "prompt_sha256": observed.prompt_sha256, "attempt_sha256": attempt_sha256,
        "original_sha256": original, "snapshot_sha256": actual,
        "candidate_sha256": accepted, "changed_paths": changed,
        "candidate_archive_sha256": _native_digest(archive),
        "oracle_modules": list(observed.oracle_modules),
        "effects": 0, "quality_accepted": False, "can_execute": False,
        "can_publish": False, "can_authorize_execution": False,
    }
    if (snapshot != expected or type(snapshot.get("effects")) is not int
            or any(snapshot.get(k) is not False for k in
                   ("quality_accepted", "can_execute", "can_publish", "can_authorize_execution"))
            or snapshot["locator"]["can_execute"] is not False):
        raise WritebackRejected("primary retained snapshot mismatch")
    binding = PrimaryEvidenceBinding(
        recipe.repository, recipe.repository_id, recipe.owning_issue, recipe.recipe_id,
        base, observed.stable_key, attempt_sha256, _native_digest(observed.snapshot_bytes),
        tuple(sorted(accepted.items())),
    )
    for item in (observed.oracle_binding, observed.acceptance_binding, observed.prior_binding):
        if (type(item) is not PrimaryEvidenceBinding or type(item.repository_id) is not int
                or type(item.owning_issue) is not int or item != binding):
            raise WritebackRejected("independent primary evidence binding mismatch")
    oracle = _native_json(observed.oracle_bytes)
    oracle_pins = {"key": observed.stable_key, "head": base,
                   "attempt_sha256": attempt_sha256, "snapshot_sha256": binding.snapshot_sha256,
                   "oracle_modules": list(observed.oracle_modules)}
    if any(oracle.get(k) != v for k, v in oracle_pins.items()):
        raise WritebackRejected("primary oracle snapshot binding mismatch")
    oracle_digest = _check_owner_acceptance(recipe, observed, now)
    plan = _plan_accepted_bytes(api, recipe, base, candidate, accepted, oracle_digest,
                                _native_digest(observed.acceptance_bytes),
                                observed.prior_observation, observed.prior_pr_number,
                                packaged=(files, archive))
    return {**plan, "primary_attempt_sha256": attempt_sha256}



def plan_accepted_native_pr(
    api: Any, recipe: BootstrapRecipe, base: str, attempt_id: str,
    *, read_accepted_result: Callable[[str], AcceptedNativeResult | None],
) -> dict:
    """Bridge the existing trusted source owner to read-only package/plan.

    The owner reader, not this bridge, authenticates source/attempt/acceptance
    records. It must be a fixed trusted adapter, never a callable supplied by
    producer data. Prior ABSENT is an advisory observation tied to the attempt.
    The existing planner independently reads the current branch/PR state; this
    is not an atomic absence guarantee or admission for a later writer, which
    must perform its existing effect-time checks. This function performs no
    new admission, writer or wake.
    """
    _sha(base, "native source base SHA")
    if type(attempt_id) is not str or not re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", attempt_id
    ):
        raise WritebackRejected("invalid native attempt locator")
    result = read_accepted_result(attempt_id)
    if (type(result) is not AcceptedNativeResult
            or result.attempt_id != attempt_id
            or result.repository != recipe.repository
            or type(result.repository_id) is not int
            or result.repository_id != recipe.repository_id
            or type(result.owning_issue) is not int
            or result.owning_issue != recipe.owning_issue
            or result.source_head != base
            or result.terminal_status != "done"
            or result.attempt_status != "succeeded"):
        raise WritebackRejected("independently accepted native result unavailable")
    plan = _plan_accepted_bytes(api, recipe, base, result.changed_bytes,
                                result.accepted_sha256, result.oracle_receipt_sha256,
                                result.acceptance_receipt_sha256,
                                result.prior_observation, result.prior_pr_number)
    return {**plan, "native_attempt_id": attempt_id}


def _plan_accepted_bytes(api: Any, recipe: BootstrapRecipe, base: str,
                         changed_bytes: dict[str, bytes], accepted_sha256: dict[str, str],
                         oracle_receipt_sha256: str, acceptance_receipt_sha256: str,
                         prior_observation: str, prior_pr_number: int | None, *,
                         packaged: tuple[list[dict], bytes] | None = None) -> dict:
    if (type(changed_bytes) is not dict or not changed_bytes
            or type(accepted_sha256) is not dict
            or set(changed_bytes) != set(recipe.paths)
            or set(accepted_sha256) != set(changed_bytes)
            or any(type(raw) is not bytes or
                   hashlib.sha256(raw).hexdigest() != accepted_sha256[path]
                   for path, raw in changed_bytes.items())
            or any(type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for digest in (oracle_receipt_sha256, acceptance_receipt_sha256))):
        raise WritebackRejected("accepted native bytes or independent receipt mismatch")
    if not ((prior_observation == "ABSENT" and prior_pr_number is None)
            or (prior_observation == "VERIFIED_REPLAY"
                and type(prior_pr_number) is int and prior_pr_number > 0)):
        raise WritebackRejected("native prior effect observation unavailable")
    files, archive = (packaged if packaged is not None else
                      package_generated_bytes(list(recipe.paths), recipe.limits,
                                              changed_bytes))
    plan = plan_new_pr(api, recipe, base, files, archive)
    if plan["status"] == "NO_OP":
        raise WritebackRejected("native result has no meaningful current change")
    if prior_observation == "VERIFIED_REPLAY":
        if (plan["status"] != "NO_OP_REPLAY"
                or plan["pr_number"] != prior_pr_number):
            raise WritebackRejected("native prior PR readback mismatch")
    elif plan["status"] != "CREATE_BRANCH":
        raise WritebackRejected("native prior effect not correlated to accepted attempt")
    return {**plan, "oracle_receipt_sha256": oracle_receipt_sha256,
            "acceptance_receipt_sha256": acceptance_receipt_sha256}

def _execute_admitted_new_pr(api: Any, recipe: BootstrapRecipe, base: str,
                            files: list[dict], archive: bytes) -> dict:
    """Dormant effect core, exercised ONLY with fake transport in tests.

    No production caller may import this until independently accepted scoped
    transport, producer authentication and Human approval exist. The reviewed
    adapter must enforce repository, exact branch, exact bytes and endpoints.
    This helper itself is not authentication or authorization.
    """
    payload, verified, branch, tree, receipt = _prepare(api, recipe, base, files, archive)
    if payload["status"] == "NO_OP":
        return {"status": "NO_OP", "writes_performed": False}
    state = _observe(api, recipe, branch, base, receipt, verified, payload["changes"])
    if state["status"] == "NO_OP_REPLAY":
        return {**state, "writes_performed": False}
    if state["status"] == "CREATE_BRANCH":
        _read_base(api, recipe, base)
        head = _build_verified_commit(api, base_head=base, base_tree=tree,
                                      changes=payload["changes"], verified=verified,
                                      message=_message(receipt))
        _verify_commit(api, base, head, receipt, verified, payload["changes"])
        _read_base(api, recipe, base)
        # Create only a new ref. Never PATCH an existing ref or force an update.
        api.post("/git/refs", {"ref": "refs/heads/" + branch, "sha": head})
        state = _observe(api, recipe, branch, base, receipt, verified, payload["changes"])
    if state["status"] != "CREATE_PR":
        raise WritebackRejected("unexpected branch/PR state after creation")
    # No atomic expected-head field exists on PR creation. Re-read the exact
    # branch and main just before the request; postread detects remaining race.
    latest = _observe(api, recipe, branch, base, receipt, verified, payload["changes"])
    if latest != state:
        raise WritebackRejected("branch or PR changed before creation")
    _read_base(api, recipe, base)
    body = (
        f"Owning-Issue: #{recipe.owning_issue}\n\n"
        "- Formal review required: yes\n"
        "- Different reviewer required: yes\n"
        "- Implementer-System: generated-artifact\n"
        "- Implementer-Model: deterministic-v1\n\n"
        "Generated-PR-Bootstrap-V1: sha256:" + receipt
    )
    api.post("/pulls", {"title": "chore: apply verified generated artifacts",
                       "body": body,
                       "head": branch, "base": "main"})
    state = _observe(api, recipe, branch, base, receipt, verified, payload["changes"])
    if state["status"] != "NO_OP_REPLAY":
        raise WritebackRejected("post-create PR readback not established")
    _read_base(api, recipe, base)
    return {**state, "status": "PR_CREATED", "writes_performed": True,
            "ci_verified": False}
