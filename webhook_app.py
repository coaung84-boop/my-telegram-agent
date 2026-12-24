import asyncio
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Request
from telegram import Update

from config import TELEGRAM_BOT_TOKEN
from main import _build_application

WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()

ptb_app = None
_bg_tasks: set[asyncio.Task] = set()


async def _process_update_bg(raw_body: dict):
    global ptb_app
    if not ptb_app:
        return
    try:
        update = Update.de_json(raw_body, ptb_app.bot)
        await ptb_app.process_update(update)
    except Exception as e:
        print(f"[webhook] process_update error: {e}", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global ptb_app
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing.")
    ptb_app = _build_application()
    await ptb_app.initialize()
    await ptb_app.start()
    print("[webhook_app] Telegram application started.", flush=True)
    try:
        yield
    finally:
        for t in list(_bg_tasks):
            t.cancel()
        if ptb_app:
            await ptb_app.stop()
            await ptb_app.shutdown()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    payload = await request.json()
    task = asyncio.create_task(_process_update_bg(payload))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return {"ok": True}
