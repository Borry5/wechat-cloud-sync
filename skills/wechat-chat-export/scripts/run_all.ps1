param(
    [Parameter(Mandatory=$true)]
    [string]$Contact,
    [string]$DataRoot = "",
    [string]$Account = ""
)

$ErrorActionPreference = "Stop"
$BaseDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not (Test-Path "$BaseDir\chatlog-keeper")) {
    $BaseDir = Split-Path -Parent $BaseDir
}
$env:WECHAT_EXPORT_HOME = $BaseDir
$VenvPy = "$BaseDir\.venv\Scripts\python.exe"
$CkDir = "$BaseDir\chatlog-keeper"

if (-not $DataRoot) {
    $cand = Join-Path $env:USERPROFILE "Documents\xwechat_files"
    if (Test-Path $cand) { $DataRoot = $cand }
}

Write-Host "==> [1/4] Checking cached key / extracting key..."
$env:PYTHONPATH = $CkDir
$probeJson = & $VenvPy -m chatlog_keeper.cli probe 2>$null | Out-String
$needExtract = $true
try {
    $probe = $probeJson | ConvertFrom-Json
    if ($probe.wechat.available -and $probe.wechat.needs_key -eq $false) {
        $needExtract = $false
        Write-Host "    Cached key found, skipping capture."
    }
} catch {}

if ($needExtract) {
    $extArgs = @("-m", "chatlog_keeper.cli", "extract-key", "--source", "wechat", "--method", "auto")
    if ($DataRoot) { $extArgs += @("--data-root", $DataRoot) }
    & $VenvPy @extArgs
}

Write-Host "==> [2/4] Decrypting & exporting '$Contact'..."
$expArgs = @("$BaseDir\bridge_export.py", "--contact", $Contact)
if ($DataRoot) { $expArgs += @("--data-root", $DataRoot) }
if ($Account) { $expArgs += @("--account", $Account) }
& $VenvPy @expArgs

Write-Host "==> [3/4] Generating trend report for '$Contact'..."
$latest = Get-ChildItem -Path "$BaseDir\exports" -Recurse -Filter "*_AI可读聊天记录.jsonl" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($latest) {
    & $VenvPy "$BaseDir\analyze_contact.py" $latest.FullName --contact $Contact
}

Write-Host "Done! Check $BaseDir\exports"
