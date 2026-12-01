# 1. Create /opt/tg-spam-guard and assign ownership to your Ubuntu user
sudo mkdir -p /opt/tg-spam-guard/sessions
sudo chown -R $USER:$USER /opt/tg-spam-guard
chmod 755 /opt/tg-spam-guard
chmod 700 /opt/tg-spam-guard/sessions
cd /opt/tg-spam-guard

# 2. Create virtual environment and install dependencies
python3 -m venv venv
./venv/bin/pip install telethon onnxruntime numpy supabase python-dotenv

# Load Environment Variables
cat << 'EOF' > .env
TELEGRAM_API_ID=20139162
TELEGRAM_API_HASH=064483bc0207206702e66a499519b38c
SUPABASE_URL=https://rtidtpwhjfsmpkmcrnsr.supabase.co
SUPABASE_SERVICE_KEY=sb_secret_NLA4hQyYnzx6l22PDMpRWA_9oAMyAwC
EOF
chmod 600 .

# 4. Copy scripts into /opt/tg-spam-guard and ensure user ownership
cp /home/jingo-green/Desktop/maclrn-mp/src/register_account.py /home/jingo-green/Desktop/maclrn-mp/src/daemon.py /opt/tg-spam-guard/

# 5. Register systemd service
sudo tee /etc/systemd/system/tg-spam-daemon.service > /dev/null << EOF
[Unit]
Description=Automated Telegram MTProto Spam Ingestion Daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=/opt/tg-spam-guard
EnvironmentFile=/opt/tg-spam-guard/.env
ExecStart=/opt/tg-spam-guard/venv/bin/python /opt/tg-spam-guard/daemon.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo chown -R "$USER:$USER" /opt/tg-spam-guard
chmod 600 /opt/tg-spam-guard/.env

# 6. Onboard each account interactively
./venv/bin/python /opt/tg-spam-guard/register_account.py tian
./venv/bin/python /opt/tg-spam-guard/register_account.py pat
./venv/bin/python /opt/tg-spam-guard/register_account.py pao

# 7. Start the background systemd service and verify logs
sudo systemctl daemon-reload
sudo systemctl enable --now tg-spam-daemon.service
journalctl -u tg-spam-daemon.service -f