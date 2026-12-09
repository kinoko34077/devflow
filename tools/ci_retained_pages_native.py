"""Native composite adapter for the shared retained Pages handoff.

The independently admitted immutable action and protected caller own policy,
runner isolation and any CI/publication authority. This is not authentication.
Only a protected main push may use the same-repository read token. No candidate
code is run before this adapter. Absence or invalid evidence falls back before
upload; the composite action must fail, not fallback, after an upload error.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.ci_retained_pages_cli import prepare_handoff
from tools.ci_retained_artifact import ArtifactRejected
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader

_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _within(path, root):
    return path == root or root in path.parents


def _native_context(env):
    source = Path(__file__).resolve().parents[1]
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("RUNNER_OS") != "Linux"
            or not sys.platform.startswith("linux")
            or env.get("GITHUB_EVENT_NAME") != "push"
            or env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("GITHUB_REF_PROTECTED") != "true"
            or not _SHA.fullmatch(env.get("KNT_ACTION_REF", ""))
            or not _SHA.fullmatch(env.get("GITHUB_SHA", ""))
            or not _DIGEST.fullmatch(env.get("KNT_PROFILE_DIGEST", ""))
            or not re.fullmatch(r"kinoko34077/[A-Za-z0-9_.-]+", env.get("GITHUB_REPOSITORY", ""))
            or not env.get("DEVFLOW_GITHUB_TOKEN")
            or Path(env["KNT_ACTION_PATH"]).resolve(strict=True) != source / "actions/retained-pages"):
        raise ArtifactRejected("native protected immutable caller required")
    workspace = Path(env["GITHUB_WORKSPACE"]).resolve(strict=True)
    temp = Path(env["RUNNER_TEMP"]).resolve(strict=True)
    if (not workspace.is_dir() or not temp.is_dir()
            or any(_within(a, b) or _within(b, a)
                   for a, b in ((workspace, source), (workspace, temp), (source, temp)))):
        raise ArtifactRejected("independent native roots required")
    profile = Path(env["KNT_PROFILE"])
    if (not profile.is_absolute() or profile.resolve(strict=True) != profile
            or _within(profile, temp)):
        raise ArtifactRejected("canonical protected profile required")
    # Git is only a checkout observation, not authorization. No candidate
    # scripts, config-defined external diff, or credential helper is invoked.
    checkout = subprocess.check_output(
        ["/usr/bin/git", "--no-replace-objects", "-C", str(workspace), "rev-parse", "HEAD"],
        cwd=temp, env={"PATH": "/usr/bin:/bin", "HOME": str(temp),
                       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        text=True).strip()
    if checkout != env["GITHUB_SHA"]:
        raise ArtifactRejected("native checkout mismatch")
    return temp, profile


def _positive_id(value):
    return type(value) is int and value > 0


def native_handoff(phase, env, reader=None):
    if phase not in ("observe", "stage"):
        raise ValueError("invalid native phase")
    fallback = {"candidate" if phase == "observe" else "staged": "false"}
    try:
        temp, profile = _native_context(env)
        reader = reader if reader is not None else GitHubReader(token=env["DEVFLOW_GITHUB_TOKEN"])
        if phase == "observe":
            root = Path(tempfile.mkdtemp(prefix="knt-retained-pages.", dir=temp)).resolve()
        else:
            root = Path(env["KNT_ROOT"])
            if (root.resolve(strict=True) != root or root.parent != temp
                    or not root.name.startswith("knt-retained-pages.")):
                raise ArtifactRejected("native handoff root mismatch")
        result = prepare_handoff(reader, phase=phase, repository=env["GITHUB_REPOSITORY"],
                                 target_sha=env["GITHUB_SHA"], profile=profile,
                                 digest=env["KNT_PROFILE_DIGEST"], root=root)
        if (result.get("can_skip_verification") is not False
                or result.get("can_authorize_publication") is not False):
            raise ArtifactRejected("unexpected handoff authority")
        if phase == "observe":
            if (result.get("status") != "DOWNLOAD_CANDIDATE"
                    or not _positive_id(result.get("artifact_id"))
                    or not _positive_id(result.get("run_id"))):
                raise ArtifactRejected("native candidate unavailable")
            return {"candidate": "true", "root": str(root),
                    "artifact_id": str(result["artifact_id"]), "run_id": str(result["run_id"])}
        if result.get("status") != "STAGED_CANDIDATE":
            raise ArtifactRejected("native staging unavailable")
        tar = root / "staged/artifact.tar"
        if not tar.is_file() or tar.resolve(strict=True) != tar:
            raise ArtifactRejected("native staged tar unavailable")
        return {"staged": "true", "tar_path": str(tar)}
    except (ArtifactRejected, DevflowMCPError, OSError, ValueError, TypeError, KeyError,
            RuntimeError, subprocess.SubprocessError):
        return fallback


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("observe", "stage"):
        return 2
    outputs = native_handoff(sys.argv[1], dict(os.environ))
    if any("\n" in value or "\r" in value for value in outputs.values()):
        return 2
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for name, value in outputs.items():
            stream.write(f"{name}={value}\n")
    print("Retained Pages: " + ("candidate available" if "true" in outputs.values() else "normal verification required"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
