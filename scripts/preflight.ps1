#requires -Version 5.1
<#
.SYNOPSIS
    Phase 0 preflight gate for Job_applying_auto.

.DESCRIPTION
    Checks the local environment before Phase 1 starts: Docker + Compose, WSL2,
    Python 3.12+, Node, npm/npx, Git, uv, free disk space, the OpenCode host,
    and warns when the repository path contains whitespace.

    Exit codes: 0 = no failures (warnings allowed), 1 = at least one failure.

.PARAMETER RepoRoot
    Repository root to check. Defaults to the parent folder of this script.
    Pass it explicitly when invoking through a wrapper that hides the script path.

.PARAMETER MinFreeGB
    Preferred minimum free space on the repo drive. Fails below half of this.
#>
[CmdletBinding()]
param(
    [string]$RepoRoot = '',
    [int]$MinFreeGB = 20
)

Set-StrictMode -Version 2.0

# Resolve defaults here rather than in param(): Windows PowerShell 5.1 leaves
# $PSScriptRoot empty during parameter binding when the script is run with -File.
if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
    $scriptDir = $PSScriptRoot
    if ([string]::IsNullOrWhiteSpace($scriptDir)) {
        $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
    }
    $RepoRoot = Split-Path -Parent $scriptDir
}

$script:FailCount = 0
$script:WarnCount = 0
$results = New-Object System.Collections.ArrayList

function Add-CheckResult {
    param(
        [Parameter(Mandatory = $true)][ValidateSet('PASS', 'WARN', 'FAIL', 'INFO')][string]$Level,
        [Parameter(Mandatory = $true)][string]$Check,
        [Parameter(Mandatory = $true)][string]$Detail
    )
    switch ($Level) {
        'WARN' { $script:WarnCount++ }
        'FAIL' { $script:FailCount++ }
    }
    [void]$results.Add([pscustomobject]@{ Level = $Level; Check = $Check; Detail = $Detail })
}

function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @()
    )
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $output = ''
    $code = 1
    try {
        $output = (& $FilePath @Arguments 2>&1 | Out-String)
        $code = $LASTEXITCODE
        if ($null -eq $code) { $code = 0 }
    }
    catch {
        $output = $_.Exception.Message
        $code = 1
    }
    finally {
        $ErrorActionPreference = $previous
    }
    $text = ($output -replace "`0", '').Trim()
    return [pscustomobject]@{ Output = $text; ExitCode = [int]$code }
}

function Get-FirstLine {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return '' }
    return (($Text -split "`r?`n")[0]).Trim()
}

function ConvertTo-PythonVersion {
    param([string]$Text)
    if ($Text -match 'Python (\d+)\.(\d+)(?:\.(\d+))?') {
        $major = $Matches[1]
        $minor = $Matches[2]
        $patch = '0'
        if ($Matches.ContainsKey(3) -and $Matches[3]) { $patch = [string]$Matches[3] }
        return [version]("{0}.{1}.{2}" -f $major, $minor, $patch)
    }
    return $null
}

# --- Repository path ---------------------------------------------------------

$resolvedRoot = $RepoRoot
if (Test-Path -LiteralPath $RepoRoot) {
    $resolvedRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
}
if ($resolvedRoot -match '\s') {
    Add-CheckResult 'WARN' 'Repo path' "Contains whitespace: '$resolvedRoot'. Quote every path in commands and scripts; some Docker, volume, and tooling setups misbehave with spaces."
}
else {
    Add-CheckResult 'PASS' 'Repo path' "$resolvedRoot (no whitespace)"
}

# --- Docker / Docker Compose -------------------------------------------------

$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker) {
    Add-CheckResult 'FAIL' 'Docker' 'CLI not found on PATH. Install Docker Desktop with the WSL2 backend (or run on a Linux VPS) before Phase 1.'
    Add-CheckResult 'INFO' 'Docker Compose' 'Not checked because Docker is not installed.'
}
else {
    $dockerRun = Invoke-Native -FilePath $docker.Source -Arguments @('--version')
    if ($dockerRun.ExitCode -eq 0 -and $dockerRun.Output -match 'Docker version') {
        Add-CheckResult 'PASS' 'Docker' (Get-FirstLine $dockerRun.Output)
        $info = Invoke-Native -FilePath $docker.Source -Arguments @('info')
        if ($info.ExitCode -ne 0) {
            Add-CheckResult 'WARN' 'Docker daemon' 'CLI is installed but the daemon is not answering. Start Docker Desktop (or the docker service).'
        }
        else {
            Add-CheckResult 'PASS' 'Docker daemon' 'responding'
        }
    }
    else {
        Add-CheckResult 'FAIL' 'Docker' ("'docker --version' failed: " + (Get-FirstLine $dockerRun.Output))
    }

    $composeRun = Invoke-Native -FilePath $docker.Source -Arguments @('compose', 'version')
    if ($composeRun.ExitCode -eq 0 -and $composeRun.Output -match 'Docker Compose') {
        Add-CheckResult 'PASS' 'Docker Compose' (Get-FirstLine $composeRun.Output)
    }
    else {
        Add-CheckResult 'FAIL' 'Docker Compose' "The 'docker compose' plugin is not available. Install or repair Docker Desktop."
    }
}

