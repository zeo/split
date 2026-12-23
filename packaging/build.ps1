# builds the app in dist/split, which only accepts the one engine it was built with. that is the released engine
# in packaging/engine.json while nothing that goes into an engine has changed, so an update leaves the 2 GB
# download alone. otherwise a new engine pack lands in release/ too
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$app = Join-Path $root 'dist\split'
$release = Join-Path $root 'release'
Remove-Item -Recurse -Force $app, $release -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $release, (Join-Path $app 'licenses') | Out-Null

# everything an engine is made from. git's own hashes don't depend on line endings, and the app's version
# changes with every release
$inputs = @('split', 'uv.lock', 'assets/icon.ico') + @('ps1', 'py', 'spec' | ForEach-Object { "packaging/engine.$_" })
$listing = @(git ls-tree -r HEAD -- @inputs | Where-Object { $_ -notlike '*split/__init__.py' }) +
  @(git show HEAD:split/__init__.py | Where-Object { $_ -notlike '__version__ = *' })
if ($LASTEXITCODE -ne 0) { throw 'git could not list what the engine is made from' }
$digest = [Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($listing -join "`n"))
$source = [BitConverter]::ToString($digest).Replace('-', '').ToLowerInvariant()
if (git status --porcelain -- @inputs) { $source = 'uncommitted' }

$manifest = Join-Path $PSScriptRoot 'engine.json'
$engine = Get-Content -Raw $manifest | ConvertFrom-Json
if ($engine.source -ne $source) {
  $manifest = Join-Path $release 'engine.json'
  & (Join-Path $PSScriptRoot 'engine.ps1') -Manifest $manifest -Source $source
  $engine = Get-Content -Raw $manifest | ConvertFrom-Json
  Write-Host '::warning::This release has a new engine. Commit its engine.json to packaging/ so the next one can reuse it.'
}

$env:SPLIT_ENGINE_MANIFEST = $engine | ConvertTo-Json -Depth 3 -Compress
try {
  cargo build --release --locked
  if ($LASTEXITCODE -ne 0) { throw "cargo build failed with exit code $LASTEXITCODE" }
} finally {
  Remove-Item Env:SPLIT_ENGINE_MANIFEST
}
Copy-Item target\release\split.exe $app
Copy-Item LICENSE-MIT, LICENSE-APACHE, THIRD_PARTY_NOTICES.md (Join-Path $app 'licenses')
Write-Host "engine $($engine.version): $($engine.parts.Count) part(s), app: $((Get-Item (Join-Path $app 'split.exe')).Length) bytes"
