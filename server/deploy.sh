#!/usr/bin/env bash
set -euo pipefail

# Independent wechat-mcp deployment & rollback script (follows ECS backup-first rolling update rules).
# Usage:
#   bash server/deploy.sh [--skip-tests] [--dry-run] [--update-caddy]
#   bash server/deploy.sh --rollback [latest|<backup-dir-name>]

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$ROOT_DIR/.deploy.env" ]]; then
  # Optional local-only deployment overrides (gitignored)
  # shellcheck disable=SC1091
  source "$ROOT_DIR/.deploy.env"
fi
SSH_HOST="${SSH_HOST:-}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
REMOTE_APP_DIR="${REMOTE_APP_DIR:-/opt/wechat-mcp}"
REMOTE_BACKUP_BASE="${REMOTE_BACKUP_BASE:-/root/wechat-mcp-backups}"
REMOTE_STATE_DIR="${REMOTE_STATE_DIR:-/var/lib/wechat-mcp}"
PUBLIC_HEALTH_URL="${PUBLIC_HEALTH_URL:-}"
CADDY_ANCHOR="${CADDY_ANCHOR:-}"
PYTHON_LOCAL="${PYTHON_LOCAL:-python3}"

SKIP_TESTS=0
DRY_RUN=0
UPDATE_CADDY=0
ROLLBACK_TARGET=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-tests) SKIP_TESTS=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --update-caddy) UPDATE_CADDY=1; shift ;;
    --rollback)
      ROLLBACK_TARGET="${2:-latest}"
      shift 2 || { ROLLBACK_TARGET="latest"; shift; }
      ;;
    -h|--help)
      echo "Usage: $0 [--skip-tests] [--dry-run] [--update-caddy] | --rollback [latest|<dir>]"
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

SSH_OPTS=(-i "$SSH_KEY" -o BatchMode=yes -o ConnectTimeout=10)

