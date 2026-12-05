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
            index = next(i for i,p in enumerate(argv) if str(p).endswith("reference-cli.ps1"))
            cli = Path(argv[index])
            profile = cli.parents[2].parent / "reference-host-profile.ps1"
            contents = profile.read_text(encoding="utf-8")
            guard = '    if ($null -eq $code -or $code -ne 0 -or $response.Count -ne 1) { throw "Trusted host resolution failed" }'
            assert contents.count(guard) == 1
            diagnostic_guard = r'''    if ($null -eq $code -or $code -ne 0 -or $response.Count -ne 1) {
        Write-Host ("DIAG_RESOLVER_EXIT=" + $code + " COUNT=" + $response.Count)
        if ($response.Count -eq 1) {
            try {
                $diag = ([string]$response[0]) | ConvertFrom-Json -ErrorAction Stop
                if ($diag.status -ceq "BLOCKED" -and $diag.reason -cmatch '^[A-Z_]{1,80}            script = cli.read_text(encoding="utf-8")
            marker = "catch {\n    # Resolver errors"
            assert script.count(marker)==1
            inserted = r'''catch {
    $kind = $_.Exception.GetType().Name
    Write-Host ("DIAG_TYPE=" + $kind)
    $message = $_.Exception.Message
    $categories = @("Trusted root is a reparse point","Invalid trusted local root","Trusted host profile unavailable","Invalid trusted host profile","Trusted host resolution failed","Trusted PowerShell executable unavailable","Isolated reference Git failed","Trusted host root and consumer must be independent","Invalid verification session","Reference Router","Path is outside","reparse","path too long","Access is denied","not recognized","Cannot bind","not loaded","running scripts is disabled")
    for ($i=0; $i -lt $categories.Count; $i++) {
        if ($message -like ("*" + $categories[$i] + "*")) { Write-Host ("DIAG_CATEGORY=" + $categories[$i]); break }
    }
    foreach ($match in [regex]::Matches([string]$_.ScriptStackTrace,'(?i)(reference-[a-z-]+\.ps1|path-containment\.ps1|knt\.ps1): line ([0-9]+)')) {
        Write-Host ("DIAG_FRAME=" + $match.Groups[1].Value + ":" + $match.Groups[2].Value)
    }
    # Resolver errors'''
            copy = cli.with_name("reference-cli-diagnostic.ps1")
            copy.write_text(script.replace(marker, inserted), encoding="utf-8")
            argv = list(argv)
            argv[index] = str(copy)
        return original(argv,*a,**kw)
    native.subprocess.run = diagnostic
    env = dict(os.environ, KNT_VERIFY_SOURCE_SHA=PIN, KNT_VERIFY_ACTION_PATH=str(source/"actions/reference-verify"))
    native.run_native_verify(env)
) { Write-Host ("DIAG_RESOLVER_REASON=" + $diag.reason) }
            } catch { Write-Host "DIAG_RESOLVER_JSON_INVALID" }
        }
        throw "Trusted host resolution failed"
    }'''
            profile.write_text(contents.replace(guard, diagnostic_guard), encoding="utf-8")
            script = cli.read_text(encoding="utf-8")
            marker = "catch {\n    # Resolver errors"
            assert script.count(marker)==1
            inserted = r'''catch {
    $kind = $_.Exception.GetType().Name
    Write-Host ("DIAG_TYPE=" + $kind)
    $message = $_.Exception.Message
    $categories = @("Trusted root is a reparse point","Invalid trusted local root","Trusted host profile unavailable","Invalid trusted host profile","Trusted host resolution failed","Trusted PowerShell executable unavailable","Isolated reference Git failed","Trusted host root and consumer must be independent","Invalid verification session","Reference Router","Path is outside","reparse","path too long","Access is denied","not recognized","Cannot bind","not loaded","running scripts is disabled")
    for ($i=0; $i -lt $categories.Count; $i++) {
        if ($message -like ("*" + $categories[$i] + "*")) { Write-Host ("DIAG_CATEGORY=" + $categories[$i]); break }
    }
    foreach ($match in [regex]::Matches([string]$_.ScriptStackTrace,'(?i)(reference-[a-z-]+\.ps1|path-containment\.ps1|knt\.ps1): line ([0-9]+)')) {
        Write-Host ("DIAG_FRAME=" + $match.Groups[1].Value + ":" + $match.Groups[2].Value)
    }
    # Resolver errors'''
            copy = cli.with_name("reference-cli-diagnostic.ps1")
            copy.write_text(script.replace(marker, inserted), encoding="utf-8")
            argv = list(argv)
            argv[index] = str(copy)
        return original(argv,*a,**kw)
    native.subprocess.run = diagnostic
    env = dict(os.environ, KNT_VERIFY_SOURCE_SHA=PIN, KNT_VERIFY_ACTION_PATH=str(source/"actions/reference-verify"))
    native.run_native_verify(env)
