"""Source-only #209 initial publication/retirement reconciliation contract.

Existing immutable comments are the journal; this module is not a writer or
an execution authority. Incomplete history or ambiguous evidence fails closed.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from .maintenance_supply import MaintenanceSupplyError, _canonical_hash, _sha
from .github_issue_trust import is_trusted_issue_author

INTENT = "<!-- devflow-initial-supply-intent:v1 -->"
PUBLISHED = "<!-- devflow-initial-supply-transition:v1 -->"
RETIRED = "<!-- devflow-initial-supply-retirement:v1 -->"
FIELDS = {"operation_id", "action", "task", "control_ref", "publication_id",
          "binding_sha256", "publisher_execution_attempt_id", "operation_execution_attempt_id",
          "review_ref", "before_raw_sha256", "after_raw_sha256"}
ATTEMPT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
CONTROL = re.compile(r"kinoko34077/devflow#[1-9][0-9]*")
TASK = re.compile(r"kinoko34077/[A-Za-z0-9_.-]+#[1-9][0-9]*")
REVIEW = re.compile(r"https://github.com/kinoko34077/devflow/issues/209#issuecomment-[1-9][0-9]*")


def raw_digest(body):
    if not isinstance(body, str):
        raise MaintenanceSupplyError("journal raw body unavailable")
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def intent_for(*, action, task, control_ref, publication_id, binding_sha256,
               publisher_attempt, operation_attempt, review_ref, before_raw_sha256, after_raw_sha256):
    value = {"action":action, "task":task, "control_ref":control_ref,
             "publication_id":publication_id, "binding_sha256":binding_sha256,
             "publisher_execution_attempt_id":publisher_attempt, "operation_execution_attempt_id":operation_attempt,
             "review_ref":review_ref, "before_raw_sha256":before_raw_sha256,
             "after_raw_sha256":after_raw_sha256}
    value["operation_id"] = _canonical_hash(value)
    _validate_intent(value)
    return value


def _validate_intent(value):
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise MaintenanceSupplyError("journal intent fields invalid")
    for key in ("operation_id", "publication_id", "binding_sha256", "before_raw_sha256", "after_raw_sha256"):
        _sha(value[key], key)
    for key, regex in (("task", TASK), ("control_ref", CONTROL), ("review_ref", REVIEW),
        ("publisher_execution_attempt_id", ATTEMPT), ("operation_execution_attempt_id", ATTEMPT)):
        if not isinstance(value[key], str) or regex.fullmatch(value[key]) is None:
            raise MaintenanceSupplyError("journal intent identity invalid")
    equal_attempt = value["publisher_execution_attempt_id"] == value["operation_execution_attempt_id"]
    if (value["action"] not in ("PUBLISH", "RETIRE")
            or equal_attempt != (value["action"] == "PUBLISH")
            or value["before_raw_sha256"] == value["after_raw_sha256"]
            or value["operation_id"] != _canonical_hash({k:v for k,v in value.items() if k!="operation_id"})):
        raise MaintenanceSupplyError("journal intent derivation invalid")


def terminal_for(intent):
    _validate_intent(intent)
    common = {key:intent[key] for key in ("task","control_ref","publication_id",
                                           "binding_sha256","publisher_execution_attempt_id")}
    if intent["action"] == "PUBLISH":
        return PUBLISHED, {**common, "review_ref":intent["review_ref"]}
    return RETIRED, {**common, "retirer_execution_attempt_id":intent["operation_execution_attempt_id"],
                     "authority_granted":False}


def render_intent(intent):
    _validate_intent(intent)
    return INTENT + "\n" + json.dumps(intent, sort_keys=True, ensure_ascii=False)


def _unique(pairs):
    result = {}
    for key, item in pairs:
        if key in result:
            raise MaintenanceSupplyError("journal duplicate field")
        result[key] = item
    return result


def _time(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise MaintenanceSupplyError("journal timestamp absent")
    return datetime.fromisoformat(value[:-1] + "+00:00")


def parse_history(comments, *, control_ref, now):
    """Return verified intents and their terminal IDs for the selected Control.

    The caller guarantees complete bounded pagination; array shape cannot
    itself prove completeness. A structurally invalid journal record cannot
    be ignored as unrelated because its Control identity is then ambiguous.
    """
    if not isinstance(comments,list) or len(comments)>500 or not CONTROL.fullmatch(control_ref):
        raise MaintenanceSupplyError("journal history incomplete or invalid")
    records = []
    ids = set()
    for comment in comments:
        if not isinstance(comment,dict):
            raise MaintenanceSupplyError("journal history item malformed")
        number = comment.get("id")
        if type(number) is not int or number<=0 or number in ids:
            raise MaintenanceSupplyError("journal history duplicate or invalid comment identity")
        ids.add(number)
        body = comment.get("body")
        if not isinstance(body,str):
            raise MaintenanceSupplyError("journal history body missing")
        first = body.split("\n",1)[0]
        if first not in (INTENT,PUBLISHED,RETIRED):
            if first.startswith("<!-- devflow-initial-supply-") and first != "<!-- devflow-initial-supply-review:v1 -->":
                raise MaintenanceSupplyError("journal marker unknown")
            continue
        if (comment.get("html_url") != f"https://github.com/kinoko34077/devflow/issues/209#issuecomment-{number}"
                or comment.get("issue_url") != "https://api.github.com/repos/kinoko34077/devflow/issues/209"
                or not is_trusted_issue_author(comment) or comment.get("user",{}).get("login")!="kinoko34077"
                or comment.get("created_at") != comment.get("updated_at")
                or _time(comment.get("created_at"))>_time(now)):
            raise MaintenanceSupplyError("journal record identity or edit invalid")
        try:
            payload=json.loads(body.split("\n",1)[1],object_pairs_hook=_unique)
        except (ValueError,IndexError):
            raise MaintenanceSupplyError("journal payload malformed") from None
        if not isinstance(payload,dict) or not isinstance(payload.get("control_ref"),str) or not CONTROL.fullmatch(payload["control_ref"]):
            raise MaintenanceSupplyError("journal Control identity invalid")
        if first==INTENT:
            _validate_intent(payload)
        else:
            common={"task","control_ref","publication_id","binding_sha256","publisher_execution_attempt_id"}
            extra={"review_ref"} if first==PUBLISHED else {"retirer_execution_attempt_id","authority_granted"}
            if (set(payload)!=common|extra or not isinstance(payload["task"],str) or not TASK.fullmatch(payload["task"])
                    or not isinstance(payload["publisher_execution_attempt_id"],str) or not ATTEMPT.fullmatch(payload["publisher_execution_attempt_id"])):
                raise MaintenanceSupplyError("journal terminal fields invalid")
            for key in ("publication_id","binding_sha256"):
                _sha(payload[key],key)
            if first==PUBLISHED:
                if not isinstance(payload["review_ref"],str) or not REVIEW.fullmatch(payload["review_ref"]):
                    raise MaintenanceSupplyError("journal terminal review ref invalid")
            elif (not isinstance(payload["retirer_execution_attempt_id"],str) or not ATTEMPT.fullmatch(payload["retirer_execution_attempt_id"])
                    or payload["retirer_execution_attempt_id"]==payload["publisher_execution_attempt_id"]
                    or payload["authority_granted"] is not False):
                raise MaintenanceSupplyError("journal retirement terminal invalid")
        records.append((number,first,payload,_time(comment["created_at"])))
    intents={}
    terminals={}
    attempts=set()
    active=None
    for number,marker,payload,created in sorted(records,key=lambda row:row[0]):
        if payload["control_ref"]!=control_ref:
            continue
        if marker==INTENT:
            ident=payload["operation_id"]
            attempt=payload["operation_execution_attempt_id"]
            if ident in intents or attempt in attempts or set(intents)-set(terminals):
                raise MaintenanceSupplyError("journal duplicate or overlapping intent")
            if payload["action"]=="PUBLISH" and active is not None:
                raise MaintenanceSupplyError("journal prior publication not retired")
            if payload["action"]=="RETIRE" and (active is None or any(
                    payload[key]!=active[key] for key in ("task","publication_id","binding_sha256",
                                                           "publisher_execution_attempt_id","review_ref"))):
                raise MaintenanceSupplyError("journal retirement lacks matching published lifecycle")
            intents[ident]=(payload,number,created)
            attempts.add(attempt)
        else:
            matches=[ident for ident,(intent,_,at) in intents.items()
                     if created>=at and terminal_for(intent)[0]==marker
                     and _canonical_hash(terminal_for(intent)[1])==_canonical_hash(payload)]
            if len(matches)!=1 or matches[0] in terminals:
                raise MaintenanceSupplyError("journal unmatched or duplicate terminal")
            terminals[matches[0]]=number
            intent=intents[matches[0]][0]
            active=intent if intent["action"]=="PUBLISH" else None
    return {"active_publication":active, "intents":{key:value[0] for key,value in intents.items()},
            "terminal_ids":terminals,"pending":[key for key in intents if key not in terminals]}


def reconcile_observation(intent, body, *, canonical_control_verified):
    """Read-only classification. Before-match does not prove no late effect."""
    _validate_intent(intent)
    if canonical_control_verified is not True:
        return "HOLD_CONTROL_UNKNOWN"
    observed = raw_digest(body)
    if observed==intent["after_raw_sha256"]:
        return "AFTER_MATCH_RECONCILIATION_EVIDENCE_ONLY"
    if observed==intent["before_raw_sha256"]:
        return "HOLD_BEFORE_MATCH_NOT_PROOF_OF_NO_EFFECT"
    return "HOLD_RAW_DRIFT"
