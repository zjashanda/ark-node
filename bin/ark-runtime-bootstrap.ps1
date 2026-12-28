<#
.SYNOPSIS
  Windows 原生运行时自举：不依赖预装 Python。

.DESCRIPTION
  读取 runtime.lock.json，校验 bytes/SHA-256，解压平台运行时，创建统一 venv，
  安装 requirements/runtime.lock，最后原子更新 current.json。
#>
[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$Offline,
    [switch]$Force,
    [string]$Lock,
    [string]$RuntimeRoot,
    [string]$Requirements,
    [double]$Timeout = 120
)

$ErrorActionPreference = 'Stop'
function Fail([string]$Code, [string]$Detail, [string]$Stage = 'runtime') {
    [pscustomobject]@{ ok = $false; code = $Code; stage = $Stage; detail = $Detail } | ConvertTo-Json -Compress
    exit 1
}
function Resolve-Root([string]$Value) {
    if ($Value) { return [IO.Path]::GetFullPath($Value) }
    if ($env:ARK_RUNTIME_ROOT) { return [IO.Path]::GetFullPath($env:ARK_RUNTIME_ROOT) }
    return 'D:\zhsh\workspace\runtime'
}
function Sha256([string]$Path) {
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
}
function Test-RuntimeLayout([string]$Root, [string]$Sha, [string]$Version) {
    $marker = Join-Path $Root '.ark-runtime-layout.json'
    if (-not (Test-Path -LiteralPath $Root -PathType Container)) { return $false }
    if (-not (Test-Path -LiteralPath $marker -PathType Leaf)) { return $false }
    try {
        $layout = Get-Content -LiteralPath $marker -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($layout.schema -ne 'ark.runtime.layout.v1') { return $false }
        if ([string]$layout.runtime_version -ne $Version) { return $false }
        if ([string]$layout.artifact_sha256 -ne $Sha.ToLowerInvariant()) { return $false }
        if ($layout.wheelhouse -and -not (Test-Path -LiteralPath (Join-Path $Root 'wheelhouse') -PathType Container)) { return $false }
        return $true
    } catch {
        return $false
    }
}

