# Legacy native verification uses the immutable remote action package itself.
# No checkout, source selection, credentials, global environment or admission.
$ErrorActionPreference = 'Stop'
if ($env:KNT_VERIFY_MODE -cne 'package-path' -or
    $env:KNT_VERIFY_SOURCE_SHA -cnotmatch '^[0-9a-f]{40}$') {
    throw 'Fixed package-path mode and immutable action ref required'
}
$source = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).ProviderPath
if (-not [IO.Path]::IsPathRooted($source) -or $source.Contains([char]10) -or
    $source.Contains([char]13) -or $source.Contains([IO.Path]::PathSeparator)) {
    throw 'Invalid fixed package root'
}
foreach ($relative in @('devflow_mapped_read/__init__.py', 'devflow_mapped_read/github_pages.py')) {
    if (-not (Test-Path -LiteralPath (Join-Path $source $relative) -PathType Leaf)) {
        throw 'Fixed Python package unavailable'
    }
}
if (-not $env:GITHUB_OUTPUT -or -not (Test-Path -LiteralPath $env:GITHUB_OUTPUT -PathType Leaf)) {
    throw 'Native action output unavailable'
}
[IO.File]::AppendAllText($env:GITHUB_OUTPUT, "pythonpath=$source" + [char]10, [Text.UTF8Encoding]::new($false))
