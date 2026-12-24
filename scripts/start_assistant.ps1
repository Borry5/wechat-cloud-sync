param(
    [int]$Port = 8799,
    [switch]$NoOpen
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root
$Py = ""
foreach ($cand in @("D:\WeChatExport\.venv\Scripts\python.exe", "E:\WeChatExport\.venv\Scripts\python.exe", "$env:USERPROFILE\WeChatExport\.venv\Scripts\python.exe")) {
    if (Test-Path $cand) { $Py = $cand; break }
}
if (-not $Py) { $Py = (Get-Command python -ErrorAction SilentlyContinue).Source }
if (-not $Py) { $Py = (Get-Command py -ErrorAction SilentlyContinue).Source }
if (-not $Py) { throw "Python 3.10+ not found on PATH." }
$ArgsList = @("assistant\cli.py", "ui", "--mode", "auto", "--port", "$Port")
if ($NoOpen) { $ArgsList += "--no-open" }
& $Py @ArgsList
