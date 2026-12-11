import asyncio
from collections import deque
from datetime import datetime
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
from telethon.errors import SessionPasswordNeededError

load_dotenv("/opt/tg-spam-guard/.env")
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8080"))
SESSIONS_DIR = "/opt/tg-spam-guard/sessions"
MODEL_DIR = "/opt/tg-spam-guard/models"
HTML_PATH = "/opt/tg-spam-guard/index.html"

os.makedirs(MODEL_DIR, exist_ok=True)
os.makedirs(SESSIONS_DIR, exist_ok=True)
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

LOCAL_FEED = deque(maxlen=40)
MSG_COUNTER = 0
ACTIVE_CLIENTS = {}   # label -> {"client": TelegramClient, "task": Task, "user": str, "active": bool}
PENDING_AUTH = {}     # label -> {"client": TelegramClient, "phone": str, "phone_code_hash": str}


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


async def process_message(
    client: TelegramClient,
    account_label: str,
    sender_name: str,
    raw_text: str,
    tag: str = "",
):
    global MSG_COUNTER
    prob, sparse = engine.predict(raw_text)
    is_spam = bool(prob >= 0.75 and sparse)
    prefix = f"[{account_label}]{tag}"

    MSG_COUNTER += 1
    LOCAL_FEED.appendleft({
        "id": MSG_COUNTER,
        "timestamp": datetime.now().strftime("%H:%M:%S"),
        "account_label": account_label,
        "sender_name": sender_name,
        "spam_prob": round(prob, 4),
        "is_spam": is_spam,
        "preview": raw_text[:160],
        "sparse_tfidf": sparse,
    })

    if is_spam:
        logging.warning(
            f"{prefix} SPAM ({prob:.2%}) from {sender_name}: {raw_text[:60]}"
        )
        try:
            supabase.table("flagged_spam").insert(
                {"sparse_tfidf": sparse}
            ).execute()
        except Exception as e:
            logging.error(f"Supabase insert failed: {e}")

        await client.send_message(
            "me",
            f"**Spam Blocked ({prob:.1%})**\n"
            f"**From:** `{sender_name}`\n"
            f"**Snippet:** {raw_text[:200]}",
        )
    else:
        logging.info(
            f"{prefix} HAM ({prob:.2%}) from {sender_name}: {raw_text[:60]}"
        )


async def catchup_unread(client: TelegramClient, account_label: str, my_id: int):
    async for dialog in client.iter_dialogs(limit=20):
        if dialog.unread_count == 0 or dialog.id == my_id:
            continue
        sender_name = (
            getattr(dialog.entity, "username", None)
            or dialog.name
            or str(dialog.id)
        )
        async for msg in client.iter_messages(
            dialog.entity, limit=min(dialog.unread_count, 20)
        ):
            if msg.out or not msg.raw_text or len(msg.raw_text.strip()) < 3:
                continue
            await process_message(
                client, account_label, sender_name, msg.raw_text, tag=" [CATCHUP]"
            )


def attach_handlers(client: TelegramClient, account_label: str, my_id: int):
    @client.on(events.NewMessage(incoming=True))
    async def on_incoming(event):
        if event.out or (event.is_private and event.sender_id == my_id):
            return

        raw_text = event.raw_text
        if not raw_text or len(raw_text.strip()) < 3:
            return

        try:
            sender = await event.get_sender()
            sender_name = (
                getattr(sender, "username", None)
                or getattr(sender, "first_name", None)
                or str(event.sender_id or event.chat_id)
            )
        except Exception:
            sender_name = str(event.sender_id or event.chat_id)

        await process_message(client, account_label, sender_name, raw_text)


async def run_account_listener(account_label: str, client: TelegramClient):
    try:
        me = await client.get_me()
        user_str = f"{me.first_name}" + (f" (@{me.username})" if me.username else "")
        ACTIVE_CLIENTS[account_label] = {
            "client": client,
            "user": user_str,
            "active": True,
        }
        await catchup_unread(client, account_label, me.id)
        attach_handlers(client, account_label, me.id)
        logging.info(f"[{account_label}] Monitoring active for {user_str} (ID: {me.id}).")
        await client.run_until_disconnected()
    except asyncio.CancelledError:
        pass
    finally:
        if account_label in ACTIVE_CLIENTS:
            ACTIVE_CLIENTS[account_label]["active"] = False


async def start_session_from_disk(session_path: str):
    account_label = os.path.splitext(os.path.basename(session_path))[0]
    client = TelegramClient(session_path, API_ID, API_HASH)
    await client.connect()

    if not await client.is_user_authorized():
        logging.error(f"[{account_label}] Session unauthorized or expired.")
        ACTIVE_CLIENTS[account_label] = {
            "client": client,
            "user": "Session Expired",
            "active": False,
        }
        await client.disconnect()
        return

    task = asyncio.create_task(run_account_listener(account_label, client))
    ACTIVE_CLIENTS.setdefault(account_label, {})["task"] = task


