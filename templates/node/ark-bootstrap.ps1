<#
.SYNOPSIS
  NoahsArk greenfield node bootstrap for Windows (zero preinstalled Ark files).
.DESCRIPTION
  Read OSS index.json, install a verified ark-sync-v1.ps1, sync repos/tools and
  runtime locks, verify pins, build the unified venv, optionally run agent
  ensure, and write bootstrap-receipt.json. -Check is read-only; -Apply writes.
#>
[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$Apply,
    [switch]$NodeOnly,
    [switch]$SkipRuntime,
    [switch]$SkipAgentEnsure,
    [switch]$CreateAgent,
    [switch]$AllowDevBootstrap,
    [string]$IndexUrl = 'https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/index.json',
    [string]$SyncPointer = '',
    [string]$Workspace = '',
    [string]$ToolsManifestUrl = '',
    [string]$StorageUrl = '',
    [string]$KnowledgeUrl = '',
    [string]$WorkspaceId = '',
    [string]$AgentId = '',
    [string]$AgentName = '',
    [string]$Role = 'jinyiwei',
    [string]$Node = '',
    [string]$Runtime = '',
    [string]$MulticaBin = 'multica',
    [double]$Timeout = 180
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }

$script:Schema = 'ark.node-bootstrap.v1'
$script:StartedAt = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
$script:Steps = New-Object System.Collections.ArrayList
$script:Blockers = New-Object System.Collections.ArrayList
$script:RepoStates = New-Object System.Collections.ArrayList
$script:WorkspaceRoot = $null
$script:WorkspaceSource = ''
$script:LogPath = $null
$script:FinalStatus = 'PREVIEW'
$script:Index = $null
$script:ToolsManifest = $null
$script:RuntimeResult = @{ status = 'NA-NOT-RUN' }
$script:AgentResult = @{ status = 'NA-NOT-RUN' }
$script:RuntimeLock = @{ status = 'NA-NOT-RUN' }
$script:SelfState = @{ status = 'NA-NOT-CHECKED' }
$script:Missing = New-Object System.Collections.ArrayList
$script:ToolStates = New-Object System.Collections.ArrayList
$script:ResolvedWorkspaceId = ''
$script:ResolvedAgentId = ''
$script:ResolvedAgentName = ''

if ($Check -and $Apply) {
    Write-Output (@{ ok = $false; code = 'BLOCKED_BOOTSTRAP_MODE'; detail = '-Check and -Apply are mutually exclusive' } | ConvertTo-Json -Compress)
    exit 2
}
if (-not $Check -and -not $Apply) { $Check = $true }
if ($NodeOnly) { $SkipAgentEnsure = $true }

function Write-BootstrapLog([string]$Message) {
    if (-not $script:LogPath) { return }
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -LiteralPath $script:LogPath -Value $line -Encoding UTF8 -ErrorAction SilentlyContinue
}

function Add-Step([string]$Name, [string]$Status, [string]$Detail = '') {
    [void]$script:Steps.Add([ordered]@{ name = $Name; status = $Status; detail = $Detail })
    Write-BootstrapLog ('[{0}] {1} {2}' -f $Status, $Name, $Detail)
}

function Add-Blocker([string]$Code, [string]$Detail, [string]$Stage = 'bootstrap') {
    [void]$script:Blockers.Add([ordered]@{ code = $Code; stage = $Stage; detail = $Detail })
    Write-BootstrapLog ('[BLOCKED] {0} {1}' -f $Code, $Detail)
}

function Get-WorkspaceRoot {
    if ($Workspace) { return @{ root = [IO.Path]::GetFullPath($Workspace); source = 'explicit' } }
    if ($env:ARK_WORKSPACE_ROOT) {
        return @{ root = [IO.Path]::GetFullPath($env:ARK_WORKSPACE_ROOT); source = 'env' }
    }
    $dFixed = $false
    try { $dFixed = ([System.IO.DriveInfo]::new('D')).DriveType -eq [System.IO.DriveType]::Fixed } catch { $dFixed = $false }
    if ($dFixed) { return @{ root = 'D:\zhsh\workspace'; source = 'windows-d-fixed' } }
    if ($env:OS -ne 'Windows_NT' -and $env:HOME) {
        return @{ root = (Join-Path $env:HOME 'workspace'); source = 'home-no-d' }
    }
    throw 'cannot resolve workspace root: Windows formal workspace requires a fixed D: drive (D:\zhsh\workspace); pass -Workspace explicitly for a test root'
}

function Assert-WorkspacePolicy([string]$Root) {
    if ($env:OS -ne 'Windows_NT') { return }
    $resolved = [IO.Path]::GetFullPath($Root)
    if ($resolved -match '^[A-Za-z]:\\' -and $resolved.Substring(0, 1).ToUpperInvariant() -eq 'C') {
        throw ('formal workspace must not be on C: ' + $resolved)
    }
}

