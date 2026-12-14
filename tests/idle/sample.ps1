# Run outside Split so the sampler never contributes to its own totals.
param([int]$AppId, [long]$Hwnd, [string]$Phase)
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
$report = Measure-IdleMemory -RootId $AppId -Phase $Phase -Verify {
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
    if (($Phase -in 'warm','preview') -ne ($workers.Count -gt 0)) {
        throw "Unexpected Python worker count during $Phase"
    }
}
Write-Output ("{0}: private working set {1:N2} MiB; private bytes {2:N2} MiB" -f
    $Phase, ($report.summary.total.privateWorkingSet.median / 1MB), ($report.summary.total.privateBytes.median / 1MB))
$report | ConvertTo-Json -Depth 9 -Compress