async def handle_api(method: str, path: str, body_bytes: bytes):
    try:
        payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
    except Exception:
        return 400, {"error": "Invalid JSON body"}

    if path == "/api/accounts" and method == "GET":
        out = [
            {"label": lbl, "user": info.get("user", ""), "active": info.get("active", False)}
            for lbl, info in sorted(ACTIVE_CLIENTS.items())
        ]
        return 200, out

    if path == "/api/auth/send-code" and method == "POST":
        label = re.sub(r"[^a-z0-9_-]", "", str(payload.get("label", "")).lower())
        phone = str(payload.get("phone", "")).strip()
        if not label or not phone:
            return 400, {"error": "Label and phone number are required"}

        if label in PENDING_AUTH:
            try:
                await PENDING_AUTH[label]["client"].disconnect()
            except Exception:
                pass

        session_path = os.path.join(SESSIONS_DIR, f"{label}.session")
        client = TelegramClient(session_path, API_ID, API_HASH)
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
            PENDING_AUTH[label] = {
                "client": client,
                "phone": phone,
                "phone_code_hash": sent.phone_code_hash,
            }
            return 200, {"status": "code_sent"}
        except Exception as e:
            await client.disconnect()
            return 400, {"error": str(e)}

    if path == "/api/auth/verify" and method == "POST":
        label = str(payload.get("label", "")).strip()
        code = str(payload.get("code", "")).strip()
        password = str(payload.get("password", "")).strip()

        pending = PENDING_AUTH.get(label)
        if not pending:
            return 400, {"error": "No pending login for this label. Request code again."}

        client = pending["client"]
        try:
            try:
                await client.sign_in(
                    phone=pending["phone"],
                    code=code,
                    phone_code_hash=pending["phone_code_hash"],
                )
            except SessionPasswordNeededError:
                if not password:
                    return 400, {"error": "2FA cloud password is required for this account"}
                await client.sign_in(password=password)

            PENDING_AUTH.pop(label, None)
            me = await client.get_me()
            user_str = f"{me.first_name}" + (f" (@{me.username})" if me.username else "")
            task = asyncio.create_task(run_account_listener(label, client))
            ACTIVE_CLIENTS[label] = {"client": client, "task": task, "user": user_str, "active": True}
            return 200, {"status": "authenticated", "user": user_str}
        except Exception as e:
            return 400, {"error": str(e)}

    if path == "/api/accounts/remove" and method == "POST":
        label = str(payload.get("label", "")).strip()
        info = ACTIVE_CLIENTS.pop(label, None)
        if info:
            if info.get("task"):
                info["task"].cancel()
            if info.get("client"):
                try:
                    await info["client"].disconnect()
                except Exception:
                    pass
        session_path = os.path.join(SESSIONS_DIR, f"{label}.session")
        if os.path.exists(session_path):
            os.remove(session_path)
        return 200, {"status": "removed"}

    return 404, {"error": "Not found"}


async def handle_http_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        request_line = await reader.readline()
        if not request_line:
            writer.close()
            return
        parts = request_line.decode("utf-8", errors="ignore").split()
        method = parts[0] if len(parts) > 0 else "GET"
        path = parts[1].split("?")[0] if len(parts) > 1 else "/"

        content_length = 0
        while True:
            line = await reader.readline()
            if not line or line == b"\r\n":
                break
            if line.lower().startswith(b"content-length:"):
                content_length = int(line.split(b":")[1].strip())

        body_bytes = await reader.readexactly(content_length) if content_length > 0 else b""

        status_code = 200
        if path.startswith("/api/"):
            status_code, data = await handle_api(method, path, body_bytes)
            body = json.dumps(data).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif path == "/feed":
            body = json.dumps(list(LOCAL_FEED)).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        else:
            with open(HTML_PATH, "rb") as f:
                body = f.read()
            content_type = "text/html; charset=utf-8"

        status_text = "OK" if status_code == 200 else "Bad Request"
        header = (
            f"HTTP/1.1 {status_code} {status_text}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(header + body)
        await writer.drain()
    except Exception as e:
        logging.error(f"HTTP server error: {e}")
    finally:
        writer.close()


async def start_http_server():
    server = await asyncio.start_server(handle_http_client, "0.0.0.0", HTTP_PORT)
    logging.info(f"Web UI & Telegram Auth portal running at http://localhost:{HTTP_PORT}")
    async with server:
        await server.serve_forever()


async def model_refresh_loop():
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            engine.sync_and_reload()
        except Exception as e:
            logging.error(f"Model refresh failed: {e}")


async def main():
    engine.sync_and_reload()
    asyncio.create_task(start_http_server())
    asyncio.create_task(model_refresh_loop())

    session_files = sorted(glob.glob(os.path.join(SESSIONS_DIR, "*.session")))
    for path in session_files:
        await start_session_from_disk(path)

    # Keep daemon alive even if 0 sessions exist yet (waiting for web UI login)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())