function Get-Sha256([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Invoke-Json([string]$Url) {
    $headers = @{ 'Cache-Control' = 'no-cache'; 'Accept' = 'application/json' }
    return Invoke-RestMethod -Uri $Url -Headers $headers -TimeoutSec $Timeout
}

function Save-VerifiedFile([string]$Url, [string]$Dest, [long]$Bytes, [string]$Sha256, [string]$Label) {
    $temp = $Dest + '.new-' + $PID
    try {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Dest) | Out-Null
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
        $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
        if ($curl) {
            & $curl.Source -fsSL --retry 3 -o $temp $Url
            if ($LASTEXITCODE -ne 0) { throw ('curl exit ' + $LASTEXITCODE) }
        } else {
            Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $temp -TimeoutSec $Timeout
        }
        if (-not (Test-Path -LiteralPath $temp -PathType Leaf)) { throw 'download produced no file' }
        $actualBytes = (Get-Item -LiteralPath $temp).Length
        if ($Bytes -gt 0 -and $actualBytes -ne $Bytes) { throw ('bytes mismatch: expected={0} actual={1}' -f $Bytes, $actualBytes) }
        $actualSha = Get-Sha256 $temp
        if ($Sha256 -and $actualSha -ne $Sha256.ToLowerInvariant()) { throw ('sha256 mismatch: expected={0} actual={1}' -f $Sha256, $actualSha) }
        Move-Item -LiteralPath $temp -Destination $Dest -Force
        return @{ ok = $true; code = 'OK'; bytes = $actualBytes; sha256 = $actualSha; path = $Dest }
    } catch {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
        return @{ ok = $false; code = 'BLOCKED_TOOL_SHA256'; detail = ('{0}: {1}' -f $Label, $_.Exception.Message) }
    }
}

function Get-ToolEntry($Manifest, [string]$Name) {
    if (-not $Manifest -or -not $Manifest.tools) { return $null }
    if ($Manifest.tools -is [System.Array]) {
        return ($Manifest.tools | Where-Object { [string]$_.name -eq $Name } | Select-Object -First 1)
    }
    if ($Manifest.tools.PSObject.Properties['name']) {
        if ([string]$Manifest.tools.name -eq $Name) { return $Manifest.tools }
        return $null
    }
    $property = $Manifest.tools.PSObject.Properties[$Name]
    if (-not $property) { return $null }
    $value = $property.Value
    if ($value -is [System.Array]) {
        return ($value | Where-Object { [string]$_.name -eq $Name } | Select-Object -First 1)
    }
    if ($value.url -or $value.uri) { return $value }
    foreach ($key in @('win-x64', 'windows-x86_64', 'linux-x64')) {
        if ($value.$key) { return $value.$key }
    }
    return $value
}

function Resolve-ToolUrl($Entry, [string]$ToolsBase, [string]$IndexBase) {
    $raw = [string]$Entry.url
    if (-not $raw) { $raw = [string]$Entry.uri }
    if (-not $raw) { return '' }
    $uri = $null
    try { $uri = [Uri]$raw } catch { return $raw }
    if (-not $uri.IsAbsoluteUri) { return $raw }
    $tail = [string]$uri.AbsolutePath
    $marker = '/tools/'
    $pos = $tail.LastIndexOf($marker)
    if ($pos -ge 0) {
        return ($ToolsBase.TrimEnd('/') + '/' + $tail.Substring($pos + $marker.Length).TrimStart('/'))
    }
    $name = [IO.Path]::GetFileName($tail)
    if ($name) { return ($IndexBase.TrimEnd('/') + '/' + $name) }
    return $raw
}

function Get-RepoPins($Index) {
    $pins = @{}
    foreach ($item in @($Index.items)) {
        if (-not $item) { continue }
        $id = [string]$item.id
        $kind = [string]$item.kind
        $commit = [string]$item.source_commit
        if (-not $commit) { $commit = [string]$item.commit }
        if (-not $commit) { continue }
        $name = ''
        if ($id.StartsWith('git.')) { $name = $id.Substring(4) }
        elseif ($kind -eq 'git' -and $item.source_repo) { $name = ([string]$item.source_repo).Split('/')[-1] }
        if ($name) { $pins[$name] = $commit }
    }
    # index.git.commit is the index-content commit, not a source pin.  Only
    # index.items[].source_commit (or id=git.<repo>) may pin a repository.
    return $pins
}

function Get-RepoState([string]$Name, [string]$Pin, [string]$Root) {
    $path = Join-Path (Join-Path $Root 'repos') $Name
    $state = [ordered]@{ name = $Name; pin = $Pin; path = $path; actual = $null; status = 'MISSING' }
    if (-not (Test-Path -LiteralPath $path -PathType Container)) { return $state }
    $stampPath = Join-Path $path '.ark_version'
    if (Test-Path -LiteralPath $stampPath -PathType Leaf) {
        $stamp = (Get-Content -LiteralPath $stampPath -Raw -Encoding UTF8).Trim()
        $commit = ($stamp -split '\s+')[0]
        $state.actual = $commit
        $state.status = 'STALE'
        if ($Pin -and $commit -and ($commit -eq $Pin -or $commit.StartsWith($Pin) -or $Pin.StartsWith($commit))) {
            $state.status = 'OK'
        }
        return $state
    }
    if (Test-Path -LiteralPath (Join-Path $path '.git') -PathType Container) {
        $head = & git -C $path rev-parse HEAD 2>$null
        if ($LASTEXITCODE -eq 0 -and $head) {
            $state.actual = ([string]$head).Trim()
            $state.status = 'STALE'
            if ($Pin -and ($state.actual -eq $Pin -or $state.actual.StartsWith($Pin) -or $Pin.StartsWith($state.actual))) {
                $state.status = 'OK'
            }
            return $state
        }
    }
    $state.status = 'STALE'
    return $state
}

function Get-ToolState([string]$Name, $Manifest, [string]$Root) {
    $entry = Get-ToolEntry $Manifest $Name
    $path = Join-Path (Join-Path $Root 'tools') $Name
    $state = [ordered]@{
        name = $Name
        path = $path
        status = 'MISSING'
        expected_sha256 = $null
        actual_sha256 = $null
        expected_bytes = $null
        actual_bytes = $null
    }
    if ($entry -and $entry.sha256) { $state.expected_sha256 = ([string]$entry.sha256).ToLowerInvariant() }
    if ($entry -and $entry.bytes) { $state.expected_bytes = [long]$entry.bytes }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $state }
    $state.actual_sha256 = Get-Sha256 $path
    $state.actual_bytes = (Get-Item -LiteralPath $path).Length
    if (-not $state.expected_sha256 -or -not $state.expected_bytes) {
        $state.status = 'UNPINNED'
    } elseif ($state.actual_sha256 -eq $state.expected_sha256 -and $state.actual_bytes -eq $state.expected_bytes) {
        $state.status = 'OK'
    } else {
        $state.status = 'STALE'
    }
    return $state
}

