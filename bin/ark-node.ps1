<#
.SYNOPSIS
  ark-node 启动器（Windows）：不安装也能直接跑。

.EXAMPLE
  .\bin\ark-node.ps1 probe --out capability.json

.NOTES
  优先使用统一运行时启动器 ark-python.ps1；只有显式设置
  ARK_NODE_ALLOW_SYSTEM_PYTHON=1 时才允许系统 Python。
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Arguments
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$arkPython = Join-Path $PSScriptRoot 'ark-python.ps1'
if (Test-Path -LiteralPath $arkPython -PathType Leaf) {
    & $arkPython -m ark_node @Arguments
    exit $LASTEXITCODE
}

if ($env:ARK_NODE_ALLOW_SYSTEM_PYTHON -ne '1') {
    Write-Error 'ark-node: 未找到统一运行时。请先执行 bin\\ark-runtime-bootstrap.ps1，或显式设置 ARK_NODE_ALLOW_SYSTEM_PYTHON=1 仅供诊断'
    exit 2
}
$python = if ($env:ARK_NODE_PYTHON) { $env:ARK_NODE_PYTHON } else { 'python' }

if (-not (Get-Command $python -ErrorAction SilentlyContinue)) {
    Write-Error "ark-node: 找不到 $python，请安装 Python 3.8+ 或设置 `$env:ARK_NODE_PYTHON"
    exit 2
}

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$root;$env:PYTHONPATH" } else { $root }
& $python -m ark_node @Arguments
exit $LASTEXITCODE