# --- WSL2 (Windows only) -----------------------------------------------------

if ($env:OS -eq 'Windows_NT') {
    $wsl = Get-Command wsl.exe -ErrorAction SilentlyContinue
    if (-not $wsl) {
        Add-CheckResult 'WARN' 'WSL2' 'wsl.exe not found. Docker Desktop on Windows needs WSL2 (or use another backend / a Linux host).'
    }
    else {
        $wslRun = Invoke-Native -FilePath $wsl.Source -Arguments @('--status')
        if ($wslRun.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($wslRun.Output)) {
            Add-CheckResult 'WARN' 'WSL2' ("Not installed or no distro configured ('wsl --status' exit {0}). Install with 'wsl --install' or use a Linux host." -f $wslRun.ExitCode)
        }
        else {
            Add-CheckResult 'PASS' 'WSL2' (Get-FirstLine $wslRun.Output)
        }
    }
}

# --- Python 3.12+ ------------------------------------------------------------

$pythonCandidates = New-Object System.Collections.ArrayList
foreach ($name in @('python', 'python3')) {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if (-not $cmd) { continue }
    if ($cmd.Source -match '\\WindowsApps\\') {
        Add-CheckResult 'INFO' 'Python alias' "$name resolves to the Microsoft Store stub ($($cmd.Source)); ignored. This is not a real Python."
        continue
    }
    $run = Invoke-Native -FilePath $cmd.Source -Arguments @('--version')
    [void]$pythonCandidates.Add([pscustomobject]@{ Label = $name; Source = $cmd.Source; Output = $run.Output })
}

$pyLauncher = Get-Command py -ErrorAction SilentlyContinue
if ($pyLauncher) {
    $run = Invoke-Native -FilePath $pyLauncher.Source -Arguments @('-3', '--version')
    if ($run.ExitCode -eq 0) {
        [void]$pythonCandidates.Add([pscustomobject]@{ Label = 'py -3'; Source = $pyLauncher.Source; Output = $run.Output })
    }
}

$bestPython = $null
$bestVersion = $null
foreach ($candidate in $pythonCandidates) {
    $ver = ConvertTo-PythonVersion -Text $candidate.Output
    if ($null -ne $ver -and ($null -eq $bestVersion -or $ver -gt $bestVersion)) {
        $bestVersion = $ver
        $bestPython = $candidate
    }
}

$uv = Get-Command uv -ErrorAction SilentlyContinue
$uvVersion = ''
$uvPython = ''
if ($uv) {
    $uvRun = Invoke-Native -FilePath $uv.Source -Arguments @('--version')
    $uvVersion = Get-FirstLine $uvRun.Output
    $uvPyRun = Invoke-Native -FilePath $uv.Source -Arguments @('python', 'find', '3.12')
    if ($uvPyRun.ExitCode -eq 0 -and $uvPyRun.Output) {
        $uvPython = Get-FirstLine $uvPyRun.Output
    }
}

$pythonPassed = $false
if ($null -ne $bestVersion -and $bestVersion -ge [version]'3.12.0') {
    $pythonPassed = $true
    Add-CheckResult 'PASS' 'Python' ("{0} via {1} ({2})" -f $bestPython.Output, $bestPython.Label, $bestPython.Source)
}
elseif ($uvPython) {
    $pythonPassed = $true
    Add-CheckResult 'PASS' 'Python' ("3.12 available through uv: {0}" -f $uvPython)
}
elseif ($null -ne $bestVersion) {
    Add-CheckResult 'FAIL' 'Python' ("Found Python {0} via {1}; need 3.12 or newer." -f $bestVersion, $bestPython.Label)
}
else {
    Add-CheckResult 'FAIL' 'Python' "No real Python 3.12+ found. Install it (winget install -e --id Python.Python.3.12) or run 'uv python install 3.12'."
}

if ($uv) {
    Add-CheckResult 'PASS' 'uv' $uvVersion
    if (-not $pythonPassed) {
        Add-CheckResult 'INFO' 'uv Python' "No uv-managed Python 3.12 installed yet. Run 'uv python install 3.12' to satisfy the Python gate without an installer."
    }
}
else {
    Add-CheckResult 'INFO' 'uv' 'Not installed (optional: can provide Python 3.12 without a system installer).'
}

# --- Node / npm / npx --------------------------------------------------------

$node = Get-Command node -ErrorAction SilentlyContinue
if (-not $node) {
    Add-CheckResult 'FAIL' 'Node.js' 'Not on PATH. Next.js needs Node 20 or newer.'
}
else {
    $run = Invoke-Native -FilePath $node.Source -Arguments @('--version')
    if ($run.Output -match '^v(\d+)\.') {
        $major = [int]$Matches[1]
        if ($major -ge 20) {
            Add-CheckResult 'PASS' 'Node.js' ("{0} ({1})" -f (Get-FirstLine $run.Output), $node.Source)
        }
        else {
            Add-CheckResult 'FAIL' 'Node.js' ("{0} is older than 20." -f (Get-FirstLine $run.Output))
        }
    }
    else {
        Add-CheckResult 'FAIL' 'Node.js' ("Could not read version from 'node --version': {0}" -f (Get-FirstLine $run.Output))
    }
}

