"""Explicit manager-only bridge: fresh scoped evidence to the existing merge effect.

No workflow/event dispatch, authority acquisition, retry or Owner close. The
managing caller must already have ordinary merge authorization; a typed Owner
comment or CLI flag is not itself an authorization grant.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from tools.github_issue_trust import OWNER_ID
from tools.ci_github_evidence import (read_pr_verification, read_native_candidate_evidence,
                                     read_reviewed_native_producer, NativeProducerInputError)
from tools.development_reconciler import Decision, execute_merge
from tools.devflow_mcp_core import GitHubReader, DevflowMCPError
from tools.pr_scope_source import collect_scope_candidate, locate_manager_scope_marker, ScopeSourceError
from tools.marker_json import _reject_duplicate_json_keys
from tools.review_readiness import (_github_review_packet_with_reader,
                                    _github_source_readers, _yes_no_field, evaluate)

REPO = 'kinoko34077/devflow'
ACTOR = OWNER_ID
REPOSITORY_ID = 1385584542
API = f'https://api.github.com/repos/{REPO}'
WEB = f'https://github.com/{REPO}'
SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'[0-9a-f]{64}')
CLOSE_QUERY = '''query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { nameWithOwner pullRequest(number: $number) {
    number url headRefOid closingIssuesReferences(first: 1) {
      totalCount nodes { id } pageInfo { hasNextPage }
    }
  } }
}'''


class Hold(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise Hold(reason)


def gh(*args, input=None):
    return subprocess.run(['gh', *args], input=input, capture_output=True, text=True, check=True, timeout=45)


def intent_dir():
    # Existing private manager staging on the one designated Loft manager.
    # No caller-specified path, no public receipt, no new queue or DB.
    return Path.home() / '.local/state/kinotch-openclaw-workboard/reviewed-candidates'


def intent_path(number, head):
    path = intent_dir()
    try:
        info = path.lstat()
        require(path.is_absolute() and path.resolve(strict=True) == path
                and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                and not (stat.S_IMODE(info.st_mode) & 0o077), 'MANAGER_PRIVATE_INTENT_DIR_UNVERIFIED')
    except OSError:
        raise Hold('MANAGER_PRIVATE_INTENT_DIR_UNAVAILABLE') from None
    # One durable tombstone per canonical PR also excludes concurrent new
    # heads; the receipt body binds the exact head and base. A later head
    # needs independent reconciliation of the old attempt, not a new ID.
    return path / f'pr-scope-merge-intent-{number}.json'


def reserve_intent(path, payload):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise Hold('PR_EFFECT_INTENT_EXISTS_READBACK_ONLY') from None
    # Even incomplete intent is a tombstone. Never unlink or overwrite on
    # crash/error; an unresolved attempt requires a separate manager decision.
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(payload, stream, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)



INTENT_FIELDS = {'repository', 'pr_number', 'head_sha', 'base_sha', 'tree_sha',
                 'owner_ref', 'policy_sha256', 'intent_created_at', 'status'}


def read_intent(path, number):
    """Read and validate the existing one-use tombstone without modifying it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
                    and stat.S_IMODE(before.st_mode) == 0o600 and before.st_nlink == 1
                    and 0 < before.st_size <= 4096, 'PR_EFFECT_INTENT_INVALID')
            raw = stream.read(4097)
            after = os.fstat(stream.fileno())
            current = path.lstat()
            signature = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                                      info.st_mode, info.st_uid, info.st_nlink)
            require(len(raw) == before.st_size and signature(before) == signature(after) == signature(current),
                    'PR_EFFECT_INTENT_CHANGED_DURING_READ')
        obj = json.loads(raw, object_pairs_hook=lambda pairs:
                         _reject_duplicate_json_keys(pairs, label='merge intent'))
        require(type(obj) is dict and set(obj) == INTENT_FIELDS and obj['repository'] == REPO
                and type(obj['pr_number']) is int and obj['pr_number'] == number
                and all(isinstance(obj[key], str) and SHA.fullmatch(obj[key])
                        for key in ('head_sha', 'base_sha', 'tree_sha'))
                and isinstance(obj['owner_ref'], str) and re.fullmatch(r'kinoko34077/devflow#[1-9][0-9]*', obj['owner_ref'])
                and isinstance(obj['policy_sha256'], str) and DIGEST.fullmatch(obj['policy_sha256'])
                and obj['status'] == 'ONE_USE_INTENT_NOT_PROOF_OF_EFFECT'
                and isinstance(obj['intent_created_at'], str)
                and datetime.fromisoformat(obj['intent_created_at']).tzinfo is not None,
                'PR_EFFECT_INTENT_INVALID')
        return obj
    except Hold:
        raise
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise Hold('PR_EFFECT_INTENT_INVALID') from None


