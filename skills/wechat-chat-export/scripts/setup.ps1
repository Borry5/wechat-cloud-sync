param(
    [string]$WorkDir = (Get-Location).Path
)

$ErrorActionPreference = "Stop"
$SkillDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null

Write-Host "==> [1/4] Cloning upstream repositories into $WorkDir..."
if (-not (Test-Path "$WorkDir\chatlog-keeper\.git")) {
    git clone --depth 1 https://github.com/labazhou2024/chatlog-keeper.git "$WorkDir\chatlog-keeper"
}
if (-not (Test-Path "$WorkDir\SIWX\.git")) {
    git clone --depth 1 https://github.com/ImUpXuu/SIWX.git "$WorkDir\SIWX"
}

Write-Host "==> [2/4] Copying skill scripts..."
foreach ($f in @("bridge_export.py", "transcribe_voices.py", "analyze_contact.py", "run_all.ps1")) {
    Copy-Item -Force "$SkillDir\scripts\$f" "$WorkDir\$f"
}

Write-Host "==> [3/4] Setting up Python virtualenv..."
if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv venv --python 3.12 "$WorkDir\.venv"
    uv pip install --python "$WorkDir\.venv\Scripts\python.exe" pycryptodome numpy zstandard flask psutil openpyxl rich pilk ijson jieba sherpa-onnx
} else {
    python -m venv "$WorkDir\.venv"
    & "$WorkDir\.venv\Scripts\python.exe" -m pip install pycryptodome numpy zstandard flask psutil openpyxl rich pilk ijson jieba sherpa-onnx
}

Write-Host "==> [4/4] Checking optional offline ASR backends..."
New-Item -ItemType Directory -Force -Path "$WorkDir\models" | Out-Null
Write-Host "    Default fast ASR: SenseVoice Small INT8 via sherpa-onnx (auto-downloads on first run)."
if (-not (Get-Command whisper-cli.exe -ErrorAction SilentlyContinue)) {
    Write-Host "    Optional Whisper fallback: download whisper-cli.exe from https://github.com/ggml-org/whisper.cpp/releases"
}

Write-Host "Setup complete in $WorkDir"
