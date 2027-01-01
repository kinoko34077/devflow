"""Native hosted caller of the existing fixed Base reference verification.

Only the caller selects a supported OS/PowerShell engine. The immutable
action package, admitted Base source, resolver, staging and CLI retain
their respective authority. This is not local sandboxing or a CI receipt.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager


class NativeVerifyError(RuntimeError):
    pass


def _engine_name(runner_os: str, selection: str) -> str:
    if runner_os == "Linux" and selection == "pwsh":
        return "pwsh"
    if runner_os == "Windows" and selection in ("pwsh", "powershell"):
        return selection + ".exe"
    raise NativeVerifyError("Unsupported native verification engine")


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _host_executable(name: str, path: str, excluded: tuple[Path, ...]) -> Path:
    """Do not use Windows' implicit current-directory executable search."""
    for entry in path.split(os.pathsep):
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        candidate = directory / name
        if not candidate.is_file():
            continue
        resolved = candidate.resolve(strict=True)
        if any(_within(resolved, root) or _within(directory.resolve(), root)
               for root in excluded):
            raise NativeVerifyError("Executable inside candidate or staging root")
        return resolved
    raise NativeVerifyError("Required native executable unavailable")


def _clean_environment(env: dict, temp: Path) -> dict:
    # Retain only runner OS/runtime necessities; never forward tokens,
    # caller PYTHONPATH, Git configuration or arbitrary action inputs.
    allowed = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR",
               "COMSPEC", "APPDATA", "LOCALAPPDATA")
    clean = {key: env[key] for key in allowed if env.get(key)}
    if env.get("RUNNER_OS") == "Windows":
        # PowerShell on Windows requires PATHEXT even for an absolute .exe
        # invocation; do not inherit caller-selected executable extensions.
        clean["PATHEXT"] = ".COM;.EXE;.BAT;.CMD"
    clean.update(TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp), LANG="C.UTF-8",
                 CI="true", GITHUB_ACTIONS="true",
                 GITHUB_SHA=env["GITHUB_SHA"], GITHUB_REPOSITORY=env["GITHUB_REPOSITORY"])
    return clean


def _checkout_exact_source(git_run, destination: Path, repository: str,
                           commit: str, tree: str) -> None:
    """Shared exact Git acquisition in an already protected temporary host."""
    if (repository not in ("kinoko34077/kinotch-repository-base", "kinoko34077/devflow")
            or type(commit) is not str or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or type(tree) is not str or not re.fullmatch(r"[0-9a-f]{40}", tree)
            or not destination.is_absolute() or os.path.lexists(destination)):
        raise NativeVerifyError("Fixed source request is not admissible")
    git_run("init", "-q", "--template=", destination)
    git_run("-C", destination, "fetch", "--no-tags", "--depth=1", "--no-recurse-submodules",
            "https://github.com/" + repository + ".git", commit)
    git_run("-C", destination, "checkout", "--detach", "-q", commit)
    if (git_run("-C", destination, "rev-parse", "HEAD") != commit
            or git_run("-C", destination, "rev-parse", "HEAD^{tree}") != tree):
        raise NativeVerifyError("Fixed source checkout identity mismatch")


