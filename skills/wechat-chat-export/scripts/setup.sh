#!/usr/bin/env bash
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WORKDIR="${1:-${WECHAT_EXPORT_HOME:-$PWD}}"
mkdir -p "${WORKDIR}"

echo "==> [1/4] Cloning upstream repositories into ${WORKDIR}..."
if [[ ! -d "${WORKDIR}/chatlog-keeper/.git" ]]; then
  git clone --depth 1 https://github.com/labazhou2024/chatlog-keeper.git "${WORKDIR}/chatlog-keeper"
fi
if [[ ! -d "${WORKDIR}/SIWX/.git" ]]; then
  git clone --depth 1 https://github.com/ImUpXuu/SIWX.git "${WORKDIR}/SIWX"
fi

echo "==> [2/4] Copying skill scripts & patching upstream compatibility..."
cp "${SKILL_DIR}/scripts/wechat_capture_macos27.m" "${WORKDIR}/"
cp "${SKILL_DIR}/scripts/extract_key_macos27.py" "${WORKDIR}/"
cp "${SKILL_DIR}/scripts/bridge_export.py" "${WORKDIR}/"
cp "${SKILL_DIR}/scripts/transcribe_voices.py" "${WORKDIR}/"
cp "${SKILL_DIR}/scripts/analyze_contact.py" "${WORKDIR}/"
cp "${SKILL_DIR}/scripts/run_all.sh" "${WORKDIR}/"
chmod +x "${WORKDIR}/run_all.sh" "${WORKDIR}/bridge_export.py" "${WORKDIR}/analyze_contact.py" "${WORKDIR}/transcribe_voices.py" "${WORKDIR}/extract_key_macos27.py"

python3 - "${WORKDIR}" <<'PY'
from pathlib import Path
import sys

root = Path(sys.argv[1])

# 1. Patch chatlog-keeper allowlist for WeChat 4.1.15 (270115) if missing
ck_app = root / "chatlog-keeper/chatlog_keeper/macos_debug_app.py"
if ck_app.is_file():
    src = ck_app.read_text(encoding="utf-8")
    if '("4.1.15", "270115")' not in src and '("4.1.15", "270102")' in src:
        src = src.replace(
            '    ("4.1.15", "270102"): _WeChatAdHocPolicy(True, True),\n',
            '    ("4.1.15", "270102"): _WeChatAdHocPolicy(True, True),\n    ("4.1.15", "270115"): _WeChatAdHocPolicy(True, True),\n',
        )
        ck_app.write_text(src, encoding="utf-8")

# 2. Patch SIWX exFAT AppleDouble (._*.db) glob filters
patches = [
    (root / "SIWX/siwx/api_chat.py",
     'if e.name.endswith(".db"):',
     'if e.name.endswith(".db") and not e.name.startswith("._"):'),
    (root / "SIWX/siwx/api_chat.py",
     '    for db in sorted(msg_dir.glob("*.db")):',
     '    for db in sorted(msg_dir.glob("*.db")):\n        if db.name.startswith("._"): continue'),
    (root / "SIWX/siwx/api_chat.py",
     '        for db in sorted((acc / "message").glob("*.db")):',
     '        for db in sorted((acc / "message").glob("*.db")):\n            if db.name.startswith("._"): continue'),
    (root / "SIWX/siwx/voice.py",
     '    for db in sorted(msg_dir.glob("media_*.db"), reverse=True):',
     '    for db in sorted(msg_dir.glob("media_*.db"), reverse=True):\n        if db.name.startswith("._"): continue'),
    (root / "SIWX/siwx/stats.py",
     '    shards = sorted(msg_dir.glob("*.db"))',
     '    shards = [d for d in sorted(msg_dir.glob("*.db")) if not d.name.startswith("._")]'),
    (root / "SIWX/siwx/stats.py",
     '    for db in sorted(_msg_dir(account).glob("*.db")):',
     '    for db in sorted(_msg_dir(account).glob("*.db")):\n        if db.name.startswith("._"): continue'),
]
for p, old, new in patches:
    if p.is_file():
        txt = p.read_text(encoding="utf-8")
        if new not in txt and old in txt:
            p.write_text(txt.replace(old, new, 1), encoding="utf-8")
PY

echo "==> [3/4] Setting up Python 3.12 virtualenv..."
if command -v uv >/dev/null 2>&1; then
  uv venv --python 3.12 "${WORKDIR}/.venv"
  uv pip install --python "${WORKDIR}/.venv/bin/python" pycryptodome numpy zstandard flask psutil openpyxl rich pilk ijson jieba sherpa-onnx
else
  python3 -m venv "${WORKDIR}/.venv"
  "${WORKDIR}/.venv/bin/pip" install pycryptodome numpy zstandard flask psutil openpyxl rich pilk ijson jieba sherpa-onnx
fi

echo "==> [4/4] Checking optional offline ASR backends..."
mkdir -p "${WORKDIR}/models"
echo "    Default fast ASR: SenseVoice Small INT8 via sherpa-onnx (~64x realtime on Apple M4, auto-downloads on first run)."
if ! command -v whisper-cli >/dev/null 2>&1 && command -v brew >/dev/null 2>&1; then
  echo "    Optional Whisper fallback: run 'brew install whisper-cpp' and place ggml-small.bin in ${WORKDIR}/models/."
fi

echo "✅ Setup complete in ${WORKDIR}"
