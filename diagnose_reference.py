"""Public scratch diagnostic only. Never accepted as production verification."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

PIN = "de7ebf1e6c47d40b22799061f4d01eae687d2ab7"
TREE = "d835c808c174c89d8f9c2287061acd34a842612d"
base_env = dict(os.environ)
for key in tuple(base_env):
    if "TOKEN" in key.upper() or key.startswith("GIT_CONFIG"):
        base_env.pop(key)
git = shutil.which("git")
with tempfile.TemporaryDirectory(prefix="knt-diag-", dir=Path(os.environ["RUNNER_TEMP"]).parent) as directory:
    root = Path(directory).resolve()
    source = root / "source"
    config = root / "empty"
    config.touch()
    env = dict(base_env, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(config), GIT_TERMINAL_PROMPT="0")
    args = [git, "-c", "credential.helper=", "-c", "http.followRedirects=false", "-c", "core.autocrlf=false"]
    subprocess.run(args+["init","-q","--template=",str(source)],env=env,check=True)
    subprocess.run(args+["-C",str(source),"fetch","--quiet","--depth=1","--no-tags","https://github.com/kinoko34077/devflow.git",PIN],env=env,check=True)
    subprocess.run(args+["-C",str(source),"checkout","--detach","-q",PIN],env=env,check=True)
    assert subprocess.check_output(args+["-C",str(source),"rev-parse","HEAD^{tree}"],env=env,text=True).strip() == TREE
    spec = importlib.util.spec_from_file_location("native", source/"tools/reference_verify_native.py")
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    original = subprocess.run
    def diagnostic(argv, *a, **kw):
        if argv[-1:] == ["verification"] and any(str(p).endswith("reference-cli.ps1") for p in argv):
            # Exact admitted CLI, no patched Base or resolver. Probe native launch
            # with a trivial fixed command, then use a pipe and external cwd.
            cli = Path(next(p for p in argv if str(p).endswith("reference-cli.ps1")))
            probe = root / "native-probe.ps1"
            probe.write_text(r'''param([string]$Python)
$ErrorActionPreference = "Continue"
$global:LASTEXITCODE = $null
$lines = @(& $Python -I -B -c 'print("PROBE_OK")' 2>$null)
if ($global:LASTEXITCODE -eq 0 -and $lines.Count -eq 1 -and $lines[0] -ceq "PROBE_OK") { exit 0 }
exit 1
''', encoding="ascii")
            command = [str(argv[0]), "-NoProfile", "-NonInteractive", "-File", str(probe), str(native.sys.executable)]
            for label, cwd, use_pipe in (
                ("original", kw["cwd"], False),
                ("pipe", kw["cwd"], True),
                ("outside", Path(os.environ["RUNNER_TEMP"]), False),
                ("pipe_outside", Path(os.environ["RUNNER_TEMP"]), True),
            ):
                options = {"cwd": cwd, "env": kw["env"], "capture_output": True, "timeout": 20}
                if use_pipe:
                    options["input"] = b""
                else:
                    options["stdin"] = subprocess.DEVNULL
                result = original(command, **options)
                print(f"DIAG_PROBE_{label}={result.returncode}", flush=True)
            kw["cwd"] = Path(os.environ["RUNNER_TEMP"])
            kw.pop("stdin", None)
            kw["input"] = b""
        return original(argv,*a,**kw)
    native.subprocess.run = diagnostic
    env = dict(os.environ, KNT_VERIFY_SOURCE_SHA=PIN, KNT_VERIFY_ACTION_PATH=str(source/"actions/reference-verify"))
    native.run_native_verify(env)
    print("DIAG_FULL_CLI_AND_CLEANUP=PASS", flush=True)
