#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/tg-spam-guard"
SESSIONS_DIR="$APP_DIR/sessions"
MODELS_DIR="$APP_DIR/models"
CURRENT_USER="${SUDO_USER:-$USER}"

echo "=== 1. Stopping existing service and resetting directories ==="
sudo systemctl stop tg-spam-daemon.service 2>/dev/null || true
sudo mkdir -p "$SESSIONS_DIR" "$MODELS_DIR"
sudo chown -R "$CURRENT_USER:$CURRENT_USER" "$APP_DIR"
chmod 755 "$APP_DIR"
chmod 700 "$SESSIONS_DIR"
cd "$APP_DIR"

echo "=== 2. Setting up Python virtual environment ==="
if [ ! -d "$APP_DIR/venv" ]; then
    python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install telethon onnxruntime numpy supabase python-dotenv

echo "=== 3. Writing .env configuration ==="
cat << 'EOF' > "$APP_DIR/.env"
TELEGRAM_API_ID=20139162
TELEGRAM_API_HASH=064483bc0207206702e66a499519b38c
SUPABASE_URL=https://rtidtpwhjfsmpkmcrnsr.supabase.co
SUPABASE_SERVICE_KEY=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InJ0aWR0cHdoamZzbXBrbWNybnNyIiwicm9sZSI6InNlcnZpY2Vfcm9sZSIsImlhdCI6MTc5NDc4NTE1MCwiZXhwIjoyMTEwMzYxMTUwfQ.Ve7Or7Y6A50SfbsheDszxeVVZc5G8TQahTRH2bluSuQ
EOF
chmod 600 "$APP_DIR/.env"

echo "=== 4. Writing register_account.py ==="
cat << 'EOF' > "$APP_DIR/register_account.py"
import asyncio
import os
import sys
from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv("/opt/tg-spam-guard/.env", override=True)

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
SESSIONS_DIR = "/opt/tg-spam-guard/sessions"

async def onboard(account_label: str):
    session_path = os.path.join(SESSIONS_DIR, f"{account_label}.session")
    client = TelegramClient(session_path, API_ID, API_HASH)
    await client.start()
    me = await client.get_me()
    print(f"Authenticated {me.first_name} (@{me.username}) -> saved to {session_path}")
    await client.disconnect()

if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python register_account.py <label_name>")
        sys.exit(1)
    asyncio.run(onboard(sys.argv[1]))
EOF

echo "=== 5. Writing daemon.py (with full HAM/SPAM logging) ==="
cat << 'EOF' > "$APP_DIR/daemon.py"
import asyncio
import glob
import json
import logging
import os
import re
from dotenv import load_dotenv
import numpy as np
import onnxruntime as ort
from supabase import create_client
from telethon import TelegramClient, events

load_dotenv("/opt/tg-spam-guard/.env")
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
SESSIONS_DIR = "/opt/tg-spam-guard/sessions"
MODEL_DIR = "/opt/tg-spam-guard/models"

os.makedirs(MODEL_DIR, exist_ok=True)
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