@contextmanager
def staged_release_source(reader, channel, host_root: Path, git_run, *,
                          approved_policy: tuple[bytes, str] | None = None):
    """Stage a release candidate without importing or executing its code.

    The host selects the trusted reader, channel, Git runner and isolated
    directory. This is a source observation, NOT publisher admission,
    revocation governance or execution authority. No persistent cache.
    """
    from tools.reference_host_policy import (
        ReleaseChannel, observe_immutable_release_source, release_source_pointer_matches,
    )

    if (not isinstance(channel, ReleaseChannel)
            or channel.repository != "kinoko34077/devflow"
            or channel.repository_id != 1385584542
            or not host_root.is_absolute() or host_root.resolve(strict=True) != host_root
            or not host_root.is_dir()):
        raise NativeVerifyError("Protected release staging context required")
    candidate = observe_immutable_release_source(
        reader, channel, approved_policy=approved_policy)
    if (candidate.get("status") != "RELEASE_SOURCE_CANDIDATE"
            or candidate.get("can_authorize_execution") is not False
            or candidate.get("repository") != channel.repository
            or candidate.get("repository_id") != channel.repository_id
            or candidate.get("channel") != channel.channel
            or candidate.get("publisher_id") != channel.publisher_id
            or (approved_policy is not None and
                candidate.get("approved_policy_digest") != approved_policy[1])):
        raise NativeVerifyError("Release source candidate unavailable")
    with tempfile.TemporaryDirectory(prefix="knt-release-source.", dir=host_root) as name:
        source = Path(name).resolve(strict=True) / "source"
        _checkout_exact_source(git_run, source, channel.repository,
                               candidate.get("commit"), candidate.get("tree_sha"))
        if not release_source_pointer_matches(
                reader, channel, candidate, selected_by_policy=approved_policy is not None):
            raise NativeVerifyError("Release source changed during checkout")
        yield source, candidate | {"status": "RELEASE_SOURCE_STAGED",
                                   "can_authorize_execution": False,
                                   "checkout_identity_verified": True}


@contextmanager
def staged_central_policy_release(reader, channel, host_root: Path, git_run):
    """Observe dynamic policy and stage its matching release, without execution.

    Not a production dispatcher: separately admitted branch governance,
    publisher authority and host protection remain prerequisites.
    """
    from tools.reference_host_policy import (
        FixedPolicyError, read_central_policy_snapshot, central_policy_scope_matches,
    )
    from tools.devflow_mcp_core import DevflowMCPError

    try:
        policy, digest, scope = read_central_policy_snapshot(reader)
    except (DevflowMCPError, FixedPolicyError, OSError, ValueError, TypeError, KeyError):
        raise NativeVerifyError("Central policy snapshot unavailable") from None
    with staged_release_source(reader, channel, host_root, git_run,
                               approved_policy=(policy, digest)) as (source, receipt):
        if not central_policy_scope_matches(reader, scope):
            raise NativeVerifyError("Central policy changed during staging")
        yield source, receipt | {"policy_commit": scope["commit"],
                                 "policy_blobs": scope["blobs"],
                                 "policy_authority_verified": False,
                                 "can_authorize_execution": False}


