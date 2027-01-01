param(
    [Parameter(Mandatory)][ValidateSet('launch', 'query', 'stop')][string]$Action,
    [Parameter(Mandatory)][string]$RequestPath,
    [ValidateSet('zh', 'en')][string]$Language = 'zh'
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'dev-tools-messages.ps1')
function Get-OwnedProcess($Identity) {
    try {
        $candidate = Get-Process -Id ([int]$Identity.pid) -ErrorAction Stop
        # Retain the process handle across the creation-time check and Kill().
        if ($Action -eq 'stop') { $null = $candidate.SafeHandle }
        if (-not $candidate.HasExited -and $candidate.StartTime.ToUniversalTime().Ticks -eq [long]$Identity.start_ticks) {
            return $candidate
        }
    } catch {
        if ($_.FullyQualifiedErrorId -notlike 'NoProcessFoundForGivenId*' -and
            (Get-Process -Id ([int]$Identity.pid) -ErrorAction SilentlyContinue)) { throw }
    }
    return $null
}
if ($Action -eq 'query' -and (Test-Path -LiteralPath $RequestPath -PathType Container)) {
    $activity = @{}
    foreach ($file in @(Get-ChildItem -LiteralPath $RequestPath -Filter '*.json' -File | Where-Object { $_.Name -notlike '*.launch.json' })) {
        $identity = Get-Content -LiteralPath $file.FullName -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
        $activity[$file.BaseName] = ($null -ne (Get-OwnedProcess $identity))
    }
    ConvertTo-Json -InputObject $activity -Compress
    exit 0
}
$request = Get-Content -LiteralPath $RequestPath -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
if ($Action -eq 'launch') {
    $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{
        ShowWindow = [uint16]0
        EnvironmentVariables = [string[]]@($request.environment.Keys | ForEach-Object { "$_=$($request.environment[$_])" })
    }
    $result = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine = [string]$request.command_line
        CurrentDirectory = [string]$request.cwd
        ProcessStartupInformation = $startup
    }
    if ($result.ReturnValue -ne 0) { throw (Get-DevToolsMessage 'Native launch failed (WMI code {code})' $Language @{code = $result.ReturnValue}) }
    $process = Get-Process -Id ([int]$result.ProcessId)
    @{ pid = $process.Id; start_ticks = $process.StartTime.ToUniversalTime().Ticks } | ConvertTo-Json -Compress
    exit 0
}
$process = Get-OwnedProcess $request
if ($Action -eq 'stop' -and $process) {
    # Closing the worker's private Job handle tears down its members. A PID
    # ancestry walk could include unrelated processes after PID reuse.
    try {
        $process.Kill()
        if (-not $process.WaitForExit(5000)) { throw 'WaitForExit' }
    } catch {
        if (-not $process.HasExited) {
            throw (Get-DevToolsMessage 'Could not stop native process {pid}: {detail}' $Language @{pid = $process.Id; detail = $_.Exception.Message})
        }
    }
    $process = $null
}
@{ active = ($null -ne $process) } | ConvertTo-Json -Compress
