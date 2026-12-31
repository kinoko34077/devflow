"""Source-neutral first-PR engine, deliberately NOT activated.

A future independently admitted writer must provide an authenticated narrow
transport and reviewed recipe. There is no CLI, token loading, registry entry,
scheduler or production activation. The public entry is READ ONLY.
"""
from __future__ import annotations

import hashlib
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable

from tools.generated_artifact_contract import manifest_digest, validate_payload_and_plan
from tools.generated_artifact_packager import package_generated_bytes
from tools.generated_artifact_writer import (
    WritebackRejected, _build_verified_commit, _extract_again, _mapping,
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
             archive: bytes) -> tuple[dict, dict[str, bytes], str, str]:
    tree = _read_base(api, recipe, base)
    paths = list(recipe.paths)
    # Validate the exact trusted recipe and ZIP before any path-based Git reads.
    validate_payload_and_plan(paths, recipe.limits, files, archive, existing_files={})
    before = _read_files(api, tree, paths)
    payload = validate_payload_and_plan(paths, recipe.limits, files, archive, existing_files=before)
    verified = _extract_again(archive, {"files": files}, recipe.limits["max_file_bytes"])
    receipt = _receipt(recipe, base, files)
    branch = "artifact/writeback-" + recipe.recipe_id + "/" + receipt
    return payload, verified, branch, tree


def plan_new_pr(api: Any, recipe: BootstrapRecipe, base: str, files: list[dict],
                archive: bytes) -> dict:
    """Authenticated reads only; never accepts a caller claim as write authority."""
    payload, verified, branch, tree = _prepare(api, recipe, base, files, archive)
    receipt = _receipt(recipe, base, files)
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
    if (type(result.changed_bytes) is not dict or not result.changed_bytes
            or type(result.accepted_sha256) is not dict
            or set(result.changed_bytes) != set(recipe.paths)
            or set(result.accepted_sha256) != set(result.changed_bytes)
            or any(type(raw) is not bytes or
                   hashlib.sha256(raw).hexdigest() != result.accepted_sha256[path]
                   for path, raw in result.changed_bytes.items())
            or any(type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for digest in (result.oracle_receipt_sha256, result.acceptance_receipt_sha256))):
        raise WritebackRejected("accepted native bytes or independent receipt mismatch")
    if not ((result.prior_observation == "ABSENT" and result.prior_pr_number is None)
            or (result.prior_observation == "VERIFIED_REPLAY"
                and type(result.prior_pr_number) is int and result.prior_pr_number > 0)):
        raise WritebackRejected("native prior effect observation unavailable")
    files, archive = package_generated_bytes(list(recipe.paths), recipe.limits,
                                            result.changed_bytes)
    plan = plan_new_pr(api, recipe, base, files, archive)
    if plan["status"] == "NO_OP":
        raise WritebackRejected("native result has no meaningful current change")
    if result.prior_observation == "VERIFIED_REPLAY":
        if (plan["status"] != "NO_OP_REPLAY"
                or plan["pr_number"] != result.prior_pr_number):
            raise WritebackRejected("native prior PR readback mismatch")
    elif plan["status"] != "CREATE_BRANCH":
        raise WritebackRejected("native prior effect not correlated to accepted attempt")
    return {**plan, "native_attempt_id": attempt_id,
            "oracle_receipt_sha256": result.oracle_receipt_sha256,
            "acceptance_receipt_sha256": result.acceptance_receipt_sha256}

def _execute_admitted_new_pr(api: Any, recipe: BootstrapRecipe, base: str,
                            files: list[dict], archive: bytes) -> dict:
    """Dormant effect core, exercised ONLY with fake transport in tests.

    No production caller may import this until independently accepted scoped
    transport, producer authentication and Human approval exist. The reviewed
    adapter must enforce repository, exact branch, exact bytes and endpoints.
    This helper itself is not authentication or authorization.
    """
    payload, verified, branch, tree = _prepare(api, recipe, base, files, archive)
    receipt = _receipt(recipe, base, files)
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
