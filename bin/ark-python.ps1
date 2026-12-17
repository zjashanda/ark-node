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
    $pointers = @()
    if ($env:ARK_RUNTIME_CURRENT) { $pointers += $env:ARK_RUNTIME_CURRENT }
    if ($env:ARK_NODE_HOME) { $pointers += (Join-Path $env:ARK_NODE_HOME 'runtime-current.json') }
    if ($env:HOME) { $pointers += (Join-Path $env:HOME '.config/ark/runtime-current.json') }
    foreach ($pointer in $pointers) {
        if ($pointer -and (Test-Path -LiteralPath $pointer -PathType Leaf)) {
            try {
                $data = Get-Content -LiteralPath $pointer -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($data.runtime_root) { return [IO.Path]::GetFullPath([string]$data.runtime_root) }
                if ($data.root) { return [IO.Path]::GetFullPath([string]$data.root) }
                return [IO.Path]::GetFullPath((Split-Path -Parent $pointer))
            } catch { }
        }
    }
    $candidates = @()
    if ($env:ARK_WORKSPACE_ROOT) { $candidates += (Join-Path $env:ARK_WORKSPACE_ROOT 'runtime') }
    $cursor = (Get-Location).Path
    while ($true) {
        $candidates += (Join-Path $cursor 'runtime')
        $parent = Split-Path -Parent $cursor
        if (-not $parent -or $parent -eq $cursor) { break }
        $cursor = $parent
    }
    $repoParent = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    if ($repoParent) { $candidates += (Join-Path $repoParent 'runtime') }
    if ($env:HOME) { $candidates += (Join-Path $env:HOME 'workspace/runtime') }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath (Join-Path $candidate 'current.json') -PathType Leaf) { return [IO.Path]::GetFullPath($candidate) }
    }
    if ($env:OS -eq 'Windows_NT') {
        $legacy = 'D:\zhsh\workspace\runtime'
        if (Test-Path -LiteralPath (Join-Path $legacy 'current.json') -PathType Leaf) { return $legacy }
    } elseif (Test-Path -LiteralPath '/home/zhsh/workspace/runtime/current.json' -PathType Leaf) {
        return '/home/zhsh/workspace/runtime'
    }
    if ($env:HOME) { return [IO.Path]::GetFullPath((Join-Path $env:HOME 'workspace/runtime')) }
    return 'D:\zhsh\workspace\runtime'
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
    # 单一校验入口：runtime check 同时覆盖 Python、锁、依赖导入、TTS 包数据和配置。
    $env:ARK_RUNTIME_ROOT = $runtimeRoot
    & $python -m ark_node runtime check
    exit $LASTEXITCODE
}

$env:VIRTUAL_ENV = [string]$current.venv
$env:PATH = (Split-Path -Parent $python) + ';' + $env:PATH
$env:ARK_NODE_ROOT = $nodeRoot
& $python @Arguments
exit $LASTEXITCODE