$repoRoot = $PSScriptRoot
for ($i = 0; $i -lt 6; $i++) {
    if (Test-Path -LiteralPath (Join-Path $repoRoot 'runtime.lock.json')) { break }
    $repoRoot = Split-Path -Parent $repoRoot
}
$runRoot = Resolve-Root $RuntimeRoot
# The launcher reads ARK_RUNTIME_ROOT; align it with the explicitly selected
# runtime root before any probe or final readback.
$env:ARK_RUNTIME_ROOT = $runRoot
$currentPath = Join-Path $runRoot 'current.json'
if ($Check) {
    & (Join-Path $PSScriptRoot 'ark-python.ps1') --check
    exit $LASTEXITCODE
}
if (-not $Lock) { $Lock = Join-Path $repoRoot 'runtime.lock.json' }
try {
    if ($Lock -match '^https?://') {
        $manifest = Invoke-RestMethod -Uri $Lock -TimeoutSec $Timeout
        $lockSha = ''
    } else {
        $lockPath = [IO.Path]::GetFullPath($Lock)
        $manifest = Get-Content -LiteralPath $lockPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $lockSha = Sha256 $lockPath
    }
} catch {
    Fail 'BLOCKED_RUNTIME_UNAVAILABLE' "读取运行时清单失败：$($_.Exception.Message)" 'manifest'
}
if ($manifest.schema -ne 'ark.runtime.lock.v1') { Fail 'RUNTIME_VERIFY_FAILED' '运行时清单 schema 不正确' 'manifest' }
$platform = 'windows-x86_64'
$entry = $manifest.platforms.$platform
if (-not $entry) { Fail 'BLOCKED_RUNTIME_UNAVAILABLE' "没有平台运行时：$platform" 'manifest' }
$artifact = $entry.artifact
if (-not $artifact.uri -or -not $artifact.sha256) { Fail 'BLOCKED_RUNTIME_UNAVAILABLE' 'artifact URI/SHA 不完整（Linux/Windows 产物需先发布）' 'manifest' }
if (-not $Requirements) {
    if ($manifest.requirements.path -match '^https?://') { Fail 'BLOCKED_RUNTIME_UNAVAILABLE' '远程清单必须显式提供 -Requirements' 'manifest' }
    $Requirements = Join-Path $repoRoot $manifest.requirements.path
}
$Requirements = [IO.Path]::GetFullPath($Requirements)
if (-not (Test-Path -LiteralPath $Requirements -PathType Leaf)) { Fail 'RUNTIME_LOCK_MISMATCH' "依赖锁不存在：$Requirements" 'manifest' }
$reqSha = Sha256 $Requirements
if ($manifest.requirements.sha256 -and $reqSha -ne $manifest.requirements.sha256.ToLowerInvariant()) {
    Fail 'RUNTIME_LOCK_MISMATCH' 'requirements/runtime.lock SHA-256 与清单不一致' 'manifest'
}
$runVersion = [string]$manifest.runtime_version
$pythonSeries = (([string]$entry.python_version -split '\.')[0..1] -join '.')
if (-not $pythonSeries) { $pythonSeries = '3.10' }
$pythonRoot = Join-Path $runRoot ('python\' + $pythonSeries + '\' + $runVersion)
if ((Test-Path -LiteralPath $currentPath -PathType Leaf) -and -not $Force) {
    $probeRaw = & (Join-Path $PSScriptRoot 'ark-python.ps1') --check 2>$null
    if ($LASTEXITCODE -eq 0) {
        try {
            $probeObj = ($probeRaw | Out-String) | ConvertFrom-Json
            $baseMismatch = @($probeObj.warnings | Where-Object { $_.code -eq 'RUNTIME_BASE_MISMATCH' }).Count -gt 0
            if ($baseMismatch) {
                # A venv created from an older portable Python can still import
                # today's packages, but it is not the runtime the lock declares.
                # Rebuild both the portable runtime and the venv instead of
                # silently accepting the warning.
                $Force = $true
            } elseif ($probeObj.runtime_version -eq $runVersion -and
                [string]$probeObj.requirements_sha256 -eq $reqSha -and
                (Test-RuntimeLayout $pythonRoot $artifact.sha256 $runVersion)) {
                $probeRaw | Out-String | ForEach-Object { $_.TrimEnd() }
                exit 0
            }
        } catch {
            # A stale or malformed current.json must continue into repair.
        }
    }
}

$cache = Join-Path $runRoot 'cache\runtime'
New-Item -ItemType Directory -Force -Path $cache | Out-Null
$artifactName = [IO.Path]::GetFileName(([Uri]$artifact.uri).AbsolutePath)
$artifactBase = [IO.Path]::GetFileNameWithoutExtension($artifactName)
$artifactExt = [IO.Path]::GetExtension($artifactName)
$archive = Join-Path $cache ($artifactBase + '-' + $artifact.sha256.Substring(0, 12) + $artifactExt)
if (-not (Test-Path -LiteralPath $archive) -or (Sha256 $archive) -ne $artifact.sha256.ToLowerInvariant()) {
    if ($Offline) { Fail 'BLOCKED_RUNTIME_UNAVAILABLE' "离线模式缺少运行时缓存：$archive" 'download' }
    try {
        $uri = [string]$artifact.uri
        if ($artifact.mirror_uri -and $env:ARK_OSS_RUNTIME_BASE) {
            $uri = ([string]$artifact.mirror_uri).Replace('OSS_RUNTIME_BASE', $env:ARK_OSS_RUNTIME_BASE)
        }
        Invoke-WebRequest -Uri $uri -OutFile $archive -UseBasicParsing -TimeoutSec $Timeout
    } catch {
        Fail 'BLOCKED_RUNTIME_UNAVAILABLE' "下载运行时失败：$($_.Exception.Message)" 'download'
    }
}
if ($artifact.bytes -and (Get-Item -LiteralPath $archive).Length -ne [int64]$artifact.bytes) {
    Fail 'RUNTIME_ARTIFACT_SHA_MISMATCH' '运行时字节数与清单不一致' 'verify'
}
if ((Sha256 $archive) -ne $artifact.sha256.ToLowerInvariant()) {
    Fail 'RUNTIME_ARTIFACT_SHA_MISMATCH' '运行时 SHA-256 与清单不一致' 'verify'
}

$stamp = "$PID-" + (Get-Date -Format 'yyyyMMdd-HHmmss')
$extract = Join-Path $cache ('.extract-' + $stamp)
$layoutMarker = Join-Path $pythonRoot '.ark-runtime-layout.json'
$layoutValid = Test-RuntimeLayout $pythonRoot $artifact.sha256 $runVersion
if ($Force -or -not $layoutValid) {
    if (Test-Path -LiteralPath $pythonRoot) { Remove-Item -LiteralPath $pythonRoot -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $extract | Out-Null
    try {
        Expand-Archive -LiteralPath $archive -DestinationPath $extract -Force
        $source = $extract
        if ($entry.archive_root) { $source = Join-Path $extract ([string]$entry.archive_root) }
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $pythonRoot) | Out-Null
        if (Test-Path -LiteralPath $pythonRoot) { Remove-Item -LiteralPath $pythonRoot -Recurse -Force }
        Move-Item -LiteralPath $source -Destination $pythonRoot
        $layoutPayload = [ordered]@{
            schema = 'ark.runtime.layout.v1'
            runtime_version = $runVersion
            artifact_sha256 = $artifact.sha256.ToLowerInvariant()
            wheelhouse = [bool](Test-Path -LiteralPath (Join-Path $pythonRoot 'wheelhouse') -PathType Container)
        }
        [IO.File]::WriteAllText($layoutMarker, ($layoutPayload | ConvertTo-Json -Compress), (New-Object Text.UTF8Encoding($false)))
    } catch {
        Fail 'RUNTIME_ARTIFACT_SHA_MISMATCH' "解压运行时失败：$($_.Exception.Message)" 'extract'
    } finally {
        if (Test-Path -LiteralPath $extract) { Remove-Item -LiteralPath $extract -Recurse -Force }
    }
}
$python = Join-Path $pythonRoot ([string]$entry.python_rel)
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $found = Get-ChildItem -LiteralPath $pythonRoot -Recurse -Filter 'python.exe' -File | Select-Object -First 1
    if ($found) { $python = $found.FullName } else { Fail 'RUNTIME_ARTIFACT_SHA_MISMATCH' '运行时包内找不到 python.exe' 'extract' }
}
$pth = Get-ChildItem -LiteralPath (Split-Path -Parent $python) -Filter 'python*._pth' -File | Select-Object -First 1
if ($pth) {
    $lines = @(Get-Content -LiteralPath $pth.FullName -Encoding UTF8)
    foreach ($line in @('Lib','Lib\site-packages','import site')) { if ($lines -notcontains $line) { $lines += $line } }
    [IO.File]::WriteAllLines($pth.FullName, $lines, (New-Object Text.UTF8Encoding($false)))
}
$venv = Join-Path $runRoot 'venvs\noahsark'
$venvPython = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf) -or $Force) {
    if ($Force -and (Test-Path -LiteralPath $venv)) { Remove-Item -LiteralPath $venv -Recurse -Force }
    & $python -m venv $venv
    if ($LASTEXITCODE -ne 0) { Fail 'RUNTIME_VERIFY_FAILED' '创建统一 venv 失败；产物必须包含 Lib\\venv 和 Lib\\ensurepip' 'venv' }
}
$pipArgs = @('-m', 'pip', 'install', '--disable-pip-version-check', '-r', $Requirements)
$wheelhouse = Join-Path $pythonRoot 'wheelhouse'
if (Test-Path -LiteralPath $wheelhouse -PathType Container) {
    $pipArgs += @('--find-links', $wheelhouse, '--no-index')
}
elseif ($Offline) { $pipArgs += '--no-index' }
& $venvPython @pipArgs
if ($LASTEXITCODE -ne 0) { Fail 'RUNTIME_LOCK_MISMATCH' '安装依赖失败' 'dependencies' }

$record = [ordered]@{
    schema = 'ark.runtime.current.v1'; runtime_version = $runVersion
    python_version = [string]$entry.python_version; platform = $platform
    arch = $env:PROCESSOR_ARCHITECTURE; python_exe = $python; venv = $venv
    venv_python = $venvPython; source = 'portable'; artifact_sha256 = $artifact.sha256
    artifact_bytes = $artifact.bytes; lock_sha256 = $lockSha; requirements_sha256 = $reqSha
    installed_at = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'); switched_at = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
    history = @()
}
$tmp = $currentPath + '.tmp-' + $PID
[IO.File]::WriteAllText($tmp, ($record | ConvertTo-Json -Depth 8), (New-Object Text.UTF8Encoding($false)))
Move-Item -LiteralPath $tmp -Destination $currentPath -Force
& (Join-Path $PSScriptRoot 'ark-python.ps1') --check
exit $LASTEXITCODE
