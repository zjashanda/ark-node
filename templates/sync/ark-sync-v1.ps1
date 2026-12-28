param(
    [switch]$Install,
    [switch]$Check,
    [switch]$Sync,
    [switch]$Receipt,
    [switch]$Force,
    [switch]$Offline,
    [string]$Root = "",
    [string]$Pointer = ""
)

$ErrorActionPreference = "Stop"
$EngineVersion = "1"
$Schema = "ark.sync.receipt.v1"
$ExitOk = 0
$ExitPartial = 2
$ExitBlocked = 3
$ExitInvalid = 4
$ExitLocked = 5
$ExitDependency = 6

function Get-WorkspaceRoot {
    if ($Root) { return $Root }
    if ($env:ARK_WORKSPACE_ROOT) { return $env:ARK_WORKSPACE_ROOT }
    if (Test-Path -LiteralPath "D:\") {
        return "D:\zhsh\workspace"
    }
    return (Join-Path $env:USERPROFILE "workspace")
}

function Get-NodeName {
    if ($env:ARK_NODE_NAME) { return $env:ARK_NODE_NAME }
    if ($env:COMPUTERNAME) { return $env:COMPUTERNAME.ToLower() }
    return "unknown"
}

function Get-Kv([string]$Path, [string]$Key) {
    foreach ($line in Get-Content -LiteralPath $Path) {
        if ($line -match ("^\s*" + [regex]::Escape($Key) + "\s*=(.*)$")) {
            return $Matches[1].Trim()
        }
    }
    return ""
}

function Read-Plan([string]$Path) {
    $items = New-Object System.Collections.ArrayList
    $current = $null
    foreach ($raw in Get-Content -LiteralPath $Path) {
        $line = $raw.Trim()
        if (-not $line) { continue }
        if ($line -match '^\[(.+)\]$') {
            $current = @{ type = $Matches[1]; values = @{} }
            [void]$items.Add($current)
            continue
        }
        if ($line -notmatch '^([^=]+)=(.*)$') { continue }
        if ($null -ne $current) {
            $current.values[$Matches[1].Trim()] = $Matches[2].Trim()
        }
    }
    return ,$items
}

function Get-Sha256([string]$Path) {
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLower()
}

function Download-File([string]$Url, [string]$Dest) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Dest) | Out-Null
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        & $curl.Source -fsSL --retry 3 -o $Dest $Url
        if ($LASTEXITCODE -ne 0) { throw ("curl exit " + $LASTEXITCODE + " url=" + $Url) }
        return
    }
    Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $Dest
}

function Assert-Artifact([string]$Path, [string]$Sha, [string]$Bytes) {
    if (-not (Test-Path -LiteralPath $Path)) { throw "artifact missing" }
    $actualBytes = (Get-Item -LiteralPath $Path).Length
    if ($Bytes -and [int64]$Bytes -ne $actualBytes) { throw ("bytes mismatch " + $actualBytes) }
    $actualSha = Get-Sha256 $Path
    if ($Sha -and $actualSha -ne $Sha.ToLower()) { throw ("sha256 mismatch " + $actualSha) }
}

function Remove-ArtifactBeyond([string]$Root, [string]$Pattern, [int]$Keep, [switch]$ByName) {
    # Bounded retention: a node must never accumulate one full repo copy per
    # version. Newest N survive; older snapshots are deleted, not reported.
    # Snapshots are named <repo>-<stamp>-<seq>; sorting by name is stable even
    # when several syncs land inside the same second (directory mtimes tie).
    if (-not (Test-Path -LiteralPath $Root)) { return }
    $entries = @(Get-ChildItem -LiteralPath $Root -Force -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like $Pattern })
    if ($ByName) {
        $entries = @($entries | Sort-Object Name -Descending)
    } else {
        $entries = @($entries | Sort-Object LastWriteTime -Descending)
    }
    if ($entries.Count -le $Keep) { return }
    $entries | Select-Object -Skip $Keep | ForEach-Object {
        Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Write-Receipt([string]$Path, [string]$Status, [string]$PlanSha, [string]$PlanUrl, [string]$Node, [string]$Reason) {
    $lines = @(
        "schema=$Schema",
        "engine=ark-sync-v1",
        "engine_version=$EngineVersion",
        ("engine_sha256=" + (Get-Sha256 $PSCommandPath)),
        "status=$Status",
        "node=$Node",
        ("checked_at=" + (Get-Date).ToString("o")),
        "plan_sha256=$PlanSha",
        "plan_url=$PlanUrl",
        "reason=$Reason"
        "runtime=$runtimeVersion"
        "lock=$runtimeLock"
        "lock_path=$runtimeLockPath"
    )
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path) | Out-Null
    Set-Content -LiteralPath $Path -Value $lines -Encoding UTF8
}