class LiveSpamEngine:
    def __init__(self):
        self.vocab = {}
        self.idf = np.array([], dtype=np.float32)
        self.num_features = 3000
        self.session = None

    def sync_and_reload(self):
        for fname in ("spam_model.onnx", "vocab.json"):
            data = supabase.storage.from_("models").download(fname)
            with open(os.path.join(MODEL_DIR, fname), "wb") as f:
                f.write(data)

        with open(os.path.join(MODEL_DIR, "vocab.json"), "r") as f:
            cfg = json.load(f)
        self.vocab = cfg["vocab"]
        self.idf = np.array(cfg["idf"], dtype=np.float32)
        self.num_features = cfg["num_features"]
        self.session = ort.InferenceSession(
            os.path.join(MODEL_DIR, "spam_model.onnx")
        )
        logging.info("Synced spam_model.onnx and vocab.json from Supabase.")

    def clean_sms(self, text: str) -> str:
        text = str(text).lower()
        text = re.sub(r"http\S+|www\.\S+|bit\.ly/\S+", " urltoken ", text)
        text = re.sub(r"\b\d{4,}\b", " numtoken ", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text

    def predict(self, text: str):
        cleaned = self.clean_sms(text)
        tokens = re.findall(r"[a-z0-9_]{2,}", cleaned)
        ngrams = tokens + [
            f"{tokens[i]} {tokens[i+1]}" for i in range(len(tokens) - 1)
        ]

        tf_counts = {}
        for ng in ngrams:
            if ng in self.vocab:
                idx = self.vocab[ng]
                tf_counts[idx] = tf_counts.get(idx, 0) + 1

        if not tf_counts:
            return 0.0, {}

        dense = np.zeros(self.num_features, dtype=np.float32)
        for idx, count in tf_counts.items():
            dense[idx] = count * self.idf[idx]

        norm = np.linalg.norm(dense)
        if norm > 0:
            dense /= norm

        sparse = {str(idx): float(dense[idx]) for idx in tf_counts.keys()}
        prob = float(
            self.session.run(
                None, {"float_input": dense.reshape(1, self.num_features)}
            )[0][0][0]
        )
        return prob, sparse


engine = LiveSpamEngine()


def attach_handlers(client: TelegramClient, account_label: str, my_id: int):
    @client.on(events.NewMessage(incoming=True))
    async def on_incoming(event):
        if event.out or (event.is_private and event.sender_id == my_id):
            return

        raw_text = event.raw_text
        if not raw_text or len(raw_text.strip()) < 3:
            return

        prob, sparse = engine.predict(raw_text)
        try:
            sender = await event.get_sender()
            sender_name = (
                getattr(sender, "username", None)
                or getattr(sender, "first_name", None)
                or str(event.sender_id or event.chat_id)
            )
        except Exception:
            sender_name = str(event.sender_id or event.chat_id)

        if prob >= 0.85 and sparse:
            logging.warning(
                f"[{account_label}] SPAM ({prob:.2%}) from {sender_name}: {raw_text[:60]}"
            )
            supabase.table("flagged_spam").insert(
                {"sparse_tfidf": sparse, "processed": False}
            ).execute()

            await client.send_message(
                "me",
                f"**Spam Blocked ({prob:.1%})**\n"
                f"**From:** `{sender_name}`\n"
                f"**Snippet:** {raw_text[:200]}",
            )
        else:
            logging.info(
                f"[{account_label}] HAM ({prob:.2%}) from {sender_name}: {raw_text[:60]}"
            )


async def start_single_account(session_path: str):
    account_label = os.path.splitext(os.path.basename(session_path))[0]
    client = TelegramClient(session_path, API_ID, API_HASH)
    await client.connect()

    if not await client.is_user_authorized():
        logging.error(
            f"[{account_label}] Session unauthorized or expired. Re-run register_account.py."
        )
        return

    me = await client.get_me()
    attach_handlers(client, account_label, me.id)
    logging.info(
        f"[{account_label}] Monitoring active for {me.first_name} (ID: {me.id})."
    )
    await client.run_until_disconnected()


async def model_refresh_loop():
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            engine.sync_and_reload()
        except Exception as e:
            logging.error(f"Model refresh failed: {e}")


async def main():
    engine.sync_and_reload()
    session_files = sorted(glob.glob(os.path.join(SESSIONS_DIR, "*.session")))

    if not session_files:
        logging.error(
            f"No .session files found in {SESSIONS_DIR}. Run register_account.py first."
        )
        return

    tasks = [asyncio.create_task(model_refresh_loop())]
    for path in session_files:
        tasks.append(asyncio.create_task(start_single_account(path)))

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
EOF

echo "=== 6. Registering systemd service ==="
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

echo "=== 7. Checking / Onboarding Telegram accounts ==="
for ACCOUNT in tian; do
    SESSION_FILE="$SESSIONS_DIR/${ACCOUNT}.session"
    if [ ! -f "$SESSION_FILE" ]; then
        echo "--- Authenticating account: $ACCOUNT ---"
        "$APP_DIR/venv/bin/python" "$APP_DIR/register_account.py" "$ACCOUNT"
    else
        echo "--- Session already exists for $ACCOUNT (skipping login; delete $SESSION_FILE to re-auth) ---"
    fi
done

echo "=== 8. Starting systemd service and streaming logs ==="
sudo systemctl daemon-reload
sudo systemctl enable --now tg-spam-daemon.service
journalctl -u tg-spam-daemon.service -f