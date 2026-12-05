#!/usr/bin/env bash
# Initial immutable-source candidate. No CI reuse, credential or publication.
# The caller retains its existing native verify job and formatting checks.
set -euo pipefail

[[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_OS:-}" == Linux ]]
[[ "${KNT_VERIFY_SOURCE_SHA:-}" =~ ^[0-9a-f]{40}$ ]]
action_path="$(realpath "$KNT_VERIFY_ACTION_PATH")"
[[ "$action_path" == "$(realpath "$(dirname "$0")")" ]]
source_root="$(realpath "$action_path/../..")"
consumer="$(realpath "$GITHUB_WORKSPACE")"
temp_root="$(realpath "$RUNNER_TEMP")"
git_exe="$(realpath "$(command -v git)")"
python_exe="$(realpath "$(command -v python)")"
pwsh_exe="$(realpath "$(command -v pwsh)")"
# Native checkout of the caller has already run. Never select a consumer ref.
[[ "$("$git_exe" -C "$consumer" rev-parse HEAD)" == "$GITHUB_SHA" ]]
host="$(mktemp -d "$temp_root/knt-reference-verify.XXXXXXXX")"
trap 'rm -rf -- "$host"' EXIT
# The immutable remote action package is already available from the runner.
# Copy it to the existing fixed host layout instead of fetching devflow again.
cp -a -- "$source_root" "$host/devflow-source"
policy="$host/devflow-source/actions/reference-verify/reference-host-policy.toml"
digest="$(cat "$host/devflow-source/actions/reference-verify/reference-host-policy.sha256")"
[[ "$digest" =~ ^[0-9a-f]{64}$ ]]
clean_env=(env -i "PATH=$PATH" "HOME=$HOME" "TMPDIR=$temp_root" LANG=C.UTF-8
    CI=true GITHUB_ACTIONS=true "GITHUB_SHA=$GITHUB_SHA" "GITHUB_REPOSITORY=$GITHUB_REPOSITORY")
# The existing native resolver admits the runtime host source separately
# from the Base version that it will supply. No consumer-selected pin.
decision="$("${clean_env[@]}" "$python_exe" -I -B \
    "$host/devflow-source/tools/reference_host_policy.py" \
    --host-policy "$policy" --approved-digest "$digest" \
    --repository kinoko34077/kinotch-repository-base \
    --channel host-entry-v1 --policy-revision "$digest")"
identity="$("$python_exe" -I -B -c '
import json, re, sys
r = json.load(sys.stdin)
assert r["status"] == "RESOLVED" and r["mode"] == "CURRENT"
assert r["repository"] == "kinoko34077/kinotch-repository-base"
assert r["repository_id"] == 1380962239 and r["channel"] == "host-entry-v1"
assert re.fullmatch("[0-9a-f]{40}", r["commit"])
assert re.fullmatch("[0-9a-f]{40}", r["tree_sha"])
print(r["commit"], r["tree_sha"])
' <<< "$decision")"
read -r host_sha host_tree <<< "$identity"

# Native Git acquisition is needed only for the independently admitted
# host entry itself. No new source approval or snapshot loader.
isolated_git=("${clean_env[@]}" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
    GIT_TERMINAL_PROMPT=0 "$git_exe" -c credential.helper= -c core.hooksPath=/dev/null
    -c http.followRedirects=false -c http.sslVerify=true -c core.autocrlf=false)
base="$host/base-source"
"${isolated_git[@]}" init -q --template= "$base"
"${isolated_git[@]}" -C "$base" fetch --no-tags --depth=1 \
    https://github.com/kinoko34077/kinotch-repository-base.git "$host_sha"
"${isolated_git[@]}" -C "$base" checkout --detach -q "$host_sha"
[[ "$("${isolated_git[@]}" -C "$base" rev-parse HEAD)" == "$host_sha" ]]
[[ "$("${isolated_git[@]}" -C "$base" rev-parse 'HEAD^{tree}')" == "$host_tree" ]]
"${clean_env[@]}" "$python_exe" -I -B "$host/devflow-source/tools/reference_host_stage.py" \
    --host-root "$host" --git-executable "$git_exe" --python-executable "$python_exe" \
    --channel stable-v1 --approved-policy "$policy" --approved-digest "$digest"

# Diagnostic evidence, not an authenticated execution receipt. No reusable
# success is inferred from Project-controlled output or this job's status.
printf 'Central Verify source=%s host=%s policy=%s\n' "$KNT_VERIFY_SOURCE_SHA" "$host_sha" "$digest"
# Supply the already admitted action package only to the verification process.
# Do not inherit caller PYTHONPATH, fetch another revision, or modify the consumer.
[[ -f "$host/devflow-source/devflow_mapped_read/__init__.py" ]]
"${clean_env[@]}" "PYTHONPATH=$host/devflow-source" PYTHONDONTWRITEBYTECODE=1 \
    "$pwsh_exe" -NoProfile -NonInteractive -File \
    "$base/project/src/reference-cli.ps1" "$consumer" verification