foreach ($name in @('npm', 'npx')) {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if (-not $cmd) {
        if ($name -eq 'npm') { Add-CheckResult 'FAIL' $name 'Not on PATH (needed for the dashboard and skills CLI).' }
        else { Add-CheckResult 'WARN' $name 'Not on PATH (needed for the skills.sh CLI and Playwright tooling).' }
        continue
    }
    $run = Invoke-Native -FilePath $cmd.Source -Arguments @('--version')
    if ($run.ExitCode -eq 0 -and (Get-FirstLine $run.Output) -match '^\d+\.\d+') {
        Add-CheckResult 'PASS' $name (Get-FirstLine $run.Output)
    }
    else {
        Add-CheckResult 'WARN' $name ("Could not read version: {0}" -f (Get-FirstLine $run.Output))
    }
}

# --- Git ---------------------------------------------------------------------

$git = Get-Command git -ErrorAction SilentlyContinue
if (-not $git) {
    Add-CheckResult 'FAIL' 'Git' 'Not on PATH.'
}
else {
    $run = Invoke-Native -FilePath $git.Source -Arguments @('--version')
    Add-CheckResult 'PASS' 'Git' (Get-FirstLine $run.Output)
}

# --- OpenCode host -----------------------------------------------------------

$opencode = Get-Command opencode -ErrorAction SilentlyContinue
$ocProcesses = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -like 'opencode*' } | Select-Object -ExpandProperty ProcessName -Unique)
if ($opencode) {
    $run = Invoke-Native -FilePath $opencode.Source -Arguments @('--version')
    Add-CheckResult 'PASS' 'OpenCode' ("CLI on PATH: {0}" -f (Get-FirstLine $run.Output))
}
elseif ($ocProcesses.Count -gt 0) {
    Add-CheckResult 'PASS' 'OpenCode' ("Host running ({0}); CLI is not on PATH but not required for this gate." -f ($ocProcesses -join ', '))
}
else {
    Add-CheckResult 'WARN' 'OpenCode' 'No opencode CLI on PATH and no running OpenCode process found.'
}

# --- Disk space --------------------------------------------------------------

$qualifier = Split-Path -Qualifier $resolvedRoot
if ($qualifier -match '^[A-Za-z]:$') {
    $driveLetter = $qualifier.Substring(0, 1)
    $drive = Get-PSDrive -Name $driveLetter -ErrorAction SilentlyContinue
    if ($null -eq $drive -or $null -eq $drive.Free) {
        Add-CheckResult 'WARN' 'Disk space' "Could not read free space for drive $qualifier."
    }
    else {
        $freeGB = [math]::Round($drive.Free / 1GB, 1)
        if ($freeGB -lt ($MinFreeGB / 2)) {
            Add-CheckResult 'FAIL' 'Disk space' ("{0:N1} GB free on {1}; need at least {2} GB." -f $freeGB, $qualifier, ($MinFreeGB / 2))
        }
        elseif ($freeGB -lt $MinFreeGB) {
            Add-CheckResult 'WARN' 'Disk space' ("{0:N1} GB free on {1}; below the preferred {2} GB." -f $freeGB, $qualifier, $MinFreeGB)
        }
        else {
            Add-CheckResult 'PASS' 'Disk space' ("{0:N1} GB free on {1} (preferred minimum {2} GB)" -f $freeGB, $qualifier, $MinFreeGB)
        }
    }
}
else {
    Add-CheckResult 'INFO' 'Disk space' "Skipped: '$resolvedRoot' is not on a drive-letter path."
}

# --- Report ------------------------------------------------------------------

Write-Host ''
Write-Host 'Job_applying_auto - Phase 0 preflight gate' -ForegroundColor Cyan
Write-Host ("Repository: {0}" -f $resolvedRoot)
Write-Host ("Time (UTC): {0}" -f [DateTime]::UtcNow.ToString('yyyy-MM-dd HH:mm:ss'))
Write-Host ''
foreach ($r in $results) {
    switch ($r.Level) {
        'PASS' { $color = 'Green' }
        'WARN' { $color = 'Yellow' }
        'FAIL' { $color = 'Red' }
        default { $color = 'Gray' }
    }
    Write-Host ("[{0,-4}] {1,-16} {2}" -f $r.Level, $r.Check, $r.Detail) -ForegroundColor $color
}
Write-Host ''
if ($script:FailCount -gt 0) {
    Write-Host ("Preflight FAILED: {0} failure(s), {1} warning(s). Phase 1 gate is NOT passed." -f $script:FailCount, $script:WarnCount) -ForegroundColor Red
    exit 1
}
Write-Host ("Preflight PASSED with {0} warning(s). Phase 1 gate is open." -f $script:WarnCount) -ForegroundColor Green
exit 0