def native_merged_receipt(get_json, pr, *, base, tree, repository=REPO):
    require(pr.get('state') == 'closed' and pr.get('merged') is True, 'NATIVE_MERGE_NOT_CONFIRMED')
    commit_sha = pr.get('merge_commit_sha')
    require(isinstance(commit_sha, str) and SHA.fullmatch(commit_sha), 'MERGED_SHA_UNKNOWN')
    commit = get_json(f'https://api.github.com/repos/{repository}/git/commits/{commit_sha}')
    require(commit.get('sha') == commit_sha and (commit.get('tree') or {}).get('sha') == tree
            and [p.get('sha') for p in commit.get('parents', [])] == [base],
            'POSTMERGE_TREE_OR_PARENT_UNCONFIRMED')
    return {'merge_sha': commit_sha, 'tree_sha': tree, 'base_sha': base}


def reconcile_intent(get_json, path, number, pr):
    result = {'status': 'NEEDS_EVIDENCE', 'applied': False, 'attempted': False,
              'canonical_pr_ref': f'{REPO}#{number}', 'prior_effect_attribution': 'UNPROVEN'}
    try:
        intent = read_intent(path, number)
        result['intent_head_sha'] = intent['head_sha']
        require((pr.get('head') or {}).get('sha') == intent['head_sha'],
                'PR_EFFECT_INTENT_HEAD_CHANGED_RECONCILIATION_REQUIRED')
        require(pr.get('merged') is True, 'PR_EFFECT_INTENT_EXISTS_READBACK_ONLY')
        receipt = native_merged_receipt(get_json, pr, base=intent['base_sha'], tree=intent['tree_sha'])
        return {**result, 'status': 'EXPECTED_MERGED_STATE_OBSERVED', 'receipt': receipt,
                'head_sha': intent['head_sha'], 'owner_ref': intent['owner_ref']}
    except Hold as exc:
        return {**result, 'reason': str(exc)}
    except (DevflowMCPError, OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return {**result, 'reason': 'PR_EFFECT_INTENT_READBACK_UNAVAILABLE'}


def current_release(get_json, root: Path):
    def git(*args):
        return subprocess.run(['git', '-C', str(root), *args], capture_output=True,
                              text=True, check=True, timeout=15).stdout.strip()
    head = git('rev-parse', 'HEAD')
    remote = get_json(f'{API}/commits/main')
    require(SHA.fullmatch(head) is not None and remote.get('sha') == head
            and not git('status', '--porcelain', '--untracked-files=all'), 'MANAGER_RELEASE_NOT_CURRENT_CLEAN_MAIN')


def authority_context(get_json, digest):
    actor = get_json('https://api.github.com/user')
    repo = get_json(API)
    policy = get_json(f'{API}/issues/760')
    require(actor.get('id') == ACTOR and actor.get('login') == 'kinoko34077'
            and repo.get('full_name') == REPO and repo.get('default_branch') == 'main'
            and repo.get('private') is False and (repo.get('owner') or {}).get('id') == ACTOR
            and (repo.get('permissions') or {}).get('push') is True, 'MANAGER_CANONICAL_ACTOR_OR_REPO_UNVERIFIED')
    require(policy.get('number') == 760 and policy.get('html_url') == f'{WEB}/issues/760'
            and policy.get('state') == 'open' and (policy.get('user') or {}).get('id') == ACTOR
            and isinstance(policy.get('body'), str)
            and hashlib.sha256(policy['body'].encode()).hexdigest() == digest,
            'MANAGER_POLICY_REVISION_CHANGED')


def verify_native_pr(pr, number, head, base):
    base_obj = pr.get('base') or {}
    require(pr.get('number') == number and pr.get('html_url') == f'{WEB}/pull/{number}'
            and (base_obj.get('repo') or {}).get('full_name') == REPO
            and base_obj.get('ref') == 'main' and (pr.get('head') or {}).get('sha') == head,
            'PR_TARGET_IDENTITY_CHANGED')
    if pr.get('merged') is not True:
        require(pr.get('state') == 'open' and pr.get('draft') is False and base_obj.get('sha') == base,
                'PR_STATE_OR_BASE_CHANGED')
    return pr


def native_pr(get_json, number, head, base):
    return verify_native_pr(get_json(f'{API}/pulls/{number}'), number, head, base)


def native_no_closures(get_graphql, number, head):
    graph = get_graphql(CLOSE_QUERY, {'owner': 'kinoko34077', 'name': 'devflow', 'number': number})
    repo = (graph.get('data') or {}).get('repository') or {}
    pr = repo.get('pullRequest') or {}
    refs = pr.get('closingIssuesReferences') or {}
    require(not graph.get('errors') and repo.get('nameWithOwner') == REPO
            and pr.get('number') == number and pr.get('url') == f'{WEB}/pull/{number}'
            and pr.get('headRefOid') == head and type(refs.get('totalCount')) is int
            and refs['totalCount'] == 0 and refs.get('nodes') == []
            and (refs.get('pageInfo') or {}).get('hasNextPage') is False,
            'NATIVE_CLOSING_OWNER_RELATION_NOT_EMPTY_OR_UNKNOWN')


NATIVE_WRITER_QUERY = """query($owner:String!,$name:String!,$after:String){
 repository(owner:$owner,name:$name){
  nameWithOwner isPrivate owner{login ... on User{databaseId}}
  mergeQueue(branch:"main"){id}
  pullRequests(first:100,after:$after,states:[OPEN],baseRefName:"main"){
   totalCount pageInfo{hasNextPage endCursor}
   nodes{number url headRefOid baseRefName baseRefOid baseRepository{nameWithOwner}
    isDraft state merged isInMergeQueue isMergeQueueEnabled
    autoMergeRequest{enabledAt} mergeQueueEntry{id}
    agentMerge{enrollment{enabled} status{activeSession{__typename}}}
   }
  }
 }
}"""


def verify_no_native_integration_writer(get_graphql, number, head, base):
    """Observe actual automatic native writers, not all open non-draft PRs.

    This does not prove absence of arbitrary manual/API writers or an atomic
    base CAS. The separately admitted single-manager operational boundary,
    exact target re-read and native protection still govern the effect.
    """
    after = None
    cursors, seen = set(), set()
    expected_count = None
    target_seen = False

    def present(value, field):
        require(value is None or (type(value) is dict and set(value) == {field}
                and isinstance(value[field], str) and bool(value[field])),
                'NATIVE_WRITER_STATE_UNKNOWN')
        return value is not None

    while True:
        graph = get_graphql(NATIVE_WRITER_QUERY, {
            'owner': 'kinoko34077', 'name': 'devflow', 'after': after})
        require(type(graph) is dict and not graph.get('errors')
                and type(graph.get('data')) is dict, 'NATIVE_WRITER_STATE_UNKNOWN')
        repo = graph['data'].get('repository')
        require(type(repo) is dict and repo.get('nameWithOwner') == REPO
                and repo.get('isPrivate') is False
                and repo.get('owner') == {'login': 'kinoko34077', 'databaseId': ACTOR}
                and 'mergeQueue' in repo, 'NATIVE_WRITER_STATE_UNKNOWN')
        require(not present(repo['mergeQueue'], 'id'), 'OTHER_POTENTIAL_DEVFLOW_MAIN_MERGE_HOLD')
        conn = repo.get('pullRequests')
        require(type(conn) is dict and type(conn.get('nodes')) is list
                and len(conn['nodes']) <= 100 and type(conn.get('totalCount')) is int
                and conn['totalCount'] >= 0 and type(conn.get('pageInfo')) is dict,
                'NATIVE_WRITER_STATE_UNKNOWN')
        if expected_count is None:
            expected_count = conn['totalCount']
        require(conn['totalCount'] == expected_count, 'NATIVE_WRITER_STATE_UNKNOWN')
        for node in conn['nodes']:
            require(type(node) is dict, 'NATIVE_WRITER_STATE_UNKNOWN')
            n = node.get('number'); current_head = node.get('headRefOid'); current_base = node.get('baseRefOid')
            require(type(n) is int and n > 0 and n not in seen
                    and node.get('url') == f'{WEB}/pull/{n}'
                    and node.get('state') == 'OPEN' and node.get('merged') is False
                    and node.get('baseRefName') == 'main'
                    and node.get('baseRepository') == {'nameWithOwner': REPO}
                    and isinstance(current_head, str) and SHA.fullmatch(current_head)
                    and isinstance(current_base, str) and SHA.fullmatch(current_base)
                    and type(node.get('isDraft')) is bool, 'NATIVE_WRITER_STATE_UNKNOWN')
            seen.add(n)
            if n == number:
                require(current_head == head and current_base == base and node['isDraft'] is False,
                        'NATIVE_WRITER_TARGET_CHANGED')
                target_seen = True
            require(type(node.get('isInMergeQueue')) is bool
                    and type(node.get('isMergeQueueEnabled')) is bool
                    and all(k in node for k in ('autoMergeRequest', 'mergeQueueEntry', 'agentMerge')),
                    'NATIVE_WRITER_STATE_UNKNOWN')
            auto = present(node['autoMergeRequest'], 'enabledAt')
            queue = present(node['mergeQueueEntry'], 'id')
            agent = node['agentMerge']
            require(type(agent) is dict and set(agent) == {'enrollment', 'status'},
                    'NATIVE_WRITER_STATE_UNKNOWN')
            enrollment, status = agent['enrollment'], agent['status']
            require(enrollment is None or (type(enrollment) is dict and set(enrollment) == {'enabled'}
                    and type(enrollment['enabled']) is bool), 'NATIVE_WRITER_STATE_UNKNOWN')
            require(status is None or (type(status) is dict and set(status) == {'activeSession'}),
                    'NATIVE_WRITER_STATE_UNKNOWN')
            active = False if status is None else present(status['activeSession'], '__typename')
            require(not (auto or queue or node['isInMergeQueue'] or node['isMergeQueueEnabled']
                         or (enrollment is not None and enrollment['enabled']) or active),
                    'OTHER_POTENTIAL_DEVFLOW_MAIN_MERGE_HOLD')
        page = conn['pageInfo']
        require(len(seen) <= expected_count and type(page.get('hasNextPage')) is bool,
                'NATIVE_WRITER_STATE_UNKNOWN')
        if page['hasNextPage'] is False:
            require(len(seen) == expected_count and target_seen, 'NATIVE_WRITER_STATE_UNKNOWN')
            return True
        cursor = page.get('endCursor')
        require(conn['nodes'] and len(seen) < expected_count and isinstance(cursor, str)
                and cursor and cursor not in cursors, 'NATIVE_WRITER_STATE_UNKNOWN')
        cursors.add(cursor)
        after = cursor


def candidate_tree(get_json, number, head, base, *, root=None):
    reader = GitHubReader(transport=lambda url, headers: get_json(url))
    proof = read_pr_verification(reader, REPO, number)
    candidate = proof.get('candidate') or {}
    native_head = reader.get_git_commit(REPO, head)
    head_tree = (native_head.get('tree') or {}).get('sha')
    tree = candidate.get('tree_sha')
    require(proof.get('status') == 'OBSERVED' and proof.get('head_sha') == head
            and proof.get('base_sha') == base and proof.get('live_base_sha') == base
            and candidate.get('status') == 'OBSERVED' and candidate.get('kind') == 'SYNTHETIC_MERGE'
            and native_head.get('sha') == head and isinstance(head_tree, str) and SHA.fullmatch(head_tree)
            and isinstance(tree, str) and SHA.fullmatch(tree),
            'CURRENT_SYNTHETIC_CANDIDATE_UNVERIFIED')
    # Existing cheap approved equal-tree path. Do not repeat run collection
    # solely because the same verified PR is being observed again.
    if tree == head_tree:
        return tree
    # A current distinct synthetic candidate can be tested without moving the
    # PR head. Only the already-reviewed native recipe and the common actual
    # checkout/job evidence can establish this; never substitute a local
    # merge-tree, stale run, or generic provider-independent receipt.
    require(root is not None, 'TESTED_HEAD_AND_CURRENT_CANDIDATE_TREE_NOT_EQUAL')
    try:
        producer, _ = read_reviewed_native_producer(
            root, base_sha=base, repository_id=REPOSITORY_ID, branch='main')
    except NativeProducerInputError as exc:
        raise Hold('CURRENT_NATIVE_PRODUCER_UNVERIFIED') from exc
    observed = read_native_candidate_evidence(reader, REPO, number, producer,
                                               now=datetime.now(timezone.utc))
    decision = observed.get('historical_candidate_decision') or {}
    require(observed.get('status') == 'OBSERVED'
            and observed.get('pr_head_sha') == head and observed.get('pr_base_sha') == base
            and observed.get('target_tree') == observed.get('checkout_tree') == tree
            and decision.get('action') == 'REUSE_CANDIDATE' and decision.get('reason') == 'EQUIVALENT_SUCCESS'
            and observed.get('tested_tree') is None and observed.get('can_skip_verification') is False,
            'CURRENT_SYNTHETIC_NATIVE_CI_EVIDENCE_UNVERIFIED')
    # This is the exact expected integration tree, not a new merge authority
    # or a skip assertion. The existing formal/native-required/source guards,
    # single writer, intent, exact head/base and post-merge receipt remain.
    return tree


def verify_effect_branch(get_json, base):
    branch = get_json(f'{API}/branches/main')
    protection = branch.get('protection') or {}
    checks = protection.get('required_status_checks') or {}
    require(branch.get('name') == 'main' and (branch.get('commit') or {}).get('sha') == base
            and branch.get('protected') is True and protection.get('enabled') is True
            and checks.get('enforcement_level') == 'everyone'
            and set(checks.get('contexts') or []) == {'verify', 'pr-owner-metadata'}
            and sorted((c.get('context'), c.get('app_id')) for c in checks.get('checks', []))
            == [('pr-owner-metadata', 15368), ('verify', 15368)],
            'CURRENT_BASE_OR_NON_BYPASS_CI_UNVERIFIED')


class Transport:
    def __init__(self, get_json, get_graphql, number, head, base, tree, digest, owner_ref, path, sender=gh, pre_reserve_guard=None):
        self.read, self.graph = get_json, get_graphql
        self.number, self.head, self.base, self.tree, self.digest, self.owner_ref = number, head, base, tree, digest, owner_ref
        self.sender = sender
        # An already-authorized management caller may add a final veto; it
        # cannot create permission or replace any existing source/native gate.
        self.pre_reserve_guard = pre_reserve_guard
        self.path = path
        self.attempted = False
        self.merge_receipt = None

    def get_pr(self, repository, number):
        require(repository == REPO and number == self.number, 'TRANSPORT_TARGET_MISMATCH')
        pr = native_pr(self.read, number, self.head, self.base)
        if pr.get('merged') is True:
            self.merge_receipt = native_merged_receipt(self.read, pr, base=self.base, tree=self.tree)
        return {'state': pr['state'], 'merged': pr.get('merged'), 'head_sha': self.head}

    def merge_pr(self, repository, number, expected_head_sha):
        require(repository == REPO and number == self.number and expected_head_sha == self.head
                and not self.attempted, 'TRANSPORT_TARGET_OR_ATTEMPT_MISMATCH')
        authority_context(self.read, self.digest)
        native_no_closures(self.graph, number, self.head)
        verify_effect_branch(self.read, self.base)
        if self.pre_reserve_guard is not None:
            try:
                admitted = self.pre_reserve_guard(repository, number, expected_head_sha)
            except Exception:
                raise Hold('MANAGER_PRE_RESERVE_VETO_UNAVAILABLE') from None
            require(admitted is True, 'MANAGER_PRE_RESERVE_VETO')
            # Recheck existing native/authority facts after the caller veto.
            # The default explicit manager path is unchanged.
            authority_context(self.read, self.digest)
            native_no_closures(self.graph, number, self.head)
            current = native_pr(self.read, number, self.head, self.base)
            require(current.get('merged') is False and current.get('state') == 'open',
                    'PR_STATE_OR_BASE_CHANGED')
            verify_effect_branch(self.read, self.base)
        # The shared effect, not its scheduler, owns the actual native
        # automatic-writer boundary. An unrelated open PR is not a writer.
        require(verify_no_native_integration_writer(self.graph, number, self.head, self.base) is True,
                'NATIVE_WRITER_STATE_UNKNOWN')
        reserve_intent(self.path, {'repository': REPO, 'pr_number': number, 'head_sha': self.head,
                                   'base_sha': self.base, 'tree_sha': self.tree, 'owner_ref': self.owner_ref,
                                   'policy_sha256': self.digest, 'intent_created_at': datetime.now(timezone.utc).isoformat(),
                                   'status': 'ONE_USE_INTENT_NOT_PROOF_OF_EFFECT'})
        self.attempted = True
        # If another native writer appears after durable reserve, suppress
        # the sender and retain the intent. This is not a retriable absence
        # of effect and does not prove an atomic base CAS.
        require(verify_no_native_integration_writer(self.graph, number, self.head, self.base) is True,
                'NATIVE_WRITER_STATE_UNKNOWN')
        try:
            # Fixed native merge endpoint. Unlike gh pr merge on a merge
            # queue, this request cannot enqueue an automatic future merge.
            payload = {'sha': self.head, 'merge_method': 'squash',
                       'commit_title': f'検証済み限定scope統合 (#{number})',
                       'commit_message': f'Refs {self.owner_ref}; PR #{number}'}
            self.sender('api', '--hostname', 'github.com', '--method', 'PUT',
                        f'repos/{REPO}/pulls/{number}/merge', '--input', '-', input=json.dumps(payload))
        except (OSError, subprocess.SubprocessError):
            # A lost response is not a failed effect. Let the existing effect
            # kernel perform exactly one native readback; never submit again.
            pass
        return True


def fresh_candidate(number, head, base, comment, *, readers, root=None, selected_comment=None):
    get_json, get_graphql = readers
    tree = candidate_tree(get_json, number, head, base, root=root)
    packet, _, _ = _github_review_packet_with_reader(REPO, number, readers=readers)
    pr, reviews, comments, verified = packet
    require((pr.get('head') or {}).get('sha') == head and (pr.get('base') or {}).get('sha') == base,
            'PR_EFFECT_SOURCE_TARGET_CHANGED')
    ready = evaluate(pr, reviews, comments, verified_codex_ids=verified)
    formal, _ = _yes_no_field(str(pr.get('body') or ''), 'Formal review required')
    different, _ = _yes_no_field(str(pr.get('body') or ''), 'Different reviewer required')
    obs = collect_scope_candidate(repository=REPO, pr_number=number, comment_id=comment,
                                  pr=pr, readiness=ready, formal_required=formal,
                                  different_required=different, get_json=get_json, get_graphql=get_graphql,
                                  native_reviews=reviews, now=datetime.now(timezone.utc),
                                  selected_comment=selected_comment)
    # Preserve a structured pre-effect collector reason for supervision.
    # This does not admit any candidate, reserve intent or expose raw errors.
    reason = obs.get('reason')
    if (obs.get('status') == 'NEEDS_EVIDENCE' and obs.get('read_only') is True
            and obs.get('can_authorize_execution') is False
            and obs.get('canonical_pr_ref') == f'{REPO}#{number}'
            and isinstance(reason, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{1,95}', reason)):
        raise Hold(reason)
    decision = obs.get('decision') or {}
    require(obs.get('status') == 'OBSERVED' and obs.get('read_only') is True
            and obs.get('can_authorize_execution') is False and obs.get('canonical_pr_ref') == f'{REPO}#{number}'
            and decision.get('disposition') == 'AUTO_ADVANCE' and decision.get('transition') == 'MERGE_PR'
            and decision.get('pr_ref') == f'{REPO}#{number}' and decision.get('pr_number') == number
            and decision.get('expected_head_sha') == head and decision.get('actions') in ([], ())
            and decision.get('task_ref') == obs.get('owner_ref') and isinstance(obs.get('owner_ref'), str)
            and re.fullmatch(r'kinoko34077/devflow#[1-9][0-9]*', obs['owner_ref']),
            'FRESH_SCOPED_CANDIDATE_NOT_ELIGIBLE')
    return tree, obs, decision


def manager_context(get_json, root, digest):
    if any(os.environ.get(k) for k in ('GITHUB_ACTIONS', 'GITHUB_EVENT_PATH', 'GITHUB_EVENT_NAME')):
        raise Hold('MANAGER_EVENT_CONTEXT_FORBIDDEN')
    require(isinstance(digest, str) and DIGEST.fullmatch(digest), 'MANAGER_TARGET_INVALID')
    current_release(get_json, root)
    authority_context(get_json, digest)


def observe_marker(locator, digest, *, readers, root):
    """Existing manager intake observation only; no writer or scheduler here."""
    get_json, get_graphql = readers
    manager_context(get_json, root, digest)
    number, comment, head, selected_comment = locate_manager_scope_marker(locator, get_json)
    prior = get_json(f'{API}/pulls/{number}')
    base = (prior.get('base') or {}).get('sha')
    require(isinstance(base, str) and SHA.fullmatch(base), 'PR_BASE_STALE')
    verify_native_pr(prior, number, head, base)
    require(prior.get('merged') is False and prior.get('state') == 'open', 'PR_SCOPE_ALREADY_TERMINAL')
    require(not os.path.lexists(intent_path(number, head)), 'PR_EFFECT_INTENT_EXISTS_READBACK_ONLY')
    tree, obs, decision = fresh_candidate(number, head, base, comment, readers=readers, root=root,
                                          selected_comment=selected_comment)
    require(obs.get("scope_source") == locator, "MANAGER_SCOPE_SOURCE_LOCATOR_CHANGED")
    native_no_closures(get_graphql, number, head)
    verify_effect_branch(get_json, base)
    return {'status': 'OBSERVED_MANAGER_INPUT', 'read_only': True, 'can_authorize_execution': False,
            'attempted': False, 'applied': False, 'canonical_pr_ref': decision['pr_ref'],
            'owner_ref': obs['owner_ref'], 'scope_source': obs['scope_source'],
            'source_observed_at': obs['source_observed_at'], 'tree_sha': tree,
            'manager_inputs': {'pr_number': number, 'expected_head': head, 'expected_base': base,
                               'scope_acceptance_comment': comment, 'current_policy_body_sha256': digest},
            'authority_boundary': 'SEPARATE_ORDINARY_MANAGER_AUTHORITY_AND_FRESH_EFFECT_REOBSERVATION_REQUIRED'}


def run(number, head, base, comment, digest, *, readers, root, sender=gh, pre_reserve_guard=None):
    get_json, get_graphql = readers
    require(type(number) is int and number > 0 and type(comment) is int and comment > 0
            and isinstance(head, str) and SHA.fullmatch(head) and isinstance(base, str) and SHA.fullmatch(base),
            'MANAGER_TARGET_INVALID')
    manager_context(get_json, root, digest)
    prior = native_pr(get_json, number, head, base)
    path = intent_path(number, head)
    if os.path.lexists(path):
        return reconcile_intent(get_json, path, number, prior)
    if prior.get('merged') is True:
        return {'status': 'ALREADY_MERGED_OBSERVED', 'applied': False, 'attempted': False,
                'canonical_pr_ref': f'{REPO}#{number}', 'head_sha': head}
    tree, obs, decision = fresh_candidate(number, head, base, comment, readers=readers, root=root)
    transport = Transport(get_json, get_graphql, number, head, base, tree, digest, obs['owner_ref'], path, sender, pre_reserve_guard)
    try:
        outcome = execute_merge(Decision(**decision), transport, REPO)
    except (Hold, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, DevflowMCPError):
        return {'status': 'NEEDS_EVIDENCE', 'applied': False, 'attempted': transport.attempted,
                'reason': 'EFFECT_GUARD_OR_READBACK_UNCONFIRMED_NO_RETRY'}
    return {'status': 'MERGE_CONFIRMED' if outcome.applied else 'NEEDS_EVIDENCE',
            'attempted': transport.attempted, 'outcome': asdict(outcome), 'receipt': transport.merge_receipt,
            'canonical_pr_ref': f'{REPO}#{number}', 'head_sha': head, 'owner_ref': obs['owner_ref']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--observe-marker', help='Canonical current Owner issue-comment URL; read-only manager intake.')
    parser.add_argument('--pr-number', type=int)
    parser.add_argument('--expected-head')
    parser.add_argument('--expected-base')
    parser.add_argument('--scope-acceptance-comment', type=int)
    parser.add_argument('--current-policy-body-sha256', required=True)
    args = parser.parse_args()
    explicit = (args.pr_number, args.expected_head, args.expected_base, args.scope_acceptance_comment)
    if args.apply and any(value is None for value in explicit):
        parser.error('apply requires explicit PR number, exact head/base and scope comment')
    if args.observe_marker is not None and any(value is not None for value in explicit):
        parser.error('observe-marker cannot accept effect target inputs')
    try:
        readers = _github_source_readers()
        root = Path(__file__).resolve().parents[1]
        if args.observe_marker is not None:
            result = observe_marker(args.observe_marker, args.current_policy_body_sha256,
                                    readers=readers, root=root)
        else:
            result = run(args.pr_number, args.expected_head, args.expected_base,
                         args.scope_acceptance_comment, args.current_policy_body_sha256,
                         readers=readers, root=root)
    except (Hold, ScopeSourceError) as exc:
        result = {'status': 'NEEDS_EVIDENCE', 'applied': False, 'attempted': False, 'reason': str(exc)}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, DevflowMCPError):
        result = {'status': 'NEEDS_EVIDENCE', 'applied': False, 'attempted': False,
                  'reason': 'MANAGER_SOURCE_UNAVAILABLE_OR_INVALID'}
    if args.observe_marker is not None:
        result.update(read_only=True, can_authorize_execution=False, attempted=False, applied=False)
    print(json.dumps(result, ensure_ascii=True, separators=(',', ':')))
    return 0 if result['status'] in ('MERGE_CONFIRMED', 'ALREADY_MERGED_OBSERVED', 'EXPECTED_MERGED_STATE_OBSERVED', 'OBSERVED_MANAGER_INPUT') else 2


if __name__ == '__main__':
    raise SystemExit(main())
