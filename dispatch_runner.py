import asyncio
import json
import os
from telegram import Bot

from config import TELEGRAM_BOT_TOKEN, ADMIN_USER_ID
from database import supabase


async def _send_long(bot: Bot, chat_id: int, text: str):
    clean = (text or "").strip() or "Empty response."
    for i in range(0, len(clean), 3900):
        await bot.send_message(chat_id=chat_id, text=clean[i:i + 3900])


async def main():
    raw = os.getenv("PAYLOAD_JSON", "{}").strip() or "{}"
    payload = json.loads(raw)
    chat_id = int(payload.get("chat_id") or ADMIN_USER_ID)
    text = (payload.get("text") or "").strip()

    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

    bot = Bot(token=TELEGRAM_BOT_TOKEN)
    low = text.lower()

    if low in ("/ping", "ping"):
        await _send_long(bot, chat_id, "pong — GitHub Actions dispatch ok.")
        return

    if low.startswith("/tasks"):
        res = await asyncio.to_thread(
            lambda: supabase.table("tasks")
            .select("title,status,due_at")
            .eq("status", "pending")
            .limit(15)
            .execute()
        )
        rows = res.data or []
        if not rows:
            await _send_long(bot, chat_id, "Pending tasks မရှိပါ။")
            return
        lines = [f"• {r.get('title')} ({r.get('due_at') or '-'})" for r in rows]
        await _send_long(bot, chat_id, "Pending Tasks:\n" + "\n".join(lines))
        return

    await _send_long(bot, chat_id, f"Received: {text}\n(/ping နဲ့ /tasks ပံ့ပိုးထားပါတယ်)")


if __name__ == "__main__":
    asyncio.run(main())