# repos/last_sync.json is the single record of the last successful sync.
# Legacy engines wrote two incompatible shapes and then stopped updating it;
# keep exactly one owner (this engine) so readers never see a stale date.
function Write-LastSync([string]$PlanSha, [string]$Release, [hashtable]$Commits) {
    $lsFile = Join-Path $workspace "repos/last_sync.json"
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $lsFile) | Out-Null
    $obj = [ordered]@{
        schema = "ark.workspace-sync-state.v2"
        node = $node
        release = $Release
        plan_sha256 = $PlanSha
        checked_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        repos = [ordered]@{}
    }
    foreach ($k in ($Commits.Keys | Sort-Object)) { $obj.repos[$k] = [string]$Commits[$k] }
    $json = $obj | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText($lsFile, $json + "`n", (New-Object System.Text.UTF8Encoding($false)))
}

function Get-PlanCommits($PlanItems) {
    $map = @{}
    foreach ($entry in $PlanItems) {
        if ($entry.type -ne "repo") { continue }
        $name = $entry.values["name"]
        $commit = $entry.values["commit"]
        if ($name -and $commit) { $map[$name] = [string]$commit }
    }
    return $map
}

$workspace = Get-WorkspaceRoot
$node = Get-NodeName

function Read-JsonRuntimeVersion([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return "unknown" }
    try {
        $obj = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
        $value = [string]$obj.runtime_version
        if ($value) { return $value }
    } catch { }
    return "unknown"
}
$runtimeVersion = Read-JsonRuntimeVersion (Join-Path $workspace "runtime/current.json")
$runtimeLockPath = Join-Path $workspace 'runtime/runtime.lock.json'
if (-not (Test-Path -LiteralPath $runtimeLockPath -PathType Leaf)) {
    $runtimeLockPath = Join-Path $workspace 'runtime.lock.json'
}
$lockRuntimeVersion = Read-JsonRuntimeVersion $runtimeLockPath
if ($runtimeVersion -eq "unknown" -or $lockRuntimeVersion -eq "unknown") {
    $runtimeLock = "unknown"
} elseif ($runtimeVersion -eq $lockRuntimeVersion) {
    $runtimeLock = "match"
} else {
    $runtimeLock = "mismatch"
}
$pointerUrl = $Pointer
if (-not $pointerUrl) {
    $pointerUrl = $env:ARK_SYNC_POINTER
}
if (-not $pointerUrl) {
    $pointerUrl = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/sync/latest.txt"
}

New-Item -ItemType Directory -Force -Path $workspace | Out-Null
$syncDir = Join-Path $workspace "sync"
New-Item -ItemType Directory -Force -Path $syncDir | Out-Null
$receiptPath = Join-Path $workspace "sync-receipt.txt"

if ($Receipt) {
    if (Test-Path -LiteralPath $receiptPath) { Get-Content -LiteralPath $receiptPath }
    exit $ExitOk
}