probe_live() {
  ssh "${SSH_OPTS[@]}" "$SSH_HOST" '
    set -euo pipefail
    systemctl is-active wechat-mcp >/dev/null
    code=$(curl -sS -o /dev/null -w "%{http_code}" http://127.0.0.1:8788/health)
    echo "local_probe: /health=$code"
    [[ "$code" == "200" ]]
    code_auth=$(curl -sS -o /dev/null -w "%{http_code}" http://127.0.0.1:8788/control/status)
    echo "local_auth_probe: /control/status=$code_auth (expect 401)"
    [[ "$code_auth" == "401" ]]
    journalctl -u wechat-mcp -n 8 --no-pager
  '
  if [[ "$UPDATE_CADDY" -eq 1 && -n "$PUBLIC_HEALTH_URL" ]]; then
    pub_code=$(curl -sS -o /dev/null -w "%{http_code}" "$PUBLIC_HEALTH_URL")
    echo "https_probe: $PUBLIC_HEALTH_URL -> $pub_code"
    [[ "$pub_code" == "200" ]]
  fi
}

if [[ -n "$ROLLBACK_TARGET" ]]; then
  echo "=== Rolling back wechat-mcp ($ROLLBACK_TARGET) ==="
  ssh "${SSH_OPTS[@]}" "$SSH_HOST" bash -s -- "$ROLLBACK_TARGET" "$REMOTE_BACKUP_BASE" "$REMOTE_APP_DIR" <<'REMOTE_RB'
set -euo pipefail
TARGET="$1"
BACKUP_BASE="$2"
APP_DIR="$3"
if [[ "$TARGET" == "latest" ]]; then
  BAK_DIR=$(ls -1dt "$BACKUP_BASE"/release-* 2>/dev/null | head -n 1 || true)
else
  BAK_DIR="$BACKUP_BASE/$TARGET"
  [[ -d "$TARGET" ]] && BAK_DIR="$TARGET"
fi
if [[ -z "$BAK_DIR" || ! -d "$BAK_DIR/app" ]]; then
  echo "No backup found: $BAK_DIR" >&2
  exit 1
fi
cp -a "$BAK_DIR/app/"*.py "$APP_DIR/"
chown wechat-mcp:wechat-mcp "$APP_DIR"/*.py
/usr/bin/python3 -m py_compile "$APP_DIR"/*.py
if [[ -f "$BAK_DIR/Caddyfile" ]]; then
  cp -a "$BAK_DIR/Caddyfile" /etc/caddy/Caddyfile
  caddy validate --config /etc/caddy/Caddyfile
  systemctl reload caddy
fi
systemctl restart wechat-mcp
sleep 1
echo "Rolled back from: $BAK_DIR"
REMOTE_RB
  probe_live
  exit 0
fi

PY_FILES=(server.py db.py auth.py redaction.py mcp_gateway.py mcp_tools.py oauth.py panel_auth.py)
echo "=== 1/5 Local py_compile ==="
"$PYTHON_LOCAL" -m py_compile "${PY_FILES[@]/#/$ROOT_DIR/}"

if [[ "$SKIP_TESTS" -eq 0 ]]; then
  echo "=== 2/5 Running server unit tests ==="
  (cd "$ROOT_DIR" && "$PYTHON_LOCAL" -m unittest discover -s tests -p "test_*.py" -v)
else
  echo "=== 2/5 Skipping unit tests ==="
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "=== DRY RUN OK ==="
  exit 0
fi

if [[ -z "$SSH_HOST" ]]; then
  echo "Missing SSH_HOST (pass via env or server/.deploy.env, e.g. SSH_HOST=root@your-server-ip)" >&2
  exit 2
fi

echo "=== 3/5 Preparing user, backing up existing app/Caddyfile/SQLite ==="
BAK_DIR=$(ssh "${SSH_OPTS[@]}" "$SSH_HOST" bash -s -- "$REMOTE_BACKUP_BASE" "$REMOTE_APP_DIR" "$REMOTE_STATE_DIR" <<'REMOTE_BAK'
set -euo pipefail
BACKUP_BASE="$1"
APP_DIR="$2"
STATE_DIR="$3"
id -u wechat-mcp >/dev/null 2>&1 || useradd --system --home-dir "$STATE_DIR" --shell /usr/sbin/nologin wechat-mcp
mkdir -p "$APP_DIR" "$STATE_DIR" "$STATE_DIR/media" "$BACKUP_BASE"
chown -R wechat-mcp:wechat-mcp "$STATE_DIR"
chmod 700 "$STATE_DIR"

STAMP=$(date +%Y%m%d-%H%M%S)
BAK_DIR="$BACKUP_BASE/release-$STAMP"
mkdir -p "$BAK_DIR/app"
if ls "$APP_DIR"/*.py >/dev/null 2>&1; then
  cp -a "$APP_DIR"/*.py "$BAK_DIR/app/"
fi
cp -a /etc/caddy/Caddyfile "$BAK_DIR/Caddyfile"
if [[ -f "$STATE_DIR/chat.db" ]]; then
  /usr/bin/python3 -c "
import sqlite3
src = sqlite3.connect('$STATE_DIR/chat.db')
dst = sqlite3.connect('$BAK_DIR/chat.db')
src.backup(dst)
dst.close()
src.close()
"
fi
echo "$BAK_DIR"
REMOTE_BAK
)
echo "Backup created: $BAK_DIR"

echo "=== 4/5 Staging, compiling, and swapping code ==="
COPYFILE_DISABLE=1 tar -C "$ROOT_DIR" --exclude='._*' -cf - "${PY_FILES[@]}" wechat-mcp.service | \
  ssh "${SSH_OPTS[@]}" "$SSH_HOST" "set -euo pipefail
    STAGE='$REMOTE_APP_DIR/.staging'
    rm -rf \"\$STAGE\"
    mkdir -p \"\$STAGE\"
    tar -xf - -C \"\$STAGE\"
    /usr/bin/python3 -m py_compile \"\$STAGE\"/*.py
    chown wechat-mcp:wechat-mcp \"\$STAGE\"/*.py
    chmod 640 \"\$STAGE\"/*.py
    mv -f \"\$STAGE\"/*.py '$REMOTE_APP_DIR'/
    install -m 644 \"\$STAGE/wechat-mcp.service\" /etc/systemd/system/wechat-mcp.service
    rm -rf \"\$STAGE\"
    if [[ ! -f /etc/wechat-mcp.env ]]; then
      admin_key=\"sk-wx-a-\$(/usr/bin/python3 -c 'import secrets; print(secrets.token_urlsafe(30))')\"
      read_key=\"sk-wx-r-\$(/usr/bin/python3 -c 'import secrets; print(secrets.token_urlsafe(30))')\"
      umask 077
      {
        echo \"WX_MCP_BOOTSTRAP_ADMIN_KEY=\$admin_key\"
        echo \"WX_MCP_BOOTSTRAP_READ_KEY=\$read_key\"
      } > /etc/wechat-mcp.env
      chown root:wechat-mcp /etc/wechat-mcp.env
      chmod 640 /etc/wechat-mcp.env
      echo 'CREATED_BOOTSTRAP_ENV=1'
    fi
    systemctl daemon-reload
    systemctl enable wechat-mcp >/dev/null
    systemctl restart wechat-mcp
    sleep 1
  "

if [[ "$UPDATE_CADDY" -eq 1 ]]; then
  echo "=== 4.5/5 Safely patching /etc/caddy/Caddyfile (idempotent) ==="
  ssh "${SSH_OPTS[@]}" "$SSH_HOST" 'set -euo pipefail
    /usr/bin/python3 - <<PY
from pathlib import Path
p = Path("/etc/caddy/Caddyfile")
txt = p.read_text(encoding="utf-8")
if "handle_path /wx-mcp/*" in txt:
    print("Caddy /wx-mcp route already present")
else:
    anchor = "\thandle /api/compression-reports* {\n\t\treverse_proxy 127.0.0.1:8787\n\t}\n"
    insert = (
        anchor
        + "\thandle /.well-known/oauth-protected-resource/wx-mcp* {\n"
        + "\t\treverse_proxy 127.0.0.1:8788\n"
        + "\t}\n"
        + "\thandle_path /wx-mcp/* {\n"
        + "\t\treverse_proxy 127.0.0.1:8788 {\n"
        + "\t\t\tflush_interval -1\n"
        + "\t\t}\n"
        + "\t}\n"
        + "\thandle /wx-admin* {\n"
        + "\t\troot * /var/www/borryapp\n"
        + "\t\ttry_files {path} /wx-admin/index.html\n"
        + "\t\tfile_server\n"
        + "\t}\n"
    )
    assert anchor in txt, "anchor not found in Caddyfile"
    txt = txt.replace(anchor, insert, 1)
if "handle /wx-admin*" not in txt:
    wx_anchor = "\thandle_path /wx-mcp/* {\n\t\treverse_proxy 127.0.0.1:8788 {\n\t\t\tflush_interval -1\n\t\t}\n\t}\n"
    if wx_anchor in txt:
        txt = txt.replace(
            wx_anchor,
            "\thandle /.well-known/oauth-protected-resource/wx-mcp* {\n\t\treverse_proxy 127.0.0.1:8788\n\t}\n"
            + wx_anchor
            + "\thandle /wx-admin* {\n\t\troot * /var/www/borryapp\n\t\ttry_files {path} /wx-admin/index.html\n\t\tfile_server\n\t}\n",
            1,
        )
        print("Added /.well-known/oauth-protected-resource/wx-mcp* and /wx-admin* routes")
    # Strip query tokens from Caddy JSON access logs
    log_anchor = "\t\t\t\trequest>headers>Cookie delete\n"
    log_insert = (
        log_anchor
        + "\t\t\t\trequest>uri query {\n"
        + "\t\t\t\t\tdelete key\n"
        + "\t\t\t\t\tdelete token\n"
        + "\t\t\t\t\tdelete api_key\n"
        + "\t\t\t\t\tdelete apikey\n"
        + "\t\t\t\t}\n"
    )
    if "request>uri query" not in txt and log_anchor in txt:
        txt = txt.replace(log_anchor, log_insert, 1)
    p.write_text(txt, encoding="utf-8")
    print("Patched Caddyfile with /wx-mcp/* and query-token log redaction")
PY
    caddy validate --config /etc/caddy/Caddyfile
    systemctl reload caddy
  '
fi

echo "=== 5/5 Live probes ==="
probe_live
echo "Deploy complete. Backup: $BAK_DIR"
