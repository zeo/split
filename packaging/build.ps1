# builds the engine pack in release/ and the app in dist/split, which only accepts that exact pack
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$ffmpegVersion = '9.0.2'
$ffmpegSha256 = '60f467265b1e312373dbcd92200c2618a74850f98d3d078e94296bb3fa2047ba'
$ffmpegUrl = "https://github.com/GyanD/codexffmpeg/releases/download/$ffmpegVersion/ffmpeg-$ffmpegVersion-essentials_build.zip"
$ffmpegDir = Join-Path $root 'build\ffmpeg'

# a separate environment keeps dev tools out of the bundle and the dev venv intact
$env:UV_PROJECT_ENVIRONMENT = Join-Path $root 'build\venv'
$uv = if (Get-Command uv -ErrorAction SilentlyContinue) { @('uv') } else { @('py', '-3.13', '-m', 'uv') }

function Invoke-Uv {
  param([string[]]$Arguments)
  $command = @($uv) + $Arguments
  & $command[0] @($command | Select-Object -Skip 1)
  if ($LASTEXITCODE -ne 0) { throw "uv $($Arguments -join ' ') failed with exit code $LASTEXITCODE" }
}

if (-not (Test-Path (Join-Path $ffmpegDir 'ffmpeg.exe'))) {
  New-Item -ItemType Directory -Force $ffmpegDir | Out-Null
  $archive = Join-Path $env:TEMP "ffmpeg-$ffmpegVersion.zip"
  Invoke-WebRequest -Uri $ffmpegUrl -OutFile $archive
  $actual = (Get-FileHash -Algorithm SHA256 $archive).Hash.ToLowerInvariant()
  if ($actual -ne $ffmpegSha256) { throw "ffmpeg archive hash mismatch: $actual" }
  $unpacked = Join-Path $env:TEMP "ffmpeg-$ffmpegVersion"
  Remove-Item -Recurse -Force $unpacked -ErrorAction SilentlyContinue
  Expand-Archive -Path $archive -DestinationPath $unpacked
  $inner = Join-Path $unpacked "ffmpeg-$ffmpegVersion-essentials_build"
  Copy-Item (Join-Path $inner 'bin\ffmpeg.exe') $ffmpegDir
  Copy-Item (Join-Path $inner 'LICENSE') $ffmpegDir
  Remove-Item -Recurse -Force $unpacked, $archive
}

Invoke-Uv @('sync', '--locked', '--python', '3.13', '--group', 'build', '--no-default-groups')
$engine = Join-Path $root 'dist\split-engine'
$app = Join-Path $root 'dist\split'
$release = Join-Path $root 'release'
Remove-Item -Recurse -Force $engine, $app, $release -ErrorAction SilentlyContinue
Invoke-Uv @('run', '--no-sync', 'python', '-m', 'PyInstaller', 'packaging\engine.spec', '--noconfirm', '--clean',
  '--distpath', 'dist', '--workpath', 'build\pyinstaller')

& (Join-Path $engine 'split-engine.exe') --self-test
if ($LASTEXITCODE -ne 0) { throw "engine self-test failed with exit code $LASTEXITCODE" }

$version = (Select-String -Path split\__init__.py -Pattern '__version__ = "(.+)"').Matches[0].Groups[1].Value
$base = "https://github.com/zeo/split/releases/download/v$version"
New-Item -ItemType Directory -Force $release, (Join-Path $app 'licenses') | Out-Null
$pack = Join-Path $release "split-engine-$version-windows-x86_64.tar.gz"
& "$env:SystemRoot\System32\tar.exe" -czf $pack -C $engine .
if ($LASTEXITCODE -ne 0) { throw "tar failed with exit code $LASTEXITCODE" }

# github takes files under 2 GiB
$limit = 1900MB
$buffer = [byte[]]::new(4MB)
$reader = [IO.File]::OpenRead($pack)
$parts = @(while ($reader.Position -lt $reader.Length) {
  $part = '{0}.{1:d3}' -f $pack, ([int][Math]::Floor($reader.Position / $limit) + 1)
  $end = [Math]::Min($reader.Position + $limit, $reader.Length)
  $writer = [IO.File]::Create($part)
  while ($reader.Position -lt $end) {
    $read = $reader.Read($buffer, 0, [Math]::Min($buffer.Length, $end - $reader.Position))
    $writer.Write($buffer, 0, $read)
  }
  $writer.Dispose()
  $name = Split-Path $part -Leaf
  @{
    name = $name
    url = "$base/$name"
    size = (Get-Item $part).Length
    sha256 = (Get-FileHash -Algorithm SHA256 $part).Hash.ToLowerInvariant()
  }
})
$reader.Dispose()
Remove-Item $pack

$env:SPLIT_ENGINE_MANIFEST = @{
  version = $version
  unpacked = [long](Get-ChildItem -Recurse -File $engine | Measure-Object -Property Length -Sum).Sum
  parts = $parts
} | ConvertTo-Json -Depth 3 -Compress
try {
  cargo build --release --locked
  if ($LASTEXITCODE -ne 0) { throw "cargo build failed with exit code $LASTEXITCODE" }
} finally {
  Remove-Item Env:SPLIT_ENGINE_MANIFEST
}
Copy-Item target\release\split.exe $app
Copy-Item LICENSE-MIT, LICENSE-APACHE, THIRD_PARTY_NOTICES.md (Join-Path $app 'licenses')
Write-Host "engine $version`: $($parts.Count) part(s), app: $((Get-Item (Join-Path $app 'split.exe')).Length) bytes"