function Get-SelfState($Manifest) {
    if (-not $PSCommandPath -or -not (Test-Path -LiteralPath $PSCommandPath -PathType Leaf)) {
        return [ordered]@{
            status = 'NA-PIPE'
            path = $PSCommandPath
            expected_sha256 = $null
            actual_sha256 = $null
            expected_bytes = $null
            actual_bytes = $null
        }
    }
    $entry = Get-ToolEntry $Manifest 'ark-bootstrap.ps1'
    $state = [ordered]@{
        status = 'NA-NOT-IN-MANIFEST'
        path = $PSCommandPath
        expected_sha256 = $null
        actual_sha256 = (Get-Sha256 $PSCommandPath)
        expected_bytes = $null
        actual_bytes = (Get-Item -LiteralPath $PSCommandPath).Length
    }
    if (-not $entry) { return $state }
    $state.expected_sha256 = ([string]$entry.sha256).ToLowerInvariant()
    if ($entry.bytes) { $state.expected_bytes = [long]$entry.bytes }
    if (-not $state.expected_sha256 -or -not $state.expected_bytes) {
        $state.status = 'UNPINNED'
        return $state
    }
    if ($state.actual_sha256 -eq $state.expected_sha256 -and $state.actual_bytes -eq $state.expected_bytes) {
        $state.status = 'OK'
    } else {
        $state.status = 'STALE'
    }
    return $state
}

function Assert-BootstrapSelfState($State) {
    if ($State.status -eq 'OK' -or $AllowDevBootstrap) { return }
    switch ([string]$State.status) {
        'NA-NOT-IN-MANIFEST' {
            Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' (
                'tools manifest does not contain ark-bootstrap.ps1; publish the entry before using OSS-first onboarding'
            ) 'tools'
        }
        'UNPINNED' {
            Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' (
                'tools manifest entry for ark-bootstrap.ps1 lacks bytes/sha256; cannot verify the entry point'
            ) 'tools'
        }
        'NA-PIPE' {
            Stop-Bootstrap 'BLOCKED_BOOTSTRAP_UNPUBLISHED' (
                'bootstrap must run from a file so its bytes/sha256 can be verified; pipe mode is disabled'
            ) 'tools'
        }
        'STALE' {
            Stop-Bootstrap 'BLOCKED_BOOTSTRAP_STALE' (
                'running bootstrap does not match the tools manifest; re-download from OSS: ' + [string]$State.path
            ) 'tools'
        }
        default {
            Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' (
                'bootstrap self-check failed: ' + [string]$State.status
            ) 'tools'
        }
    }
}

function Resolve-RuntimeLock([string]$Root) {
    $candidates = @(
        [ordered]@{ path = (Join-Path (Join-Path $Root 'runtime') 'runtime.lock.json'); source = 'runtime/runtime.lock.json' },
        [ordered]@{ path = (Join-Path $Root 'runtime.lock.json'); source = 'runtime.lock.json' }
    )
    foreach ($candidate in $candidates) {
        if (-not (Test-Path -LiteralPath $candidate.path -PathType Leaf)) { continue }
        try {
            $manifest = Get-Content -LiteralPath $candidate.path -Raw -Encoding UTF8 | ConvertFrom-Json
        } catch {
            return [ordered]@{ status = 'BLOCKED'; code = 'BLOCKED_RUNTIME_LOCK'; detail = ('runtime lock unreadable: ' + $candidate.path + ': ' + $_.Exception.Message); lock_path = $candidate.path }
        }
        if ([string]$manifest.schema -ne 'ark.runtime.lock.v1') {
            return [ordered]@{ status = 'BLOCKED'; code = 'BLOCKED_RUNTIME_LOCK'; detail = ('runtime lock schema invalid: ' + [string]$manifest.schema); lock_path = $candidate.path }
        }
        $rawRequirement = [string]$manifest.requirements.path
        if (-not $rawRequirement) {
            return [ordered]@{ status = 'BLOCKED'; code = 'BLOCKED_RUNTIME_LOCK'; detail = 'runtime lock has no requirements.path'; lock_path = $candidate.path }
        }
        if ($rawRequirement -match '^https?://') {
            return [ordered]@{ status = 'BLOCKED'; code = 'BLOCKED_RUNTIME_LOCK'; detail = 'remote requirements.path is not supported by node bootstrap'; lock_path = $candidate.path }
        }
        $lockDir = Split-Path -Parent $candidate.path
        if ([IO.Path]::IsPathRooted($rawRequirement)) { $requirementPath = [IO.Path]::GetFullPath($rawRequirement) }
        else { $requirementPath = [IO.Path]::GetFullPath((Join-Path $lockDir $rawRequirement)) }
        if (-not (Test-Path -LiteralPath $requirementPath -PathType Leaf)) {
            foreach ($fallback in @(
                (Join-Path (Join-Path $Root 'requirements') 'runtime.lock'),
                (Join-Path (Join-Path $Root 'runtime') 'requirements-runtime.lock'),
                (Join-Path $Root 'requirements-runtime.lock')
            )) {
                if (Test-Path -LiteralPath $fallback -PathType Leaf) { $requirementPath = [IO.Path]::GetFullPath($fallback); break }
            }
        }
        if (-not (Test-Path -LiteralPath $requirementPath -PathType Leaf)) {
            return [ordered]@{
                status = 'BLOCKED'
                code = 'BLOCKED_RUNTIME_LOCK'
                detail = ('requirements file missing: lock=' + $candidate.path + ' requirements=' + $requirementPath)
                lock_path = $candidate.path
                requirements_path = $requirementPath
            }
        }
        $actualRequirementBytes = (Get-Item -LiteralPath $requirementPath).Length
        $expectedRequirementBytes = $manifest.requirements.bytes
        if ($expectedRequirementBytes -and [int64]$expectedRequirementBytes -ne $actualRequirementBytes) {
            return [ordered]@{
                status = 'BLOCKED'
                code = 'BLOCKED_RUNTIME_LOCK'
                detail = ('requirements bytes mismatch: expected=' + [string]$expectedRequirementBytes + ' actual=' + [string]$actualRequirementBytes)
                lock_path = $candidate.path
                requirements_path = $requirementPath
            }
        }
        $actualRequirementSha = Get-Sha256 $requirementPath
        $expectedRequirementSha = ([string]$manifest.requirements.sha256).ToLowerInvariant()
        if ($expectedRequirementSha -and $actualRequirementSha -ne $expectedRequirementSha) {
            return [ordered]@{
                status = 'BLOCKED'
                code = 'BLOCKED_RUNTIME_LOCK'
                detail = ('requirements sha256 mismatch: expected=' + $expectedRequirementSha + ' actual=' + $actualRequirementSha)
                lock_path = $candidate.path
                requirements_path = $requirementPath
            }
        }
        return [ordered]@{
            status = 'OK'
            source = $candidate.source
            lock_path = $candidate.path
            requirements_path = $requirementPath
            runtime_version = [string]$manifest.runtime_version
            lock_sha256 = Get-Sha256 $candidate.path
            requirements_sha256 = $actualRequirementSha
            requirements_bytes = $actualRequirementBytes
        }
    }
    return [ordered]@{
        status = 'MISSING'
        code = 'MISSING_RUNTIME_LOCK'
        detail = 'runtime lock not found; expected runtime/runtime.lock.json or runtime.lock.json'
    }
}

