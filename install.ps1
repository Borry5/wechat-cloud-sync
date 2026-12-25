param(
    [string]$Repo = "Borry5/wechat-cloud-sync",
    [string]$InstallDir = "$env:LOCALAPPDATA\WeChatCloudSyncApp"
)

$ErrorActionPreference = "Stop"
# Windows 10 PowerShell 5.1 compatibility: enforce TLS 1.2 for GitHub / pip downloads
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {}

Write-Host "==> [1/4] Checking prerequisites (Python 3.10+, git)..."
$Py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $Py) { $Py = (Get-Command py -ErrorAction SilentlyContinue).Source }
if (-not $Py) { $Py = (Get-Command python3 -ErrorAction SilentlyContinue).Source }
if (-not $Py) { throw "Python 3.10+ not found on PATH. Install from https://www.python.org/downloads/ and check 'Add to PATH'." }
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw "git is required. Install Git for Windows first." }

Write-Host "==> [2/4] Downloading/updating $Repo -> $InstallDir..."
$Parent = Split-Path -Parent $InstallDir
if (-not (Test-Path $Parent)) { New-Item -ItemType Directory -Force -Path $Parent | Out-Null }
if (Test-Path "$InstallDir\.git") {
    git -C $InstallDir pull --ff-only
} else {
    $UseGh = $false
    if (Get-Command gh -ErrorAction SilentlyContinue) {
        gh auth status *> $null
        if ($LASTEXITCODE -eq 0) { $UseGh = $true }
    }
    if ($UseGh) {
        gh repo clone $Repo $InstallDir
    } else {
        git clone "https://github.com/$Repo.git" $InstallDir
    }
}

Write-Host "==> [3/4] Setting up Python virtual environment (zstandard + jieba + pilk + sherpa-onnx)..."
$VenvDir = "$InstallDir\.venv"
$VenvPy = "$VenvDir\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    & $Py -m venv $VenvDir
}
try {
    & $VenvPy -m pip install --upgrade pip | Out-Null
    & $VenvPy -m pip install zstandard jieba pilk sherpa-onnx
} catch {
    Write-Warning "Optional pip install failed; assistant will auto-retry when needed."
}

Write-Host "==> [4/4] Installing CLI shim and Desktop shortcut..."
$BinDir = "$InstallDir\bin"
if (-not (Test-Path $BinDir)) { New-Item -ItemType Directory -Force -Path $BinDir | Out-Null }
$CliCmd = "$BinDir\wechat-sync.cmd"
$CliText = @"
@echo off
chcp 65001 >nul
"$VenvPy" "$InstallDir\assistant\cli.py" %*
"@
[System.IO.File]::WriteAllText($CliCmd, $CliText, (New-Object System.Text.UTF8Encoding $false))

$LauncherBat = "$InstallDir\launch.bat"
$BatText = @"
@echo off
chcp 65001 >nul
"$VenvPy" "$InstallDir\assistant\cli.py" ui --mode auto
pause
"@
[System.IO.File]::WriteAllText($LauncherBat, $BatText, (New-Object System.Text.UTF8Encoding $false))

$Wsh = New-Object -ComObject WScript.Shell
$Desktop = [Environment]::GetFolderPath("Desktop")
$Shortcut = $Wsh.CreateShortcut((Join-Path $Desktop "WeChatCloudSync.lnk"))
$Shortcut.TargetPath = $LauncherBat
$Shortcut.WorkingDirectory = $InstallDir
$Shortcut.Description = "WeChat Cloud Sync & MCP Local Assistant"
$Shortcut.Save()

Write-Host ""
Write-Host "Install complete!"
Write-Host "  Desktop shortcut: $Desktop\WeChatCloudSync.lnk"
Write-Host "  CLI command:      $CliCmd (add $BinDir to PATH to use 'wechat-sync' from any Agent)"
Write-Host "  CLI start:        $VenvPy $InstallDir\assistant\cli.py ui"
Write-Host "  Daily prompt:     $VenvPy $InstallDir\assistant\cli.py schedule-install --time 21:30"