@contextmanager
def _prepared_native_commands(env, consumer, source_root, temp, actual_os):
    """Use the existing credential-free native Git/subprocess boundary."""
    excluded = (consumer, temp, source_root)
    clean = _clean_environment(env, temp)
    git = _host_executable("git.exe" if actual_os == "Windows" else "git", clean["PATH"], excluded)
    python = Path(sys.executable).resolve(strict=True)
    if not python.is_file() or any(_within(python, root) for root in excluded):
        raise NativeVerifyError("Invalid native Python executable")
    with tempfile.TemporaryDirectory(prefix="knt-reference-verify.", dir=temp) as name:
        host = Path(name).resolve(strict=True)
        hooks = host / "empty-hooks"
        hooks.mkdir()
        empty_config = host / "empty.gitconfig"
        empty_config.write_bytes(b"")
        git_env = dict(clean, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(empty_config),
                       GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
        git_args = [str(git), "--no-replace-objects", "-c", "credential.helper=",
                    "-c", "core.hooksPath=" + str(hooks), "-c", "http.followRedirects=false",
                    "-c", "http.sslVerify=true", "-c", "core.autocrlf=false"]

        def run(argv, *, environment=clean, capture=True):
            # Keep the subprocess working directory outside the disposable host
            # so Windows descendants cannot retain its cwd during cleanup.
            # Explicit empty input provides EOF without inheriting caller stdin.
            return subprocess.run(argv, cwd=temp, env=environment, input=b"",
                                  capture_output=capture, check=True).stdout

        def git_run(*args):
            return run(git_args + list(map(str, args)), environment=git_env).decode("ascii").strip()

        yield host, run, git_run, git, python, clean


@contextmanager
def prepared_reference_host(env: dict, *, for_seed: bool = False):
    """Share the fixed native host setup; seed mode is a read-only devflow job."""

    source_root = Path(__file__).resolve().parents[1]
    action = source_root / "actions/reference-verify"
    actual_os = "Windows" if os.name == "nt" else "Linux" if sys.platform.startswith("linux") else ""
    engine = _engine_name(env.get("RUNNER_OS", ""), "pwsh" if for_seed else env.get("KNT_VERIFY_SHELL", ""))
    sha = env.get("GITHUB_SHA", "")
    pin = sha if for_seed else env.get("KNT_VERIFY_SOURCE_SHA", "")
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("RUNNER_OS") != actual_os
            or not re.fullmatch(r"[0-9a-f]{40}", pin)
            or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", env.get("GITHUB_REPOSITORY", ""))
            or (not for_seed and Path(env.get("KNT_VERIFY_ACTION_PATH", "")).resolve(strict=True) != action)):
        raise NativeVerifyError("Native immutable caller context required")
    consumer = Path(env["GITHUB_WORKSPACE"]).resolve(strict=True)
    temp = Path(env["RUNNER_TEMP"]).resolve(strict=True)
    if for_seed and (
        actual_os != "Linux" or consumer != source_root
        or env.get("GITHUB_REPOSITORY") != "kinoko34077/devflow"
        or env.get("GITHUB_REF") != "refs/heads/main"
        or env.get("DEVFLOW_EVENT_NAME") != "issues"
        or "REPOSITORY_BOOTSTRAP_TOKEN" in env
    ):
        raise NativeVerifyError("Read-only native seed context required")
    pairs = [(consumer, temp), (temp, source_root)]
    if not for_seed:
        pairs.append((consumer, source_root))
    if (not consumer.is_dir() or not temp.is_dir()
            or any(_within(a, b) or _within(b, a) for a, b in pairs)):
        raise NativeVerifyError("Native consumer, source and temporary roots must be independent")
    pwsh = _host_executable(engine, env["PATH"], (consumer, temp, source_root))
    with _prepared_native_commands(env, consumer, source_root, temp, actual_os) as (
        host, run, git_run, git, python, clean,
    ):
        if git_run("-C", consumer, "rev-parse", "HEAD") != sha:
            raise NativeVerifyError("Native checkout identity mismatch")
        # The fixed remote action package is already present. Reuse it.
        staged = host / "devflow-source"
        shutil.copytree(source_root, staged, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__") if for_seed else None)
        policy = staged / "actions/reference-verify/reference-host-policy.toml"
        digest = policy.with_suffix(".sha256").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise NativeVerifyError("Invalid protected policy digest")
        py = [str(python), "-I", "-B"]
        decision = json.loads(run(py + [str(staged / "tools/reference_host_policy.py"),
            "--host-policy", str(policy), "--approved-digest", digest,
            "--repository", "kinoko34077/kinotch-repository-base",
            "--channel", "host-entry-v1", "--policy-revision", digest]))
        if (decision.get("status") != "RESOLVED" or decision.get("mode") != "CURRENT"
                or decision.get("repository") != "kinoko34077/kinotch-repository-base"
                or decision.get("repository_id") != 1380962239
                or decision.get("channel") != "host-entry-v1"
                or not re.fullmatch(r"[0-9a-f]{40}", decision.get("commit", ""))
                or not re.fullmatch(r"[0-9a-f]{40}", decision.get("tree_sha", ""))):
            raise NativeVerifyError("Fixed Base host admission failed")
        host_sha, host_tree = decision["commit"], decision["tree_sha"]
        base = host / "base-source"
        _checkout_exact_source(git_run, base, "kinoko34077/kinotch-repository-base",
                               host_sha, host_tree)
        run(py + [str(staged / "tools/reference_host_stage.py"), "--host-root", str(host),
            "--git-executable", str(git), "--python-executable", str(python),
            "--channel", "stable-v1", "--approved-policy", str(policy), "--approved-digest", digest]
            + (["--admitted-native-verify"] if for_seed else []))
        yield run, pwsh, base, staged, clean, consumer, pin, host_sha, digest, engine


def run_native_verify(env: dict) -> None:
    with prepared_reference_host(env) as (run, pwsh, base, staged, clean, consumer,
                                           pin, host_sha, digest, engine):
        if not (staged / "devflow_mapped_read/__init__.py").is_file():
            raise NativeVerifyError("Fixed mapper supply unavailable")
        print(f"Central Verify source={pin} host={host_sha} policy={digest} engine={engine}", flush=True)
        # Only the verification child receives the fixed package path.
        child = dict(clean, PYTHONPATH=str(staged), PYTHONDONTWRITEBYTECODE="1")
        run([str(pwsh), "-NoProfile", "-NonInteractive", "-File",
             str(base / "project/src/reference-cli.ps1"), str(consumer), "verification"],
            environment=child, capture=False)


def run_native_dynamic_metadata(env: dict) -> None:
    """Execute only the separately owner-admitted immutable Release.

    The immutable dispatcher selects the publisher and channel. The central
    policy is data, not execution authority on its own. The existing stage
    requires the independent publisher Release, policy, native CI, exact Git
    tree and latest-pointer/scope rechecks to agree. No candidate code, write
    credentials or fallback to an unapproved source.
    """
    from tools.ci_github_evidence import _decode_native_object
    from tools.github_issue_trust import OWNER_ID
    from tools.ci_metadata_edit_gate import _EVENT_LIMIT
    from tools.devflow_mcp_core import GitHubReader
    from tools.reference_host_policy import ReleaseChannel

    source_root = Path(__file__).resolve().parents[1]
    action = source_root / "actions/reference-verify"
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("RUNNER_OS") != "Linux"
            or not sys.platform.startswith("linux")
            or env.get("GITHUB_EVENT_NAME") != "pull_request"
            or not re.fullmatch(r"[0-9a-f]{40}", env.get("KNT_VERIFY_SOURCE_SHA", ""))
            or not re.fullmatch(r"[0-9a-f]{40}", env.get("GITHUB_SHA", ""))
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", env.get("GITHUB_REPOSITORY", ""))
            or Path(env.get("KNT_VERIFY_ACTION_PATH", "")).resolve(strict=True) != action):
        raise NativeVerifyError("Native immutable metadata caller context required")
    consumer = Path(env["GITHUB_WORKSPACE"]).resolve(strict=True)
    temp = Path(env["RUNNER_TEMP"]).resolve(strict=True)
    if (not consumer.is_dir() or not temp.is_dir()
            or any(_within(a, b) or _within(b, a)
                   for a, b in ((consumer, temp), (temp, source_root), (consumer, source_root)))):
        raise NativeVerifyError("Native metadata roots must be independent")
    event_path = Path(env["GITHUB_EVENT_PATH"])
    if (not event_path.is_absolute() or event_path.resolve(strict=True) != event_path
            or not _within(event_path, temp) or not event_path.is_file()):
        raise NativeVerifyError("Native metadata event unavailable")
    with event_path.open("rb") as stream:
        raw = stream.read(_EVENT_LIMIT + 1)
    if len(raw) > _EVENT_LIMIT:
        raise NativeVerifyError("Native metadata event unavailable")
    event = _decode_native_object(raw)
    repo = event.get("repository")
    kind = event.get("action")
    if (type(repo) is not dict or repo.get("private") is not False
            or repo.get("full_name") != env["GITHUB_REPOSITORY"]
            or kind not in ("opened", "synchronize", "reopened", "edited")):
        raise NativeVerifyError("Public native metadata event required")
    base_root = consumer / "trusted-base"
    if kind == "edited":
        pr = event.get("pull_request")
        base = pr.get("base") if isinstance(pr, dict) else None
        if (not isinstance(base, dict) or not repo.get("default_branch")
                or base.get("ref") != repo["default_branch"]
                or not base_root.is_dir() or base_root.resolve(strict=True) != base_root):
            raise NativeVerifyError("Protected base declaration unavailable")
    # Publisher authority: explicit owner approval on 2026-12-16, #1121.
    # No caller input can select another publisher, channel or guarantee.
    channel = ReleaseChannel(
        repository="kinoko34077/devflow", repository_id=1385584542,
        channel="native-verify-v1", publisher_id=OWNER_ID, branch="main",
        workflow_id=366716152, workflow_path=".github/workflows/project-sync-tests.yml",
        required_jobs=("verify", "mcp-stdio-python311"),
    )
    with _prepared_native_commands(env, consumer, source_root, temp, "Linux") as (
        host, run, git_run, _git, python, clean,
    ):
        # All network reads here use the existing public reader. Child inputs
        # contain only the host event fields, never tokens or caller PYTHONPATH.
        with staged_central_policy_release(GitHubReader(), channel, host, git_run) as (source, receipt):
            if (receipt.get("status") != "RELEASE_SOURCE_STAGED"
                    or receipt.get("checkout_identity_verified") is not True
                    or receipt.get("publisher_id") != channel.publisher_id
                    or receipt.get("channel") != channel.channel
                    or receipt.get("repository") != channel.repository
                    or receipt.get("repository_id") != channel.repository_id
                    or not re.fullmatch(r"[0-9a-f]{40}", receipt.get("commit", ""))
                    or not re.fullmatch(r"[0-9a-f]{40}", receipt.get("tree_sha", ""))
                    or not re.fullmatch(r"[0-9a-f]{64}", receipt.get("approved_policy_digest", ""))):
                raise NativeVerifyError("Admitted metadata release unavailable")
            scripts = [source / "tools/control_semantic_postmerge_event.py"]
            if kind == "edited":
                scripts.append(source / "tools/ci_metadata_edit_gate.py")
            if any(not f.is_file() or f.resolve(strict=True) != f for f in scripts):
                raise NativeVerifyError("Admitted metadata entry unavailable")
            print(f"Central metadata release={receipt['release_id']} source={receipt['commit']} "
                  f"tree={receipt['tree_sha']} policy={receipt['approved_policy_digest']}", flush=True)
            child = dict(clean, GITHUB_EVENT_NAME="pull_request", GITHUB_EVENT_PATH=str(event_path))
            py = [str(python), "-I", "-B"]
            if kind == "edited":
                run(py + [str(scripts[1]), "--base-root", str(base_root)],
                    environment=child, capture=False)
            # Load the exact staged validator, never a consumer import path.
            run(py + ["-c", "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
                      "runpy.run_module('tools.control_semantic_postmerge_event',run_name='__main__')",
                      str(source), "--validate-pr-owner-metadata", "--event-path",
                      str(event_path), "--repository", env["GITHUB_REPOSITORY"]],
                environment=child, capture=False)


def dynamic_metadata_main() -> int:
    # Direct Python -I entry: import only the immutable dispatcher package.
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        run_native_dynamic_metadata(dict(os.environ))
    except (NativeVerifyError, OSError, ValueError, KeyError, TypeError,
            subprocess.SubprocessError):
        print("Trusted dynamic metadata verification failed", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    try:
        run_native_verify(dict(os.environ))
    except (NativeVerifyError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("Trusted native reference verification failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(dynamic_metadata_main() if sys.argv[1:] == ["--dynamic-metadata"]
                     else main() if not sys.argv[1:] else 2)