function Get-RuntimeState([string]$Root) {
    $lock = Resolve-RuntimeLock $Root
    $result = [ordered]@{ status = 'MISSING'; lock = $lock }
    if ($lock.status -eq 'BLOCKED') {
        $result.status = 'BLOCKED'
        return $result
    }
    if ($lock.status -ne 'OK') { return $result }
    $currentPath = Join-Path (Join-Path $Root 'runtime') 'current.json'
    $result.current_path = $currentPath
    if (-not (Test-Path -LiteralPath $currentPath -PathType Leaf)) {
        $result.status = 'MISSING'
        $result.detail = 'runtime/current.json is missing'
        return $result
    }
    try { $current = Get-Content -LiteralPath $currentPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch {
        $result.status = 'STALE'
        $result.detail = 'runtime/current.json is unreadable'
        return $result
    }
    $result.runtime_version = [string]$current.runtime_version
    $result.venv_python = [string]$current.venv_python
    if ([string]$current.runtime_version -ne [string]$lock.runtime_version) {
        $result.status = 'STALE'
        $result.detail = 'runtime/current.json version does not match runtime lock'
        return $result
    }
    if ($lock.requirements_sha256 -and [string]$current.requirements_sha256 -ne [string]$lock.requirements_sha256) {
        $result.status = 'STALE'
        $result.detail = 'runtime/current.json requirements sha256 does not match runtime lock'
        return $result
    }
    if (-not $current.venv_python -or -not (Test-Path -LiteralPath ([string]$current.venv_python) -PathType Leaf)) {
        $result.status = 'STALE'
        $result.detail = 'runtime/current.json venv_python is missing'
        return $result
    }
    $result.status = 'OK'
    return $result
}

function Add-Missing([string]$Item) {
    if ($Item -and -not $script:Missing.Contains($Item)) { [void]$script:Missing.Add($Item) }
}

function Invoke-NodeScript([string]$File, [object]$Arguments) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $lines = @()
    try {
        $lines = @(& $File @Arguments 2>&1 | ForEach-Object { [string]$_ })
        $code = $LASTEXITCODE
    } catch {
        $lines += [string]$_.Exception.Message
        $code = 1
    } finally {
        $ErrorActionPreference = $old
    }
    foreach ($line in $lines) { Write-BootstrapLog ('[child] ' + $line) }
    return @{ code = $code; output = ($lines -join [Environment]::NewLine) }
}

