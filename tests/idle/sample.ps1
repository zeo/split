# Run outside Split so the sampler never contributes to its own totals.
param([int]$AppId, [long]$Hwnd, [string]$Phase, [long]$EpochMs = 0, [int]$Offset = 0)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../../.idle-source/tests/idle/process-memory.ps1"

Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class SplitWindow {
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
}
'@

$minimized = $Phase.EndsWith('-minimized')
# Center five snapshots on the requested offset. Emit observed start/end
# times too: a late or busy runner must never masquerade as an exact sample.
if ($EpochMs) {
    $observed = [Collections.Generic.List[long]]::new()
    $delay = $EpochMs + 1000 * $Offset - 2000 - [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    if ($delay -gt 0) { Start-Sleep -Milliseconds $delay }
}
$report = Measure-IdleMemory -RootId $AppId -Phase $Phase -Verify {
    if ($EpochMs) { $observed.Add([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() - $EpochMs) }
    $owner = [uint32]0
    $null = [SplitWindow]::GetWindowThreadProcessId([IntPtr]$Hwnd, [ref]$owner)
    if ($owner -ne $AppId -or ![SplitWindow]::IsWindowVisible([IntPtr]$Hwnd) -or
        [SplitWindow]::IsIconic([IntPtr]$Hwnd) -ne $minimized) {
        throw "Unexpected Split window state during $Phase"
    }
}

foreach ($sample in $report.samples) {
    $views = @($sample.members | Where-Object { $_.name -eq 'msedgewebview2.exe' })
    $workers = @($sample.members | Where-Object { $_.group -eq 'children' -and $_.name -like 'python*.exe' })
    if ($views.Count -lt 2) { throw "Missing WebView2 process tree during $Phase" }
    # The eager worker can retire inside the 120s window: keep the actual
    # per-snapshot membership, rather than filtering out the transition.
    if ($EpochMs -and $Offset -eq 120 -and $Phase.StartsWith('eager-')) { continue }
    # long previews are sampled while the job's worker counts down to retirement
    if ($Phase.StartsWith('long-')) { continue }
    # Only a preview's job starts the worker; launch knows the device without it.
    $warm = ($Phase -eq 'preview') -or ($EpochMs -and $Offset -lt 120 -and $Phase.StartsWith('eager-'))
    if ($warm -ne ($workers.Count -gt 0)) {
        throw "Unexpected Python worker count during $Phase"
    }
}
if ($EpochMs) { Write-Output ("{0} snapshot bounds in ms: {1}" -f $Phase, ($observed -join ',')) }
Write-Output ("{0}: private working set {1:N2} MiB; private bytes {2:N2} MiB" -f
    $Phase, ($report.summary.total.privateWorkingSet.median / 1MB), ($report.summary.total.privateBytes.median / 1MB))
# PageFileUsage is the commit charge (private bytes) in KiB, and its peak spans the process's life
$viewIds = @($report.samples[-1].members | Where-Object { $_.name -eq 'msedgewebview2.exe' } |
    ForEach-Object { "ProcessId = " + [int]$_.id })
# Query only the measured tree. Emit fixed role labels, never a command line or its arguments.
Get-CimInstance Win32_Process -Filter ("Name = 'msedgewebview2.exe' AND (" + ($viewIds -join ' OR ') + ")") |
    ForEach-Object {
        $role = if ($_.ParentProcessId -eq $AppId) { 'browser' }
            elseif ($_.CommandLine -like '*--type=renderer*') { 'renderer' }
            elseif ($_.CommandLine -like '*--type=gpu-process*') { 'gpu' }
            elseif ($_.CommandLine -like '*--type=crashpad-handler*') { 'crashpad' }
            elseif ($_.CommandLine -like '*--type=utility*') {
                if ($_.CommandLine -like '*--utility-sub-type=audio.mojom.AudioService*') { 'utility-audio' }
                elseif ($_.CommandLine -like '*--utility-sub-type=network.mojom.NetworkService*') { 'utility-network' }
                else { 'utility-other' }
            } else { 'unknown' }
        Write-Output ("{0}: WebView2 PID {1} role {2}" -f $Phase, $_.ProcessId, $role)
        if ($role -eq 'renderer') {
            Write-Output ("{0}: renderer {1} private bytes {2:N1} MiB, peak {3:N1} MiB" -f
                $Phase, $_.ProcessId, ($_.PageFileUsage / 1KB), ($_.PeakPageFileUsage / 1KB))
        }
    }
$report | ConvertTo-Json -Depth 9 -Compress
