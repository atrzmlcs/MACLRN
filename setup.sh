#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/tg-spam-guard"
SESSIONS_DIR="$APP_DIR/sessions"
MODELS_DIR="$APP_DIR/models"
CURRENT_USER="${SUDO_USER:-$USER}"

echo "Stopping existing service and resetting directories..."
sudo systemctl stop tg-spam-daemon.service 2>/dev/null || true
sudo mkdir -p "$SESSIONS_DIR" "$MODELS_DIR"
sudo chown -R "$CURRENT_USER:$CURRENT_USER" "$APP_DIR"
chmod 755 "$APP_DIR"
chmod 700 "$SESSIONS_DIR"
cd "$APP_DIR"

echo "Registering systemd service..."
sudo tee /etc/systemd/system/tg-spam-daemon.service > /dev/null << EOF
[Unit]
Description=Automated Telegram MTProto Spam Ingestion Daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/daemon.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo chown -R "$CURRENT_USER:$CURRENT_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env"

echo "Checking / Onboarding Telegram account..."
for ACCOUNT in user; do
    SESSION_FILE="$SESSIONS_DIR/${ACCOUNT}.session"
    if [ ! -f "$SESSION_FILE" ]; then
        echo "Authenticating account: $ACCOUNT..."
        "$APP_DIR/venv/bin/python" "$APP_DIR/register_account.py" "$ACCOUNT"
    else
        echo "--- Session already exists for $ACCOUNT (skipping login; delete $SESSION_FILE to re-auth) ---"
    fi
done

echo "Starting systemd service and streaming logs..."
sudo systemctl daemon-reload
sudo ufw allow 8080/tcp 2>/dev/null || true
sudo systemctl start tg-spam-daemon.service
#sudo systemctl enable --now tg-spam-daemon.service
journalctl -u tg-spam-daemon.service -f
