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
    tokens = re.findall(r"\b\w\w+\b", cleaned)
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
    # Ignore outgoing messages and self-messages in Saved Messages
    if event.out or (event.is_private and event.sender_id == my_id):
      return

    raw_text = event.raw_text
    if not raw_text or len(raw_text.strip()) < 3:
      return

    prob, sparse = engine.predict(raw_text)
    sender = await event.get_sender()
    sender_name = (
        getattr(sender, "username", None)
        or getattr(sender, "first_name", None)
        or str(event.chat_id)
    )

    if prob >= 0.85 and sparse:
      logging.warning(
          f"[{account_label}] SPAM ({prob:.2%}) from {sender_name}:"
          f" {raw_text[:60]}"
      )

      # 1. Push anonymized sparse vector to Supabase for shared active learning
      supabase.table("flagged_spam").insert(
          {"sparse_tfidf": sparse, "processed": False}
      ).execute()

      # 2. Alert all iOS devices logged into this specific Telegram account
      await client.send_message(
          "me",
          f"**Spam Blocked ({prob:.1%})**\n"
          f"**From:** `{sender_name}`\n"
          f"**Snippet:** {raw_text[:200]}",
      )


async def start_single_account(session_path: str):
  account_label = os.path.splitext(os.path.basename(session_path))[0]
  client = TelegramClient(session_path, API_ID, API_HASH)
  await client.connect()

  if not await client.is_user_authorized():
    logging.error(
        f"[{account_label}] Session unauthorized or expired. Re-run"
        " add_account.py."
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
        f"No .session files found in {SESSIONS_DIR}. Run add_account.py first."
    )
    return

  tasks = [asyncio.create_task(model_refresh_loop())]
  for path in session_files:
    tasks.append(asyncio.create_task(start_single_account(path)))

  # Run all Telegram account listeners + model sync loop concurrently
  await asyncio.gather(*tasks)


if __name__ == "__main__":
  asyncio.run(main())