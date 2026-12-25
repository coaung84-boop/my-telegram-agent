import asyncio
import json
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Request
import requests
from telegram import Update

from config import TELEGRAM_BOT_TOKEN
from main import _build_application

WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
ADMIN_USER_ID = os.getenv("ADMIN_USER_ID", "").strip()
GH_PAT = (os.getenv("GH_PAT") or os.getenv("GITHUB_TOKEN") or "").strip()
GH_REPO = (os.getenv("GITHUB_REPOSITORY") or "coaung84-boop/my-telegram-agent").strip()

SP_URL = (os.getenv("SPORTS_SUPABASE_URL") or os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
SP_KEY = (
    os.getenv("SPORTS_SUPABASE_SERVICE_ROLE_KEY")
    or os.getenv("SPORTS_SUPABASE_KEY")
    or os.getenv("SUPABASE_KEY")
    or ""
).strip()

ptb_app = None
_bg_tasks: set[asyncio.Task] = set()


def _tg_call(method: str, payload: dict):
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
            json=payload,
            timeout=15,
        )
    except Exception as e:
        print(f"[webhook] tg {method} error: {e}", flush=True)


def _sports_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "📋 Preview", "callback_data": "spjob:preview"},
                {"text": "📰 News", "callback_data": "spjob:news"},
            ],
            [
                {"text": "📊 Results & Odds", "callback_data": "spjob:results_odds"},
                {"text": "🔴 Live", "callback_data": "spjob:live"},
            ],
            [
                {"text": "🚨 Breaking", "callback_data": "spjob:breaking"},
                {"text": "▶️ Run Worker Now", "callback_data": "spjob:run_only"},
            ],
        ]
    }


def _insert_sports_job(job_type: str, user_id: str) -> int | None:
    if not SP_URL or not SP_KEY:
        return None
    row = {
        "requested_by": int(user_id) if user_id.isdigit() else None,
        "topic": "Premier League La Liga Serie A Bundesliga Ligue 1 Champions League",
        "platforms": ["facebook"],
        "job_type": job_type,
        "status": "queued",
        "delivered": False,
    }
    row = {k: v for k, v in row.items() if v is not None}
    try:
        r = requests.post(
            f"{SP_URL}/rest/v1/sports_media_jobs",
            headers={
                "apikey": SP_KEY,
                "Authorization": f"Bearer {SP_KEY}",
                "Content-Type": "application/json",
                "Prefer": "return=representation",
            },
            json=row,
            timeout=15,
        )
        if r.status_code in (200, 201):
            data = r.json()
            if isinstance(data, list) and data:
                return data[0].get("id")
    except Exception as e:
        print(f"[webhook] insert sports job error: {e}", flush=True)
    return None


def _dispatch_sports_worker() -> tuple[bool, str]:
    if not GH_PAT:
        return False, "GH_PAT missing"
    try:
        r = requests.post(
            f"https://api.github.com/repos/{GH_REPO}/actions/workflows/sports_worker.yml/dispatches",
            headers={
                "Authorization": f"Bearer {GH_PAT}",
                "Accept": "application/vnd.github+json",
            },
            json={"ref": "main"},
            timeout=15,
        )
        if r.status_code in (200, 201, 204):
            return True, "dispatched"
        return False, f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)


async def _handle_sports_shortcuts(raw_body: dict) -> bool:
    msg = raw_body.get("message") or {}
    txt = (msg.get("text") or "").strip().lower()
    if txt.startswith("/sports"):
        chat_id = (msg.get("chat") or {}).get("id")
        if chat_id:
            _tg_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "⚽ ခိုင်းမယ့် Sports အလုပ်ကို ရွေးပါ:",
                    "reply_markup": _sports_keyboard(),
                },
            )
        return True

    cq = raw_body.get("callback_query") or {}
    data = (cq.get("data") or "").strip()
    if data.startswith("spjob:"):
        cq_id = cq.get("id")
        chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
        user_id = str((cq.get("from") or {}).get("id") or ADMIN_USER_ID)
        action = data.split(":", 1)[1].strip()

        job_id = None
        if action != "run_only":
            job_id = _insert_sports_job(action, user_id)

        ok, info = _dispatch_sports_worker()
        if cq_id:
            _tg_call("answerCallbackQuery", {"callback_query_id": cq_id, "text": "Queued!" if ok else info[:180]})
        if chat_id:
            job_txt = f"Job #{job_id} ({action}) " if job_id else f"({action}) "
            status_txt = "✅ Sports Worker စတင်ခိုင်းပြီးပါပြီ။" if ok else f"❌ Dispatch fail: {info}"
            _tg_call("sendMessage", {"chat_id": chat_id, "text": f"{job_txt}{status_txt}"})
        return True

    return False


async def _process_update_bg(raw_body: dict):
    global ptb_app
    try:
        if await _handle_sports_shortcuts(raw_body):
            return
        if not ptb_app:
            return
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