function Resolve-ContextIdentity {
    if (-not $script:ResolvedWorkspaceId -and $env:ARK_WORKSPACE_ID) { $script:ResolvedWorkspaceId = $env:ARK_WORKSPACE_ID }
    if (-not $script:ResolvedAgentId -and $env:ARK_AGENT_ID) { $script:ResolvedAgentId = $env:ARK_AGENT_ID }
    if (-not $script:ResolvedAgentName -and $env:ARK_AGENT_NAME) { $script:ResolvedAgentName = $env:ARK_AGENT_NAME }
    $cursor = (Get-Location).Path
    while ($cursor) {
        $parent = Split-Path -Parent $cursor
        foreach ($candidate in @(
            (Join-Path $cursor '.multica\daemon_task_context.json'),
            (Join-Path $cursor '.managed_env.json'),
            $(if ($parent) { Join-Path $parent '.managed_env.json' } else { '' })
        )) {
            if (-not $candidate -or -not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
            try {
                $data = Get-Content -LiteralPath $candidate -Raw -Encoding UTF8 | ConvertFrom-Json
                if (-not $script:ResolvedWorkspaceId -and $data.workspace_id) { $script:ResolvedWorkspaceId = [string]$data.workspace_id }
                if (-not $script:ResolvedAgentId -and $data.agent_id) { $script:ResolvedAgentId = [string]$data.agent_id }
                if (-not $script:ResolvedAgentName -and $data.agent_name) { $script:ResolvedAgentName = [string]$data.agent_name }
            } catch { }
        }
        if (-not $parent -or $parent -eq $cursor) { break }
        $cursor = $parent
    }
}

function Write-BootstrapReceipt {
    $receipt = [ordered]@{
        schema = $script:Schema
        status = $script:FinalStatus
        mode = $(if ($Apply) { 'APPLY' } else { 'CHECK' })
        node = $Node
        started_at = $script:StartedAt
        finished_at = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
        index_url = $IndexUrl
        index = $(if ($script:Index) { [ordered]@{ version = [string]$script:Index.version; commit = [string]$script:Index.git.commit; schema = [string]$script:Index.schema } } else { $null })
        workspace = [ordered]@{ root = $script:WorkspaceRoot; source = $script:WorkspaceSource }
        steps = @($script:Steps)
        missing = @($script:Missing)
        tools = @($script:ToolStates)
        repos = @($script:RepoStates)
        self = $script:SelfState
        runtime_lock = $script:RuntimeLock
        runtime = $script:RuntimeResult
        agent_ensure = $script:AgentResult
        tools_manifest = $(if ($script:ToolsManifest) { [string]$script:ToolsManifest.schema } else { $null })
        log = $script:LogPath
        blockers = @($script:Blockers)
        ok = ($script:FinalStatus -ne 'BLOCKED')
    }
    if ($Apply -and $script:WorkspaceRoot) {
        $path = Join-Path $script:WorkspaceRoot 'bootstrap-receipt.json'
        try {
            $receipt | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $path -Encoding UTF8
            $receipt['receipt_path'] = $path
        } catch { }
    }
    Write-Output ($receipt | ConvertTo-Json -Depth 10 -Compress)
}

function Stop-Bootstrap([string]$Code, [string]$Detail, [string]$Stage = 'bootstrap') {
    Add-Blocker $Code $Detail $Stage
    $script:FinalStatus = 'BLOCKED'
    Write-BootstrapReceipt
    exit 2
}

try {
    $resolved = Get-WorkspaceRoot
    $script:WorkspaceRoot = $resolved.root
    $script:WorkspaceSource = $resolved.source
    Assert-WorkspacePolicy $script:WorkspaceRoot
    if ($Apply) {
        foreach ($dir in @('', 'tools', 'repos', 'tasks', 'logs', 'runtime', 'requirements', 'sync')) {
            $target = if ($dir) { Join-Path $script:WorkspaceRoot $dir } else { $script:WorkspaceRoot }
            New-Item -ItemType Directory -Force -Path $target | Out-Null
        }
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $script:LogPath = Join-Path (Join-Path $script:WorkspaceRoot 'logs') ('bootstrap-' + $stamp + '.log')
        New-Item -ItemType File -Force -Path $script:LogPath | Out-Null
    }
    Add-Step 'workspace' 'OK' ('{0} ({1})' -f $script:WorkspaceRoot, $script:WorkspaceSource)

    try { $script:Index = Invoke-Json $IndexUrl } catch {
        Stop-Bootstrap 'BLOCKED_OSS_UNAVAILABLE' ('index unreadable: ' + $_.Exception.Message) 'index'
    }
    if ([string]$script:Index.schema -ne 'ark.noahsark-index.v2') {
        Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' ('index schema invalid: ' + [string]$script:Index.schema) 'index'
    }
    if (-not [string]$script:Index.version) {
        Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' 'index.version is missing' 'index'
    }
    $toolsSpec = $script:Index.tools_manifest
    if (-not $toolsSpec -or [string]$toolsSpec.schema -ne 'ark.tools.v1' -or -not [string]$toolsSpec.uri) {
        Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' (
            'index.tools_manifest is missing or incomplete; publish a 2.9.43+ index before using OSS-first onboarding'
        ) 'index'
    }
    $nodeSpec = $script:Index.node_bootstrap
    if (-not $nodeSpec -or [string]$nodeSpec.schema -ne 'ark.node-bootstrap.v1' -or -not [string]$nodeSpec.windows.uri) {
        Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' (
            'index.node_bootstrap.windows is missing or incomplete; do not fall back to the legacy self-onboard package'
        ) 'index'
    }
    Add-Step 'index' 'OK' ('version={0} commit={1}' -f [string]$script:Index.version, [string]$script:Index.git.commit)

    $toolsUrl = $ToolsManifestUrl
    if (-not $toolsUrl) { $toolsUrl = [string]$toolsSpec.uri }
    try { $script:ToolsManifest = Invoke-Json $toolsUrl } catch {
        Stop-Bootstrap 'BLOCKED_OSS_UNAVAILABLE' ('tools manifest unreadable: ' + $_.Exception.Message) 'tools'
    }
    if ([string]$script:ToolsManifest.schema -ne 'ark.tools.v1' -and [string]$script:ToolsManifest.schema -ne 'ark.tools-manifest.v1') {
        Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' ('tools manifest schema invalid: ' + [string]$script:ToolsManifest.schema) 'tools'
    }
    if (-not [string]$script:ToolsManifest.version -or [string]$script:ToolsManifest.version -ne [string]$script:Index.version) {
        Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' (
            'tools manifest version does not match index version: index=' + [string]$script:Index.version + ' tools=' + [string]$script:ToolsManifest.version
        ) 'tools'
    }
    $toolsBase = $toolsUrl.Substring(0, $toolsUrl.LastIndexOf('/'))
    $indexBase = $IndexUrl.Substring(0, $IndexUrl.LastIndexOf('/'))
    $syncEntry = Get-ToolEntry $script:ToolsManifest 'ark-sync-v1.ps1'
    if (-not $syncEntry) {
        Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' 'tools manifest does not contain ark-sync-v1.ps1' 'tools'
    }
    $syncUrl = Resolve-ToolUrl $syncEntry $toolsBase $indexBase
    $syncBytes = [long]($syncEntry.bytes)
    $syncSha = ([string]$syncEntry.sha256).ToLowerInvariant()
    if (-not $syncUrl -or $syncBytes -le 0 -or $syncSha -notmatch '^[0-9a-f]{64}$') {
        Stop-Bootstrap 'BLOCKED_OSS_METADATA_INCOMPLETE' 'ark-sync-v1.ps1 entry lacks url/bytes/sha256' 'tools'
    }
    Add-Step 'tools-manifest' 'OK' ('{0}; ark-sync bytes={1} sha256={2}' -f $toolsUrl, $syncBytes, $syncSha.Substring(0, 12))

    $selfState = Get-SelfState $script:ToolsManifest
    $script:SelfState = $selfState
    Add-Step 'bootstrap-self' $selfState.status ([string]$selfState.path)
    Assert-BootstrapSelfState $selfState

    if (-not $Apply) {
        foreach ($toolName in @('ark-bootstrap.ps1', 'ark-sync-v1.ps1', 'agent-sync-bootstrap.py')) {
            $toolState = Get-ToolState $toolName $script:ToolsManifest $script:WorkspaceRoot
            [void]$script:ToolStates.Add($toolState)
            Add-Step ('tool:' + $toolName) $toolState.status ([string]$toolState.path)
            if ($toolState.status -ne 'OK') { Add-Missing ('tools/' + $toolName + ':' + $toolState.status) }
        }

        $pins = Get-RepoPins $script:Index
        foreach ($name in @('ark-node', 'lstest', 'burner', 'usb-tree')) {
            $pin = [string]$pins[$name]
            if (-not $pin) {
                Add-Blocker 'BLOCKED_REPO_UNPINNED' ('index has no pin for ' + $name) 'repos'
                continue
            }
            $state = Get-RepoState $name $pin $script:WorkspaceRoot
            [void]$script:RepoStates.Add($state)
            Add-Step ('repo:' + $name) $state.status ('pin={0} actual={1}' -f $pin, [string]$state.actual)
            if ($state.status -ne 'OK') { Add-Missing ('repos/' + $name + ':' + $state.status) }
        }

        $runtimeState = Get-RuntimeState $script:WorkspaceRoot
        $script:RuntimeLock = $runtimeState.lock
        if ($runtimeState.status -eq 'BLOCKED') {
            Add-Blocker ([string]$runtimeState.lock.code) ([string]$runtimeState.lock.detail) 'runtime'
        } elseif ($runtimeState.status -eq 'OK') {
            Add-Step 'runtime-current' 'OK' ([string]$runtimeState.runtime_version)
            $arkPython = Join-Path (Join-Path (Join-Path $script:WorkspaceRoot 'repos') 'ark-node') 'bin\ark-python.ps1'
            if (Test-Path -LiteralPath $arkPython -PathType Leaf) {
                $probe = Invoke-NodeScript $arkPython @('--check')
                $probeJson = $null
                try { $probeJson = ($probe.output.Trim() | ConvertFrom-Json) } catch { }
                if ($probe.code -ne 0 -or -not $probeJson -or $probeJson.ok -ne $true -or [string]$probeJson.import_checks -ne 'OK' -or [string]$probeJson.pip_check -ne 'OK') {
                    Add-Blocker 'BLOCKED_RUNTIME_UNAVAILABLE' 'ark-python --check did not return ok/import_checks=OK/pip_check=OK' 'runtime'
                } else {
                    $script:RuntimeResult = @{
                        status = 'PASS'
                        runtime_version = [string]$probeJson.runtime_version
                        python_version = [string]$probeJson.python_version
                        venv = [string]$probeJson.venv
                        lock_sha256 = [string]$probeJson.lock_sha256
                        requirements_sha256 = [string]$probeJson.requirements_sha256
                    }
                    Add-Step 'runtime-check' 'PASS' ([string]$probeJson.runtime_version)
                }
            } else {
                Add-Missing 'repos/ark-node/bin/ark-python.ps1:MISSING'
            }
        } else {
            Add-Step 'runtime-current' $runtimeState.status ([string]$runtimeState.detail)
            Add-Missing ('runtime:' + $runtimeState.status)
        }

        if ($script:Blockers.Count -gt 0) {
            $script:FinalStatus = 'BLOCKED'
            Write-BootstrapReceipt
            exit 2
        }
        $script:FinalStatus = 'PREVIEW'
        Write-BootstrapReceipt
        exit 0
    }

    $syncPath = Join-Path (Join-Path $script:WorkspaceRoot 'tools') 'ark-sync-v1.ps1'
    $saved = Save-VerifiedFile $syncUrl $syncPath $syncBytes $syncSha 'ark-sync-v1.ps1'
    if (-not $saved.ok) { Stop-Bootstrap $saved.code $saved.detail 'tools' }
    Add-Step 'ark-sync' 'INSTALLED' $syncPath

    $env:ARK_WORKSPACE_ROOT = $script:WorkspaceRoot
    $check1 = Invoke-NodeScript $syncPath @{ Root = $script:WorkspaceRoot; Check = $true; Pointer = $SyncPointer }
    if ($check1.code -ne 0 -and $check1.code -ne 2) {
        Stop-Bootstrap 'BLOCKED_WORKSPACE_SYNC' ('ark-sync -Check failed with exit ' + $check1.code + ': ' + $check1.output) 'sync'
    }
    $synced = Invoke-NodeScript $syncPath @{ Root = $script:WorkspaceRoot; Sync = $true; Force = $true; Pointer = $SyncPointer }
    if ($synced.code -ne 0) {
        Stop-Bootstrap 'BLOCKED_WORKSPACE_SYNC' ('ark-sync -Sync failed with exit ' + $synced.code + ': ' + $synced.output) 'sync'
    }
    $check2 = Invoke-NodeScript $syncPath @{ Root = $script:WorkspaceRoot; Check = $true; Pointer = $SyncPointer }
    if ($check2.code -ne 0) {
        Stop-Bootstrap 'BLOCKED_WORKSPACE_SYNC' ('ark-sync post-check failed with exit ' + $check2.code + ': ' + $check2.output) 'sync'
    }
    Add-Step 'sync' 'OK' 'repos/tools/runtime-locks installed from OSS'

    $bootstrapTool = Get-ToolState 'ark-bootstrap.ps1' $script:ToolsManifest $script:WorkspaceRoot
    if ($bootstrapTool.status -ne 'OK' -and -not $AllowDevBootstrap) {
        Stop-Bootstrap 'BLOCKED_BOOTSTRAP_UNPUBLISHED' (
            'OSS sync did not install a verified ark-bootstrap.ps1: ' + [string]$bootstrapTool.status
        ) 'tools'
    }

    $pins = Get-RepoPins $script:Index
    foreach ($name in @('ark-node', 'lstest', 'burner', 'usb-tree')) {
        $pin = [string]$pins[$name]
        if (-not $pin) {
            Add-Blocker 'BLOCKED_REPO_UNPINNED' ('index has no pin for ' + $name) 'repos'
            continue
        }
        $state = Get-RepoState $name $pin $script:WorkspaceRoot
        [void]$script:RepoStates.Add($state)
        Add-Step ('repo:' + $name) $state.status ('pin={0} actual={1}' -f $pin, [string]$state.actual)
        if ($state.status -ne 'OK') {
            Add-Blocker 'BLOCKED_STALE_REPO' ('{0} pin={1} actual={2}' -f $name, $pin, [string]$state.actual) 'repos'
        }
    }
    if ($script:Blockers.Count -gt 0) {
        $script:FinalStatus = 'BLOCKED'
        Write-BootstrapReceipt
        exit 2
    }

    if ($SkipRuntime) {
        $script:RuntimeResult = @{ status = 'SKIPPED_BY_FLAG' }
        Add-Step 'runtime' 'SKIPPED_BY_FLAG' ''
    } else {
        $runtimeBootstrap = Join-Path (Join-Path (Join-Path $script:WorkspaceRoot 'repos') 'ark-node') 'bin\ark-runtime-bootstrap.ps1'
        if (-not (Test-Path -LiteralPath $runtimeBootstrap -PathType Leaf)) {
            Stop-Bootstrap 'BLOCKED_RUNTIME_UNAVAILABLE' ('runtime bootstrap missing: ' + $runtimeBootstrap) 'runtime'
        }
        $resolvedLock = Resolve-RuntimeLock $script:WorkspaceRoot
        $script:RuntimeLock = $resolvedLock
        if ($resolvedLock.status -ne 'OK') {
            Stop-Bootstrap ([string]$resolvedLock.code) ([string]$resolvedLock.detail) 'runtime'
        }
        $runtimeRoot = Join-Path $script:WorkspaceRoot 'runtime'
        $env:ARK_RUNTIME_ROOT = $runtimeRoot
        $boot = Invoke-NodeScript $runtimeBootstrap @{
            Lock = [string]$resolvedLock.lock_path
            RuntimeRoot = $runtimeRoot
            Requirements = [string]$resolvedLock.requirements_path
            Timeout = [double]$Timeout
        }
        if ($boot.code -ne 0) {
            $script:RuntimeResult = @{ status = 'BLOCKED'; exit_code = $boot.code }
            Stop-Bootstrap 'BLOCKED_RUNTIME_UNAVAILABLE' ('runtime bootstrap failed with exit ' + $boot.code) 'runtime'
        }
        $arkPython = Join-Path (Join-Path (Join-Path $script:WorkspaceRoot 'repos') 'ark-node') 'bin\ark-python.ps1'
        if (-not (Test-Path -LiteralPath $arkPython -PathType Leaf)) {
            Stop-Bootstrap 'BLOCKED_RUNTIME_UNAVAILABLE' ('ark-python missing: ' + $arkPython) 'runtime'
        }
        $probe = Invoke-NodeScript $arkPython @('--check')
        $probeJson = $null
        try { $probeJson = ($probe.output.Trim() | ConvertFrom-Json) } catch { }
        if ($probe.code -ne 0 -or -not $probeJson -or $probeJson.ok -ne $true -or [string]$probeJson.import_checks -ne 'OK' -or [string]$probeJson.pip_check -ne 'OK') {
            $script:RuntimeResult = @{ status = 'BLOCKED'; exit_code = $probe.code; output = $probe.output }
            Stop-Bootstrap 'BLOCKED_RUNTIME_UNAVAILABLE' 'ark-python --check did not return ok/import_checks=OK/pip_check=OK' 'runtime'
        }
        $runtimeCheckPath = Join-Path (Join-Path $script:WorkspaceRoot 'runtime') 'bootstrap-runtime-check.json'
        [IO.File]::WriteAllText($runtimeCheckPath, $probe.output.Trim(), (New-Object Text.UTF8Encoding($false)))
        $script:RuntimeResult = @{
            status = 'PASS'
            runtime_version = [string]$probeJson.runtime_version
            python_version = [string]$probeJson.python_version
            venv = [string]$probeJson.venv
            lock_sha256 = [string]$probeJson.lock_sha256
            requirements_sha256 = [string]$probeJson.requirements_sha256
            import_checks = [string]$probeJson.import_checks
            pip_check = [string]$probeJson.pip_check
            source = [string]$probeJson.source
            check_receipt = $runtimeCheckPath
        }
        Add-Step 'runtime' 'PASS' ([string]$probeJson.runtime_version)
    }

    if ($SkipAgentEnsure) {
        $script:AgentResult = @{ status = 'SKIPPED_BY_FLAG' }
        Add-Step 'agent-ensure' 'SKIPPED_BY_FLAG' ''
    } else {
        $script:ResolvedWorkspaceId = $WorkspaceId
        $script:ResolvedAgentId = $AgentId
        $script:ResolvedAgentName = $AgentName
        Resolve-ContextIdentity
        if (-not $script:ResolvedWorkspaceId -or (-not $script:ResolvedAgentId -and -not $script:ResolvedAgentName)) {
            Stop-Bootstrap 'BLOCKED_CONTEXT_MISSING' 'agent ensure requires workspace_id and agent_id/agent_name; use -NodeOnly for a local-only bootstrap' 'agent'
        }
        $multica = $MulticaBin
        if ($multica -match '[\\/]') {
            if (-not (Test-Path -LiteralPath $multica -PathType Leaf)) {
                Stop-Bootstrap 'BLOCKED_AGENT_ENSURE' ('multica binary missing: ' + $multica) 'agent'
            }
        } elseif (-not (Get-Command $multica -ErrorAction SilentlyContinue)) {
            Stop-Bootstrap 'BLOCKED_AGENT_ENSURE' ('multica binary not found in PATH: ' + $multica) 'agent'
        }
        $arkPython = Join-Path (Join-Path (Join-Path $script:WorkspaceRoot 'repos') 'ark-node') 'bin\ark-python.ps1'
        $agentArgs = @(
            '-m', 'ark_node', 'agent', 'ensure',
            '--context', 'platform',
            '--workspace-id', $script:ResolvedWorkspaceId,
            '--index-uri', $IndexUrl,
            '--repos-root', (Join-Path $script:WorkspaceRoot 'repos'),
            '--multica-bin', $multica,
            '--timeout', [string]$Timeout,
            '--apply'
        )
        if ($script:ResolvedAgentId) { $agentArgs += @('--agent-id', $script:ResolvedAgentId) }
        else { $agentArgs += @('--agent-name', $script:ResolvedAgentName) }
        if ($Role) { $agentArgs += @('--role', $Role) }
        if ($Node) { $agentArgs += @('--node', $Node) }
        if ($Runtime) { $agentArgs += @('--runtime', $Runtime) }
        if ($StorageUrl) { $agentArgs += @('--storage-url', $StorageUrl) }
        if ($KnowledgeUrl) { $agentArgs += @('--knowledge-url', $KnowledgeUrl) }
        if ($CreateAgent) { $agentArgs += @('--create') }
        if ($script:RuntimeResult.status -eq 'PASS' -and $script:RuntimeResult.check_receipt) {
            $agentArgs += @('--runtime-check-receipt', [string]$script:RuntimeResult.check_receipt)
        }
        $ensured = Invoke-NodeScript $arkPython $agentArgs
        $agentJson = $null
        try { $agentJson = ($ensured.output.Trim() | ConvertFrom-Json) } catch { }
        if ($ensured.code -ne 0 -or -not $agentJson -or [string]$agentJson.status -ne 'COMPLETE') {
            $code = 'BLOCKED_AGENT_ENSURE'
            if ($agentJson -and $agentJson.error -and $agentJson.error.code) { $code = [string]$agentJson.error.code }
            $script:AgentResult = @{ status = 'BLOCKED'; exit_code = $ensured.code; output = $ensured.output }
            Stop-Bootstrap $code 'agent ensure did not return COMPLETE' 'agent'
        }
        if ([string]$agentJson.repo_gate -eq 'NA-REPO-NOT-APPLICABLE' -or @($agentJson.blockers).Count -gt 0) {
            $script:AgentResult = @{ status = 'BLOCKED'; repo_gate = [string]$agentJson.repo_gate; blockers = @($agentJson.blockers) }
            Stop-Bootstrap 'BLOCKED_STALE_REPO' 'agent ensure completed without a valid repo gate' 'agent'
        }
        $script:AgentResult = @{
            status = 'COMPLETE'
            agent_id = [string]$agentJson.agent_id
            repo_gate = [string]$agentJson.repo_gate
            ruleset = [string]$agentJson.ruleset
            layer_version = [string]$agentJson.layer_version
        }
        Add-Step 'agent-ensure' 'COMPLETE' ([string]$agentJson.agent_id)
    }

    $script:FinalStatus = 'COMPLETE'
    Write-BootstrapReceipt
    exit 0
} catch {
    Add-Blocker 'BLOCKED_BOOTSTRAP' $_.Exception.Message 'bootstrap'
    $script:FinalStatus = 'BLOCKED'
    Write-BootstrapReceipt
    exit 2
}
