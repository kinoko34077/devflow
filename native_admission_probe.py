"""Actual public fixed-source admission + seed host, no repository writes."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

CANDIDATE = "adba8e4c1537fe9bf12e827a06b79f00dc7736aa"
CANDIDATE_TREE = "3d05e5d62da02a4ec167870942cb7dfaf0d1154c"
APPROVED = "ec2093eb280694b54ae7d1a70ce77ca391d833e2"
DIGEST = "c7db3b3e40c17125c012221a6a543a7d58a181d4bbf447e808c09810b20a383e"
OLD = "7a17ae07d21ac49ab1292c439b4d3ade0a266fb8c61d948f04d5921033247c70"
git = Path(shutil.which("git")).resolve()
pwsh = Path(shutil.which("pwsh")).resolve()
python = Path(sys.executable).resolve()
temp = Path(os.environ["RUNNER_TEMP"]).resolve()
clean = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
clean.update(TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp), LANG="C.UTF-8",
             CI="true", GITHUB_ACTIONS="true")
with tempfile.TemporaryDirectory(prefix="reference-admission-", dir=temp) as name:
    host = Path(name).resolve()
    empty = host / "empty.gitconfig"
    empty.touch()
    hooks = host / "empty-hooks"
    hooks.mkdir()
    git_env = dict(clean, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(empty),
                   GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    git_args = [str(git), "--no-replace-objects", "-c", "credential.helper=",
                "-c", "core.hooksPath=" + str(hooks), "-c", "http.followRedirects=false",
                "-c", "http.sslVerify=true", "-c", "core.autocrlf=false"]
    def g(*args):
        return subprocess.check_output(git_args + list(map(str,args)), env=git_env, cwd=temp,
                                       stdin=subprocess.DEVNULL).decode("ascii").strip()
    def fixed(repo, commit, tree, destination):
        g("init", "-q", "--template=", destination)
        g("-C", destination, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules",
          "https://github.com/" + repo + ".git", commit)
        g("-C", destination, "checkout", "--detach", "-q", commit)
        assert g("-C", destination, "rev-parse", "HEAD") == commit
        assert g("-C", destination, "rev-parse", "HEAD^{tree}") == tree
    source = host / "devflow-source"
    fixed("kinoko34077/devflow", CANDIDATE, CANDIDATE_TREE, source)
    sys.path.insert(0, str(source))
    from tools.reference_host_policy import resolve_fixed_reference
    from tools.devflow_mcp_core import GitHubReader
    from tools.reference_seed_provider import make_reference_seed_provider
    from tools import repository_bootstrap as rb
    from tests.test_repository_bootstrap_reference_base import request, context, NAME, SPEC
    from tests.test_repository_bootstrap_main_protection import ProtectionApi
    from tests.test_repository_bootstrap_executor import FakeApi
    # No credential environment is inherited by any resolver/host child.
    os.environ.clear()
    os.environ.update(clean)
    policy = source / "actions/reference-verify/reference-host-policy.toml"
    raw = policy.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == DIGEST
    assert hashlib.sha256(raw[:877]).hexdigest() == OLD
    reader = GitHubReader.from_env()
    host_decision = resolve_fixed_reference(reader, raw, DIGEST,
        repository="kinoko34077/kinotch-repository-base", channel="host-entry-v1",
        policy_revision=DIGEST)
    assert host_decision["status"] == "RESOLVED" and host_decision["mode"] == "CURRENT"
    base = host / "base-source"
    fixed(host_decision["repository"], host_decision["commit"], host_decision["tree_sha"], base)
    subprocess.run([str(python), "-I", "-B", str(source/"tools/reference_host_stage.py"),
        "--host-root", str(host), "--git-executable", str(git), "--python-executable", str(python),
        "--channel", "stable-v1", "--approved-policy", str(policy), "--approved-digest", DIGEST,
        "--admitted-native-verify"], env=clean, cwd=temp, input=b"", check=True)
    generated = (host/"verify.yml").read_bytes()
    assert generated.count(("kinoko34077/devflow/actions/reference-verify@" + APPROVED).encode()) == 1
    assert generated.startswith((source/"templates/bootstrap/verify.yml").read_bytes().rstrip(b"\r\n") + b"\n")
    print("NATIVE_ADMITTED_RENDER=PASS policy=" + DIGEST + " caller=" + APPROVED, flush=True)
    provider = make_reference_seed_provider(pwsh, base/"project/src/reference-cli.ps1",
        host_env=clean, timeout_seconds=180)
    repo, devflow = ProtectionApi(), FakeApi()
    req = request("private")
    rb.BootstrapExecutor(repo, devflow, reference_seed_provider=provider).execute(req, context())
    assert repo.files[(NAME,".github/workflows/verify.yml")].encode("utf-8") == generated
    assert repo.files[(NAME,"project/docs/SPEC.md")] == SPEC
    assert repo.protection_calls == []
    assert not any(path.startswith(".kinotch/") for _,path in repo.files)
    print("ACTUAL_HOST_SEED_TO_EXISTING_EXECUTOR=PASS (FakeApi, no GitHub writes)", flush=True)
assert not host.exists()
print("FIXED_ADMISSION_CLEANUP=PASS", flush=True)