$lockDir = Join-Path $syncDir ".lock"
try {
    New-Item -ItemType Directory -Path $lockDir -ErrorAction Stop | Out-Null
} catch {
    Write-Host "LOCKED: another sync is running"
    exit $ExitLocked
}
try {
    if ($Offline) {
        Write-Host "BLOCKED: offline mode cannot verify a remote plan"
        exit $ExitBlocked
    }
    $pointerFile = Join-Path $syncDir "pointer.txt"
    Download-File $pointerUrl $pointerFile
    $pointerSchema = Get-Kv $pointerFile "schema"
    if ($pointerSchema -ne "ark.sync.pointer.v1") {
        Write-Host "INVALID: pointer schema"
        exit $ExitInvalid
    }
    $planUrl = Get-Kv $pointerFile "plan_url"
    $planSha = Get-Kv $pointerFile "plan_sha256"
    $planBytes = Get-Kv $pointerFile "plan_bytes"
    $release = Get-Kv $pointerFile "release"
    if (-not $planUrl -or -not $planSha) {
        Write-Host "INVALID: pointer missing plan"
        exit $ExitInvalid
    }
    $planFile = Join-Path $syncDir "plan.txt"
    Download-File $planUrl $planFile
    Assert-Artifact $planFile $planSha $planBytes

    $marker = Join-Path $syncDir ".plan_sha256"
    $previous = ""
    if (Test-Path -LiteralPath $marker) {
        $previous = ([System.IO.File]::ReadAllText($marker)).Trim().TrimStart([char]0xFEFF)
    }
    $missingLocal = $false
    foreach ($candidate in (Read-Plan $planFile)) {
        if ($candidate.type -ne "repo") { continue }
        $rel = $candidate.values["dest"]
        $scope = $candidate.values["nodes"]
        if ($scope -and -not (($scope.Split(",") | ForEach-Object { $_.Trim().ToLower() }) -contains $node)) {
            continue
        }
        if ($rel -and -not (Test-Path -LiteralPath (Join-Path $workspace $rel))) {
            $missingLocal = $true
        }
    }
    if (-not $Force -and -not $missingLocal -and $previous -eq $planSha) {
        if ($Check) {
            Write-Host "UP_TO_DATE $release"
            exit $ExitOk
        }
        if ($Sync) {
            Write-Receipt $receiptPath "PASS" $planSha $planUrl $node "up-to-date"
            Write-LastSync $planSha $release (Get-PlanCommits (Read-Plan $planFile))
            Write-Host "PASS up-to-date"
            exit $ExitOk
        }
    }
    if ($Check) {
        Write-Host "UPDATE_AVAILABLE $release"
        exit $ExitPartial
    }
    if (-not $Sync -and -not $Install) {
        Write-Host "USAGE: --install | --check | --sync | --receipt"
        exit $ExitInvalid
    }

    $items = Read-Plan $planFile
    $stagingRoot = Join-Path $syncDir "staging"
    $lkgRoot = Join-Path $syncDir ".lkg"
    $cacheRoot = Join-Path $syncDir ".cache"
    New-Item -ItemType Directory -Force -Path $stagingRoot | Out-Null
    New-Item -ItemType Directory -Force -Path $lkgRoot | Out-Null
    New-Item -ItemType Directory -Force -Path $cacheRoot | Out-Null
    $receiptLines = New-Object System.Collections.ArrayList
    $commits = @{}
    $failures = 0
    $repoNames = New-Object System.Collections.ArrayList
    foreach ($item in $items) {
        $v = $item.values
        $name = $v["name"]
        if (-not $name) { continue }
        $nodes = $v["nodes"]
        if ($nodes -and -not (($nodes.Split(",") | ForEach-Object { $_.Trim().ToLower() }) -contains $node)) {
            continue
        }
        $dest = $v["dest"]
        $url = $v["url"]
        $sha = $v["sha256"]
        $bytes = $v["bytes"]
        $required = $v["required"]
        if (-not $required) { $required = "1" }
        try {
            $fromCache = $false
            $cacheFile = Join-Path $cacheRoot ($name + "-" + $sha + ".tar")
            $tmpFile = Join-Path $stagingRoot ($name + ".download")
            if ($item.type -eq "repo" -and $sha -and (Test-Path -LiteralPath $cacheFile)) {
                try {
                    Assert-Artifact $cacheFile $sha $bytes
                    $tmpFile = $cacheFile
                    $fromCache = $true
                } catch {
                    Remove-Item -LiteralPath $cacheFile -Force -ErrorAction SilentlyContinue
                }
            }
            if (-not $fromCache) {
                Download-File $url $tmpFile
                Assert-Artifact $tmpFile $sha $bytes
            }
            $destPath = Join-Path $workspace $dest
            if ($item.type -eq "repo") {
                if (-not $repoNames.Contains($name)) { [void]$repoNames.Add($name) }
                $stage = Join-Path $stagingRoot ($name + ".extract")
                if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
                New-Item -ItemType Directory -Force -Path $stage | Out-Null
                & tar.exe -xf $tmpFile -C $stage
                if ($LASTEXITCODE -ne 0) { throw ("tar exit " + $LASTEXITCODE) }
                New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destPath) | Out-Null
                if (Test-Path -LiteralPath $destPath) {
                    $stamp = (Get-Date).ToString("yyyyMMddHHmmss")
                    $seq = 0
                    do {
                        $lkg = Join-Path $lkgRoot ($name + "-" + $stamp + "-" + $seq.ToString("000"))
                        $seq += 1
                    } while (Test-Path -LiteralPath $lkg)
                    Move-Item -LiteralPath $destPath -Destination $lkg
                }
                Move-Item -LiteralPath $stage -Destination $destPath
                Set-Content -LiteralPath (Join-Path $destPath ".ark_version") -Value ($v["commit"] + " " + $release) -Encoding UTF8
                if ($v["commit"]) { $commits[$name] = [string]$v["commit"] }
                if (-not $fromCache) {
                    if ($sha) { Copy-Item -LiteralPath $tmpFile -Destination $cacheFile -Force -ErrorAction SilentlyContinue }
                    Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue
                }
            } else {
                New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destPath) | Out-Null
                if (Test-Path -LiteralPath $destPath) {
                    Copy-Item -LiteralPath $destPath -Destination ($destPath + ".bak") -Force
                }
                Move-Item -LiteralPath $tmpFile -Destination $destPath -Force
            }
            [void]$receiptLines.Add(($item.type + " " + $name + " PASS " + $sha))
        } catch {
            $failures += 1
            [void]$receiptLines.Add(($item.type + " " + $name + " FAIL " + $_.Exception.Message))
            if ($required -eq "1") {
                Write-Receipt $receiptPath "BLOCKED" $planSha $planUrl $node ("required failed: " + $name)
                Write-Host ("BLOCKED " + $name + ": " + $_.Exception.Message)
                exit $ExitBlocked
            }
        }
    }
    foreach ($repo in $repoNames) {
        Remove-ArtifactBeyond $lkgRoot ($repo + "-*") 1 -ByName
        Remove-ArtifactBeyond $cacheRoot ($repo + "-*") 3
    }
    Remove-ArtifactBeyond $stagingRoot "*.extract" 3
    # Write without a BOM: Get-Content -Raw .Trim() would keep U+FEFF and the
    # next --check would always report UPDATE_AVAILABLE.
    [System.IO.File]::WriteAllText($marker, $planSha, (New-Object System.Text.UTF8Encoding($false)))
    $status = "PASS"
    if ($failures -gt 0) { $status = "PARTIAL" }
    elseif ($runtimeLock -eq "mismatch") {
        $status = "PARTIAL"
        $receiptLines.Add("runtime-mismatch " + $runtimeVersion + " != " + $lockRuntimeVersion) | Out-Null
    }
    Write-Receipt $receiptPath $status $planSha $planUrl $node ("items=" + $receiptLines.Count)
    if ($failures -eq 0) { Write-LastSync $planSha $release $commits }
    Add-Content -LiteralPath $receiptPath -Value $receiptLines -Encoding UTF8
    Write-Host ($status + " " + $release + " runtime=" + $runtimeVersion + " lock=" + $runtimeLock)
    if ($failures -eq 0) { exit $ExitOk } else { exit $ExitPartial }
} finally {
    Remove-Item -LiteralPath $lockDir -Recurse -Force -ErrorAction SilentlyContinue
}
