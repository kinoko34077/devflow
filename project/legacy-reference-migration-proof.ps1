# One-time scratch-only proof, not a consumer rollout or admission.
$ErrorActionPreference = "Stop"
$root = Join-Path $env:RUNNER_TEMP ("legacy-ref-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $root | Out-Null
try {
    $empty=Join-Path $root "empty"
    $cacheRoot=Join-Path $root "cache"
    $stages=Join-Path $root "stages"
    New-Item -ItemType Directory -Path @($empty,$cacheRoot,$stages) | Out-Null
    $env:GIT_CONFIG_NOSYSTEM="1"
    $env:GIT_CONFIG_GLOBAL=Join-Path $root "empty-config"
    [IO.File]::WriteAllText($env:GIT_CONFIG_GLOBAL,"")
    $env:GIT_TERMINAL_PROMPT="0"
    $env:GIT_NO_REPLACE_OBJECTS="1"
    $gitExe=(Get-Command git -CommandType Application | Select-Object -First 1).Source
    $pwsh=(Get-Process -Id $PID).Path
    function Run-Git([string]$path,[string[]]$argv) {
        $out=@(& $gitExe -C $path -c credential.helper= -c "core.hooksPath=$empty" -c core.autocrlf=false -c protocol.file.allow=always -c http.followRedirects=false @argv)
        if ($LASTEXITCODE -ne 0) {throw "Git operation failed: $($argv[0])"}
        return $out
    }
    function New-FixedSource([string]$name,[string]$repo,[string]$sha,[string]$tree) {
        $path=Join-Path $root $name
        New-Item -ItemType Directory -Path $path | Out-Null
        Run-Git $path @("init","--quiet","--template=$empty") | Out-Null
        Run-Git $path @("-c","fetch.fsckObjects=true","fetch","--quiet","--depth=1","--no-tags","--no-recurse-submodules","https://github.com/kinoko34077/$repo.git",$sha) | Out-Null
        Run-Git $path @("checkout","--quiet","--detach","FETCH_HEAD") | Out-Null
        if ([string](Run-Git $path @("rev-parse","HEAD")) -cne $sha -or
            [string](Run-Git $path @("rev-parse","HEAD^{tree}")) -cne $tree -or
            @(Run-Git $path @("status","--porcelain")).Count -ne 0) {throw "Exact clean source mismatch: $name"}
        return $path
    }
    $baseCommit="70756fc567e26df65dac5f1744568d9e40248034"
    $baseTree="3e6f0f73c4bed4f9d8d2262f063095fbf9641155"
    $sourceCommit="5e3d45661f71ca12cddb87e0760cb59760fbd55a"
    $consumerCommit="e24940270b871192ea05c851ff136527252cdbf7"
    $consumerTree="ac5597ca9269d32470d24cb96cfeb6da5e385e60"
    $baseRoot=New-FixedSource "base" "kinotch-repository-base" $baseCommit $baseTree
    $source=New-FixedSource "historical" "kinotch-repository-base" $sourceCommit "c41361605a56a540095a0148349f4196030da423"
    $consumer=New-FixedSource "consumer" "memory-game" $consumerCommit $consumerTree
    Write-Host "EXACT_SOURCE_TREES=PASS"
    & node --version
    if ($LASTEXITCODE -ne 0) {throw "Node unavailable"}
    . (Join-Path $baseRoot ".kinotch/scripts/path-containment.ps1")
    . (Join-Path $baseRoot "project/src/reference-snapshot.ps1")
    . (Join-Path $baseRoot "project/src/reference-router.ps1")
    . (Join-Path $baseRoot "project/src/reference-migration-plan.ps1")
    $invokeGit={param($p,$a) Run-Git $p $a}
    $plan=Get-KntLegacyReferenceMigrationPlan -SourceRepositoryPath $source -SourceCommit $sourceCommit -ConsumerRepositoryPath $consumer -ConsumerCommit $consumerCommit -InvokeGit $invokeGit
    Write-Host ("PLAN="+($plan|ConvertTo-Json -Compress -Depth 10))
    if ($plan.status -cne "CANDIDATE") {throw "Migration plan HOLD"}
    $cache=Receive-KntReferenceCommit -CacheRoot $cacheRoot -Source $consumer -Commit $consumerCommit -EmptyTemplate $empty -InvokeGit $invokeGit
    $replacement=@{
        "AGENTS.md"=[IO.File]::ReadAllText((Join-Path $baseRoot "project/templates/reference/AGENTS.md"))
        "knt.cmd"=[IO.File]::ReadAllText((Join-Path $baseRoot "project/templates/reference/knt.cmd"))
        ".github/workflows/verify.yml"=[IO.File]::ReadAllText((Join-Path $env:RUNNER_TEMP "legacy-reference-verify.yml"))
    }
    $proof=Invoke-KntLegacyReferenceMigrationCandidate -SourceRepositoryPath $source -SourceCommit $sourceCommit -ConsumerCache $cache.path -ConsumerCommit $consumerCommit -StageRoot $stages -EmptyTemplate $empty -ReplacementFiles $replacement -InvokeGit $invokeGit -UseCandidate {
        param($candidateRoot,$candidateTree,$candidatePlan)
        if (Test-Path -LiteralPath (Join-Path $candidateRoot ".kinotch")) {throw "Retirement incomplete"}
        foreach ($cmd in @("base-check","doctor","setup","verify")) {
            $sw=[Diagnostics.Stopwatch]::StartNew()
            $result=Invoke-KntReferenceRouter -SnapshotRoot $baseRoot -ConsumerRoot $candidateRoot -PowerShellExecutable $pwsh -Commit $baseCommit -Mode CURRENT -Command $cmd
            $sw.Stop()
            Write-Host ("STEP "+$cmd+" code="+$result.exit_code+" seconds="+[Math]::Round($sw.Elapsed.TotalSeconds,2))
            foreach ($line in $result.output) {Write-Host $line}
            if ($result.exit_code -ne 0) {throw "Candidate $cmd failed"}
            if ($cmd -eq "verify") {
                $plain = [regex]::Replace(($result.output -join [Environment]::NewLine), '\x1b\[[0-?]*[ -/]*[@-~]', '')
                foreach ($expected in @('tests 33','pass 33','fail 0')) {
                    if ($plain -notmatch ('(?m)^\s*(?:[#ℹ]\s*)?'+[regex]::Escape($expected)+'\s*
        }
        if ([string](Run-Git $candidateRoot @("write-tree")) -cne $candidateTree -or
            @(Run-Git $candidateRoot @("diff","--name-only")).Count -ne 0 -or
            @(Run-Git $candidateRoot @("ls-files","--others","--exclude-standard")).Count -ne 0) {throw "Candidate verification changed tree"}
        "reference-migration-proof-pass"
    }
    Write-Host ("PROOF="+($proof|ConvertTo-Json -Compress -Depth 10))
    if ($proof.applied_to_consumer -or $proof.restored_tree -cne $consumerTree -or $proof.result[0] -cne "reference-migration-proof-pass" -or
        @(Get-ChildItem -LiteralPath $stages -Force).Count -ne 0 -or
        [string](Run-Git $baseRoot @("rev-parse","HEAD^{tree}")) -cne $baseTree -or @(Run-Git $baseRoot @("status","--porcelain")).Count -ne 0 -or
        [string](Run-Git $consumer @("rev-parse","HEAD^{tree}")) -cne $consumerTree -or @(Run-Git $consumer @("status","--porcelain")).Count -ne 0) {throw "Original or rollback boundary failed"}
    Write-Host "ISOLATED_REFERENCE_MIGRATION_PASS"
}
finally {
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction Stop
}
)) {throw "Actual project test summary missing: $expected"}
                }
            }
        }
        if ([string](Run-Git $candidateRoot @("write-tree")) -cne $candidateTree -or
            @(Run-Git $candidateRoot @("diff","--name-only")).Count -ne 0 -or
            @(Run-Git $candidateRoot @("ls-files","--others","--exclude-standard")).Count -ne 0) {throw "Candidate verification changed tree"}
        "reference-migration-proof-pass"
    }
    Write-Host ("PROOF="+($proof|ConvertTo-Json -Compress -Depth 10))
    if ($proof.applied_to_consumer -or $proof.restored_tree -cne $consumerTree -or $proof.result[0] -cne "reference-migration-proof-pass" -or
        @(Get-ChildItem -LiteralPath $stages -Force).Count -ne 0 -or
        [string](Run-Git $baseRoot @("rev-parse","HEAD^{tree}")) -cne $baseTree -or @(Run-Git $baseRoot @("status","--porcelain")).Count -ne 0 -or
        [string](Run-Git $consumer @("rev-parse","HEAD^{tree}")) -cne $consumerTree -or @(Run-Git $consumer @("status","--porcelain")).Count -ne 0) {throw "Original or rollback boundary failed"}
    Write-Host "ISOLATED_REFERENCE_MIGRATION_PASS"
}
finally {
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction Stop
}
