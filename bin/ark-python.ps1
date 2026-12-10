<#
.SYNOPSIS
  统一运行时启动器：从 current.json 读取 venv，不静默回退系统 Python。

.EXAMPLES
  .\\bin\\ark-python.ps1 --check
  .\\bin\\ark-python.ps1 -m ark_node probe
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Arguments
)

$ErrorActionPreference = 'Stop'
try {
    [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
    $OutputEncoding = New-Object Text.UTF8Encoding($false)
} catch { }

function Get-RuntimeRoot {
    if ($env:ARK_RUNTIME_ROOT) { return [IO.Path]::GetFullPath($env:ARK_RUNTIME_ROOT) }
    if ($env:OS -eq 'Windows_NT') { return 'D:\zhsh\workspace\runtime' }
    if ($env:HOME) { return (Join-Path $env:HOME 'workspace/runtime') }
    return '/home/zhsh/workspace/runtime'
}

$runtimeRoot = Get-RuntimeRoot
$currentPath = Join-Path $runtimeRoot 'current.json'
if (-not (Test-Path -LiteralPath $currentPath -PathType Leaf)) {
    [pscustomobject]@{ ok = $false; code = 'BLOCKED_RUNTIME_UNAVAILABLE'; detail = "current.json 不存在：$currentPath"; platform = 'windows'; source = 'NA-RUNTIME-NOT-READY' } | ConvertTo-Json -Compress
    exit 2
}

try {
    $current = Get-Content -LiteralPath $currentPath -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
    [pscustomobject]@{ ok = $false; code = 'BLOCKED_RUNTIME_UNAVAILABLE'; detail = "current.json 无法解析：$($_.Exception.Message)"; platform = 'windows'; source = 'NA-RUNTIME-NOT-READY' } | ConvertTo-Json -Compress
    exit 2
}

$python = [string]$current.venv_python
if (-not $python -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
    [pscustomobject]@{ ok = $false; code = 'BLOCKED_RUNTIME_UNAVAILABLE'; detail = "venv Python 不存在：$python"; platform = 'windows'; source = $(if ($current.source) { $current.source } else { 'NA-RUNTIME-NOT-READY' }) } | ConvertTo-Json -Compress
    exit 2
}

$nodeRoot = Split-Path -Parent $PSScriptRoot
$repoParent = Split-Path -Parent $nodeRoot
$pathParts = @($nodeRoot)
if (Test-Path -LiteralPath (Join-Path $repoParent 'lstest') -PathType Container) { $pathParts += $repoParent }
if ($env:PYTHONPATH) { $pathParts += $env:PYTHONPATH }
$env:PYTHONPATH = $pathParts -join ';'

if ($Arguments.Count -eq 1 -and $Arguments[0] -eq '--check') {
    $version = (& $python --version 2>&1 | Out-String).Trim()
    $importCode = 'import ark_node'
    if (Test-Path -LiteralPath (Join-Path $repoParent 'lstest') -PathType Container) { $importCode += '; import lstest.scripts' }
    $importOutput = (& $python -c $importCode 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        [pscustomobject]@{ ok = $false; code = 'RUNTIME_VERIFY_FAILED'; detail = $importOutput; platform = 'windows'; python_version = $version; runtime_version = $current.runtime_version; venv = $current.venv; source = $(if ($current.source) { $current.source } else { 'NA-RUNTIME-NOT-READY' }); import_checks = 'FAILED' } | ConvertTo-Json -Compress
        exit 1
    }
    $pipOutput = (& $python -m pip check 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        [pscustomobject]@{ ok = $false; code = 'RUNTIME_LOCK_MISMATCH'; detail = $pipOutput; platform = 'windows'; python_version = $version; runtime_version = $current.runtime_version; venv = $current.venv; source = $(if ($current.source) { $current.source } else { 'NA-RUNTIME-NOT-READY' }); import_checks = 'OK' } | ConvertTo-Json -Compress
        exit 1
    }
    [pscustomobject]@{
        ok = $true; code = 'OK'; platform = 'windows'; arch = $env:PROCESSOR_ARCHITECTURE
        python = $python; python_version = $version; runtime_version = $current.runtime_version
        venv = $current.venv; source = $current.source; lock_sha256 = $current.lock_sha256
        requirements_sha256 = $current.requirements_sha256; import_checks = 'OK'; pip_check = 'OK'
    } | ConvertTo-Json -Compress
    exit 0
}

$env:VIRTUAL_ENV = [string]$current.venv
$env:PATH = (Split-Path -Parent $python) + ';' + $env:PATH
$env:ARK_NODE_ROOT = $nodeRoot
& $python @Arguments
exit $LASTEXITCODE
