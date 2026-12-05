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
$command = Get-Command -Name $Python -ErrorAction SilentlyContinue
Write-Host ("COMMAND=" + $command.CommandType)
$global:LASTEXITCODE = $null
$lines = @(& $Python -I -B -c 'print("PROBE_OK")' 2>&1)
Write-Host ("EXIT=" + $global:LASTEXITCODE + " COUNT=" + $lines.Count)
foreach ($line in $lines) {
    if ($line -is [System.Management.Automation.ErrorRecord]) {
        Write-Host ("ERROR_TYPE=" + $line.Exception.GetType().Name)
        if ($line.FullyQualifiedErrorId -cmatch '^[A-Za-z0-9_.+,]{1,160}$') { Write-Host ("ERROR_ID=" + $line.FullyQualifiedErrorId) }
    } elseif ($line -ceq "PROBE_OK") { Write-Host "PROBE_OK" }
}
if ($global:LASTEXITCODE -eq 0 -and $lines.Count -eq 1 -and $lines[0] -ceq "PROBE_OK") { exit 0 }
exit 1
''', encoding="ascii")
            command = [str(argv[0]), "-NoProfile", "-NonInteractive", "-File", str(probe), str(native.sys.executable)]
            for label, delta in (
                ("clean", {}),
                ("pathext", {"PATHEXT": ".COM;.EXE;.BAT;.CMD"}),
                ("os", {"OS": "Windows_NT"}),
                ("full_os", {k: os.environ[k] for k in ("PATHEXT","OS","PROCESSOR_ARCHITECTURE","NUMBER_OF_PROCESSORS","SYSTEMDRIVE","PROGRAMFILES","PROGRAMFILES(X86)","PROGRAMDATA") if k in os.environ}),
            ):
                result = original(command, cwd=Path(os.environ["RUNNER_TEMP"]), env=dict(kw["env"], **delta), input=b"", capture_output=True, timeout=20)
                safe = [line for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line.startswith(("COMMAND=","EXIT=","ERROR_TYPE=","ERROR_ID=")) or line=="PROBE_OK"]
                print(f"DIAG_ENV_{label}={result.returncode} {safe}", flush=True)
            kw["cwd"] = Path(os.environ["RUNNER_TEMP"])
            kw.pop("stdin", None)
            kw["input"] = b""
            kw["env"] = dict(kw["env"], PATHEXT=".COM;.EXE;.BAT;.CMD")
        return original(argv,*a,**kw)
    native.subprocess.run = diagnostic
    env = dict(os.environ, KNT_VERIFY_SOURCE_SHA=PIN, KNT_VERIFY_ACTION_PATH=str(source/"actions/reference-verify"))
    native.run_native_verify(env)
    print("DIAG_FULL_CLI_AND_CLEANUP=PASS", flush=True)
