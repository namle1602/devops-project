param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[0-9a-f]{40}$')]
    [string] $ExpectedCommit,
    [Parameter(Mandatory)]
    [string] $Destination
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$out = (Resolve-Path -LiteralPath $Destination).Path
if (-not (Test-Path -LiteralPath $out -PathType Container)) {
    throw 'Destination must be an existing controlled directory'
}
$ref = 'refs/heads/codex/final-foundation-integration'
$tip = git -C $repo rev-parse --verify $ref
if ($LASTEXITCODE -ne 0 -or $tip -cne $ExpectedCommit) {
    throw 'Integration branch does not match the approved commit'
}

$filename = "foundation-i1-$ExpectedCommit.bundle"
$bundle = Join-Path $out $filename
$checksum = "$bundle.sha256"
foreach ($path in @($bundle, $checksum)) {
    if (Test-Path -LiteralPath $path) { throw "Already exists: $path" }
}

git -C $repo bundle create $bundle $ref
if ($LASTEXITCODE -ne 0) { throw 'Bundle creation failed' }
$bundleTip = git -C $repo bundle list-heads $bundle $ref
if ($LASTEXITCODE -ne 0 -or $bundleTip -cne "$ExpectedCommit $ref") {
    throw 'Bundle tip changed during export'
}
git -C $repo bundle verify $bundle
if ($LASTEXITCODE -ne 0) { throw 'Bundle verification failed' }
$hash = (Get-FileHash -LiteralPath $bundle -Algorithm SHA256).Hash.ToLowerInvariant()
Set-Content -LiteralPath $checksum -Value "$hash  $filename" -Encoding ascii -NoNewline
Write-Output "$hash  $bundle"
