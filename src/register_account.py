import asyncio
import os
import sys
from dotenv import load_dotenv
from telethon import TelegramClient, events

TELEGRAM_API_ID = int(os.environ["TELEGRAM_API_ID"])
TELEGRAM_API_HASH = os.environ["TELEGRAM_API_HASH"]
SESSIONS_DIR = '/opt/tg-spam-guard/sessions'

load_dotenv("/opt/tg-spam-guard/.env", override=True)

async def onboard(account_label: str):
  session_path = os.path.join(SESSIONS_DIR, f"{account_label}.session")
  client = TelegramClient(session_path, API_ID, API_HASH)
  await client.start()  # Prompts for phone number, Telegram OTP, and optional 2FA
  me = await client.get_me()
  print(
      f"Authenticated {me.first_name} (@{me.username}) -> saved to"
      f" {session_path}"
  )
  await client.disconnect()


if __name__ == "__main__":
  if len(sys.argv) != 2:
    print("Usage: python add_account.py <label_name>")
    sys.exit(1)
  asyncio.run(onboard(sys.argv[1]))