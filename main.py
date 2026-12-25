import io
import os
import re
import asyncio
import base64
import threading
import requests
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from telegram import (
    Update,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

from supabase import create_client
from config import TELEGRAM_BOT_TOKEN, ADMIN_USER_ID, MM_TZ, MYANMAR_WEEKDAYS
from database import supabase
from ai_engine import call_ai_with_3tier_fallback
from memory_manager import (
    save_chat_message,
    update_core_rule_version,
    edit_core_rule_line,
    delete_core_rule_line,
    get_core_rule_lines,
    get_skill_versions_summary,
    evolve_user_profile,
    recall_relevant_history,
)
import task_manager as _tm
from task_manager import (
    get_myanmar_calendar_context,
    smart_route_and_parse,
    handle_task_intent,
)
from group_news_search import (
    cleanup_old_group_messages,
    save_group_message,
    get_available_group_names,
    handle_group_query,
    generate_all_groups_summary,
    get_group_report,
    handle_news_command,
    perform_hybrid_web_search,
)
from livescore_tracker import analyze_livescore_query
from voice_handler import handle_voice_message
from github_ops import (
    handle_patch_command,
    handle_patch_callback,
    handle_upload_callback,
    getfile_command,
    handle_getfile_callback,
    handle_py_file_upload,
    notify_render_deploy_if_pending,
)

_PENDING_RULE_INPUT: dict[int, dict] = {}
_PENDING_FB_DRAFT_INPUT: dict[int, dict] = {}


def _tm_fn(name: str, default=None):
    fn = getattr(_tm, name, None)
    return fn if callable(fn) else default


def _compute_next_repeat_datetime(*args, **kwargs):
    fn = _tm_fn("_compute_next_repeat_datetime")
    return fn(*args, **kwargs) if fn else None


def _unpack_task_meta(*args, **kwargs):
    fn = _tm_fn("_unpack_task_meta")
    return fn(*args, **kwargs) if fn else (None, "general", "normal")


def _category_label_mm(*args, **kwargs):
    fn = _tm_fn("_category_label_mm")
    return fn(*args, **kwargs) if fn else "📌 အထွေထွေ"


def _priority_badge_mm(*args, **kwargs):
    fn = _tm_fn("_priority_badge_mm")
    return fn(*args, **kwargs) if fn else ""


def _is_health_or_family_task(*args, **kwargs):
    fn = _tm_fn("_is_health_or_family_task")
    return fn(*args, **kwargs) if fn else False


def cleanup_old_done_tasks(*args, **kwargs):
    fn = _tm_fn("cleanup_old_done_tasks")
    return fn(*args, **kwargs) if fn else 0


def format_myanmar_date_short(dt_obj=None):
    fn = _tm_fn("format_myanmar_date_short")
    if fn:
        return fn(dt_obj)
    now = dt_obj or datetime.now(MM_TZ)
    return now.strftime("%m-%d %H:%M")


async def send_smart_task_list(update: Update, context: ContextTypes.DEFAULT_TYPE, show_done: bool = False):
    fn = _tm_fn("send_smart_task_list")
    if fn:
        await fn(update, context, show_done=show_done)
        return
    fallback_fn = _tm_fn("get_formatted_tasks")
    txt = fallback_fn() if fallback_fn else handle_task_intent("task စာရင်း", {"intent": "TASK", "task_action": "LIST"})
    if update.message:
        await update.message.reply_text(txt)


async def handle_task_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    fn = _tm_fn("handle_task_callback")
    if fn:
        await fn(update, context)


async def consume_pending_task_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    fn = _tm_fn("consume_pending_task_input")
    if fn:
        return await fn(update, context)
    return False


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def _start_port_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


async def _send_long_message(target_msg, text: str, edit_first: bool = False):
    clean = (text or "").strip() or "မှတ်တမ်း မတွေ့ပါရှင်။"
    chunks = [clean[i:i + 3900] for i in range(0, len(clean), 3900)]
    for idx, chunk in enumerate(chunks):
        if idx == 0 and edit_first:
            try:
                await target_msg.edit_text(chunk)
                continue
            except Exception:
                pass
        await target_msg.reply_text(chunk)


async def _send_bot_long_message(bot, chat_id: int, text: str):
    clean = (text or "").strip() or "မှတ်တမ်း မတွေ့ပါရှင်။"
    for idx_c in range(0, len(clean), 3900):
        await bot.send_message(chat_id=chat_id, text=clean[idx_c:idx_c + 3900])


def _build_groups_keyboard(groups: list[str]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"📁 {g}", callback_data=f"grpsel:{i}")]
        for i, g in enumerate(groups)
    ]
    return InlineKeyboardMarkup(rows)


def _build_period_keyboard(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📅 Today", callback_data=f"{prefix}:today"),
            InlineKeyboardButton("📆 Yesterday", callback_data=f"{prefix}:yesterday"),
        ],
        [
            InlineKeyboardButton("🗓 This Week", callback_data=f"{prefix}:this_week"),
            InlineKeyboardButton("🗓 Last Week", callback_data=f"{prefix}:last_week"),
        ],
        [
            InlineKeyboardButton("🗃 This Month", callback_data=f"{prefix}:this_month"),
        ],
    ])


def _build_report_mode_keyboard(mode_prefix: str, back_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Summary", callback_data=f"{mode_prefix}:summary"),
            InlineKeyboardButton("👔 Management / UMG", callback_data=f"{mode_prefix}:mgmt"),
        ],
        [InlineKeyboardButton("⬅️ Back", callback_data=back_cb)],
    ])


def _build_skills_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📌 လက်ရှိ Rule", callback_data="rule:view")],
        [
            InlineKeyboardButton("✏️ ပြင်ရန်", callback_data="rule:edit_list"),
            InlineKeyboardButton("➕ အသစ်ထည့်ရန်", callback_data="rule:add_prompt"),
        ],
    ])


# --- Command Handlers ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    await update.message.reply_text(
        "မင်္ဂလာပါရှင်! သင်ဇာ (Thinzar) ရောက်ပါပြီ\n"
        "Task/Reminder မှတ်တာ၊ ပြင်တာ၊ ဖျက်တာ၊ မြန်မာပြက္ခဒိန် မေးတာ၊ Group မှတ်တမ်း/Summary ကြည့်တာ၊ "
        "သတင်းနဲ့ Web Search ရှာတာ၊ Voice message ပြောတာတွေကို သဘာဝကျကျ ပြောနိုင်ပါတယ်ရှင်\n\n"
        "Command များ:\n"
        "• /tasks — လက်ရှိ Task စာရင်း\n"
        "• /groups — Group ရွေးပြီး Report ထုတ်ရန်\n"
        "• /groupsummary — Group Summary (Today/Yesterday)\n"
        "• /news [local|intl] [topic] — ပြည်တွင်း/နိုင်ငံတကာ သတင်းအနှစ်ချုပ်\n"
        "• /skills — Core Rules (ကြည့်ရန် / ပြင်ရန် / အသစ်ထည့်ရန်)\n"
        "• /patch <file> — GitHub ဖိုင် patch လုပ်ရန်\n"
        "• /getfile — GitHub ဖိုင်ဆွဲချရန်"
    )


async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    await send_smart_task_list(update, context, show_done=False)


async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    summary_text = handle_news_command(update.message.text or "/news")
    await update.message.reply_text(summary_text)


async def livescore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    q = update.message.text or "/livescore"
    res_txt = await asyncio.to_thread(analyze_livescore_query, q)
    await _send_long_message(update.message, res_txt)


def _get_sports_db():
    sp_url = os.getenv("SPORTS_SUPABASE_URL", "").strip()
    sp_key = (
        os.getenv("SPORTS_SUPABASE_SERVICE_ROLE_KEY", "").strip()
        or os.getenv("SPORTS_SUPABASE_KEY", "").strip()
    )
    return create_client(sp_url, sp_key) if (sp_url and sp_key) else supabase


def _parse_and_normalize_sports_body(body: str) -> tuple[str, str, str]:
    parts = [p.strip() for p in (body or "").split("|")]
    topic = parts[0] if parts and parts[0] else ""
    mode_raw = parts[1].lower() if len(parts) > 1 and parts[1] else "preview"
    mode_map = {
        "preview": "preview",
        "pre": "preview",
        "prev": "preview",
        "post": "post",
        "after": "post",
        "analysis": "post",
        "pm": "post",
        "postmatch": "post",
        "news": "news",
        "team": "news",
        "update": "news",
        "transfer": "transfers",
        "transfers": "transfers",
        "daily": "daily",
        "highlights": "daily",
        "debate": "debate",
        "predictions": "predictions",
        "prediction": "predictions",
        "predict": "predictions",
        "pred": "predictions",
        "picks": "predictions",
        "pick": "predictions",
        "odds": "predictions",
        "live": "live",
        "breaking": "breaking",
        "break": "breaking",
        "banter": "banter",
        "troll": "banter",
        "roast": "banter",
        "stir": "banter",
        "results_odds": "results_odds",
        "results": "results_odds",
        "odds_results": "results_odds",
    }
    mode = mode_map.get(mode_raw, "preview")

    plat_raw = parts[2].lower() if len(parts) > 2 and parts[2] else "facebook"
    first_plat = plat_raw.split(",")[0].strip()
    plat_map = {
        "fb": "facebook",
        "facebook": "facebook",
        "tt": "tiktok",
        "tiktok": "tiktok",
        "yt": "youtube",
        "youtube": "youtube",
    }
    single_platform = plat_map.get(first_plat, "facebook")
    return topic, mode, single_platform


async def _enqueue_sports_job(user_id: int, body: str) -> tuple[bool, str]:
    topic, mode, single_platform = _parse_and_normalize_sports_body(body)
    if not topic:
        return False, "⚠️ Topic သို့မဟုတ် အသင်း/ပွဲစဉ် အမည် ထည့်ပေးပါရှင်။"
    sports_db = _get_sports_db()
    try:
        res = await asyncio.to_thread(
            lambda: sports_db.table("sports_media_jobs").insert({
                "requested_by": user_id,
                "topic": topic,
                "platforms": [single_platform],
                "job_type": mode,
                "status": "queued",
                "updated_at": datetime.now(MM_TZ).isoformat(),
            }).execute()
        )
        job_id = (res.data or [{}])[0].get("id")
        return True, (
            f"⚽ Sports Media Job #{job_id} ကို Queue ထဲ ထည့်ပေးလိုက်ပါပြီရှင်\n"
            f"• Topic: {topic}\n"
            f"• Mode: {mode}\n"
            f"• Platform: {single_platform}"
        )
    except Exception as e:
        return False, f"❌ Job ထည့်ရာမှာ အဆင်မပြေပါရှင်: {e}"


def _dispatch_sports_worker_gh() -> tuple[bool, str]:
    token = (os.getenv("GH_PAT") or os.getenv("GITHUB_TOKEN") or "").strip()
    repo = (os.getenv("GITHUB_REPOSITORY") or "coaung84-boop/my-telegram-agent").strip()
    if not token:
        return False, "GH_PAT missing"
    try:
        r = requests.post(
            f"https://api.github.com/repos/{repo}/actions/workflows/sports_worker.yml/dispatches",
            headers={
                "Authorization": f"Bearer {token}",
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


def _build_sports_format_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📋 Preview (EPL)", callback_data="sports_quick:Premier League today | preview | fb"),
            InlineKeyboardButton("🎯 Predictions (EPL)", callback_data="sports_quick:Premier League today | predictions | fb"),
        ],
        [
            InlineKeyboardButton("📊 Results & Odds", callback_data="sports_quick:Premier League La Liga Serie A Bundesliga Ligue 1 | results_odds | fb"),
            InlineKeyboardButton("📰 News", callback_data="sports_quick:Premier League | news | fb"),
        ],
        [
            InlineKeyboardButton("🔄 Transfers", callback_data="sports_quick:football transfer news | transfers | fb"),
            InlineKeyboardButton("🚨 Breaking", callback_data="sports_quick:football transfer injury manager | breaking | fb"),
        ],
        [
            InlineKeyboardButton("⚽ Bundesliga", callback_data="sports_quick:Bundesliga today | predictions | fb"),
            InlineKeyboardButton("⚽ La Liga", callback_data="sports_quick:La Liga today | predictions | fb"),
            InlineKeyboardButton("⚽ Serie A", callback_data="sports_quick:Serie A today | predictions | fb"),
        ],
        [
            InlineKeyboardButton("▶️ Run Worker Now", callback_data="sports_quick:__RUN_ONLY__"),
        ],
    ])

async def ffmpegcheck_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    import shutil
    import subprocess

    ff_path = shutil.which("ffmpeg")
    if not ff_path:
        await update.message.reply_text("⚠️ `ffmpeg` not found in environment (PATH).")
        return
    try:
        proc = await asyncio.to_thread(
            lambda: subprocess.run(["ffmpeg", "-version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        )
        first_line = (proc.stdout or proc.stderr or "").splitlines()[0] if (proc.stdout or proc.stderr) else "ffmpeg available"
    except Exception as e:
        first_line = f"version check error: {e}"
    await update.message.reply_text(f"✅ `ffmpeg` found: `{ff_path}`\n• {first_line}")


async def highlights_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    raw = (update.message.text or "").strip()
    arg = raw.split(None, 1)[1].strip() if len(raw.split(None, 1)) > 1 else ""
    if not arg:
        await update.message.reply_text(
            "🎬 <b>Highlights Usage</b>\n"
            "• <code>/highlights https://dasfootball.com/match/...</code>\n"
            "• <code>/highlights Hull City vs Tottenham</code>\n"
            "• <code>/highlights Liverpool | Custom Caption</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="upload_video")
    wait_msg = await update.message.reply_text("⏳ Highlight ရှာဖွေ/ပြင်ဆင်နေပါတယ်ရှင်...")

    parts = [p.strip() for p in arg.split("|")]
    target = parts[0]
    custom_cap = parts[1] if len(parts) > 1 else ""

    try:
        from sports_highlights import (
            send_highlight_by_query_stateless,
            send_highlight_from_page_stateless,
        )

        if target.startswith("http"):
            ok, info = await asyncio.to_thread(
                send_highlight_from_page_stateless,
                page_url=target,
                caption=custom_cap,
                bot_token=TELEGRAM_BOT_TOKEN,
            )
        else:
            ok, info = await asyncio.to_thread(
                send_highlight_by_query_stateless,
                query=target,
                caption=custom_cap,
                bot_token=TELEGRAM_BOT_TOKEN,
            )
        status_txt = f"✅ {info}" if ok else f"⚠️ {info}"
    except Exception as e:
        status_txt = f"❌ Highlight error: {type(e).__name__}: {str(e)[:220]}"

    try:
        await wait_msg.edit_text(status_txt)
    except Exception:
        await update.message.reply_text(status_txt)


async def results_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    raw = (update.message.text or "").strip()
    arg = raw.split(None, 1)[1].strip() if len(raw.split(None, 1)) > 1 else ""
    topic = arg or "Premier League La Liga Serie A Bundesliga Ligue 1 Champions League Europa League Conference League"
    ok, msg = await _enqueue_sports_job(update.effective_user.id, f"{topic} | results_odds | fb")
    await update.message.reply_text(msg)


async def sports_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    raw = (update.message.text or "").strip()
    body = raw.split(None, 1)[1].strip() if len(raw.split(None, 1)) > 1 else ""
    if not body:
        help_html = (
            "⚽ <b>Sports Media Command Formats</b>\n"
            "(စာသားကို တစ်ချက်နှိပ်ပြီး Copy ကူးနိုင်ပါသည်)\n\n"
            "1️⃣ <b>ပွဲစဉ်စုံ ခန့်မှန်းချက် (Predictions):</b>\n"
            "<code>/sports Premier League today | predictions | fb</code>\n"
            "<code>/sports Premier League tomorrow | predictions | fb</code>\n\n"
            "2️⃣ <b>ပွဲကြိုသုံးသပ်ချက် အကျယ် (Preview):</b>\n"
            "<code>/sports Chelsea vs Arsenal | preview | fb</code>\n\n"
            "3️⃣ <b>တိုက်ရိုက် Live Update (In-Place Auto-Edit):</b>\n"
            "<code>/sports Chelsea vs Arsenal | live | fb</code>\n\n"
            "4️⃣ <b>ပွဲပြီးသုံးသပ်ချက် (Post-Match):</b>\n"
            "<code>/sports Chelsea vs Arsenal | post | fb</code>\n\n"
            "5️⃣ <b>ပွဲဆူ Banter / Troll Style:</b>\n"
            "<code>/sports Manchester United | banter | fb</code>\n\n"
            "6️⃣ <b>သတင်း / အပြောင်းအရွှေ့ / Debate:</b>\n"
            "<code>/sports Chelsea | news | fb</code>\n"
            "<code>/sports Chelsea | transfers | fb</code>\n"
            "<code>/sports Chelsea vs Arsenal | debate | fb</code>\n"
            "<code>/sports Premier League | breaking | fb</code>"
        )
        await update.message.reply_text(
            help_html,
            parse_mode=ParseMode.HTML,
            reply_markup=_build_sports_format_keyboard(),
        )
        return

    ok, msg = await _enqueue_sports_job(update.effective_user.id, body)
    if not ok:
        await update.message.reply_text(msg)
        return

    _q_msg = await update.message.reply_text(msg)

    async def _del_q(_m):
        await asyncio.sleep(3)
        try:
            await _m.delete()
        except Exception:
            pass

    asyncio.create_task(_del_q(_q_msg))


def _build_fb_draft_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Publish Now", callback_data=f"fbpub:now:{job_id}"),
            InlineKeyboardButton("✏️ Edit Text", callback_data=f"fbpub:edit:{job_id}"),
        ],
        [
            InlineKeyboardButton("🕒 Schedule", callback_data=f"fbpub:sched:{job_id}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"fbpub:cancel:{job_id}"),
        ],
    ])


def _decode_draft_photo_bytes(row: dict | None) -> bytes | None:
    if not isinstance(row, dict):
        return None
    b64_val = (row.get("draft_photo_base64") or "").strip()
    if b64_val:
        try:
            raw = base64.b64decode(b64_val, validate=False)
            if raw:
                return raw
        except Exception:
            pass
    return None


def _publish_fb_page_now(message: str, photo_bytes: bytes | None = None) -> tuple[bool, str, str | None]:
    page_id = os.getenv("FB_PAGE_ID", "").strip()
    token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not page_id or not token:
        return False, "FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN missing", None
    try:
        if photo_bytes:
            r = requests.post(
                f"https://graph.facebook.com/v21.0/{page_id}/photos",
                data={"caption": message, "access_token": token},
                files={"source": ("post_image.jpg", io.BytesIO(photo_bytes), "image/jpeg")},
                timeout=30,
            )
        else:
            r = requests.post(
                f"https://graph.facebook.com/v21.0/{page_id}/feed",
                data={"message": message, "access_token": token},
                timeout=20,
            )
        data = r.json() if r.text else {}
        post_id = data.get("post_id") or data.get("id")
        if r.status_code == 200 and post_id:
            return True, f"FB Post ID: {post_id}", str(post_id)
        return False, f"FB HTTP {r.status_code}: {r.text[:200]}", None
    except Exception as e:
        return False, str(e), None

def _parse_schedule_time_mm(raw_txt: str) -> datetime | None:
    s = (raw_txt or "").strip().lower()
    now_mm = datetime.now(MM_TZ)
    m_min = re.fullmatch(r"\+?(\d+)\s*m(?:in)?", s)
    if m_min:
        return now_mm + timedelta(minutes=int(m_min.group(1)))
    m_hr = re.fullmatch(r"\+?(\d+)\s*h(?:r|our)?", s)
    if m_hr:
        return now_mm + timedelta(hours=int(m_hr.group(1)))
    for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=MM_TZ)
        except ValueError:
            continue
    return None


async def _consume_pending_fb_draft_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not update.message or not update.effective_user:
        return False
    uid = update.effective_user.id
    if str(uid) != str(ADMIN_USER_ID) or uid not in _PENDING_FB_DRAFT_INPUT:
        return False
    txt = (update.message.text or "").strip()
    if not txt:
        return False

    pending = _PENDING_FB_DRAFT_INPUT.pop(uid)
    action = pending.get("action")
    job_id = pending.get("job_id")
    sports_db = _get_sports_db()

    if action == "edit":
        await asyncio.to_thread(
            lambda: sports_db.table("sports_media_jobs").update({
                "draft_message": txt,
                "output_facebook": txt,
                "status": "pending_approval",
                "updated_at": datetime.now(MM_TZ).isoformat(),
            }).eq("id", job_id).execute()
        )
        await update.message.reply_text(
            f"✅ Draft #{job_id} ကို ပြင်ဆင်ပြီးပါပြီရှင်။ Confirm / Schedule လုပ်ပါရှင်:",
            reply_markup=_build_fb_draft_keyboard(job_id),
        )
        return True

    if action == "sched_custom":
        dt_mm = _parse_schedule_time_mm(txt)
        if not dt_mm:
            _PENDING_FB_DRAFT_INPUT[uid] = pending
            await update.message.reply_text(
                "⚠️ Format မှားနေပါတယ်ရှင်။ `2026-12-13 21:30` သို့မဟုတ် `+30m` / `+2h` ပုံစံနဲ့ ရိုက်ပို့ပေးပါရှင်။"
            )
            return True
        await asyncio.to_thread(
            lambda: sports_db.table("sports_media_jobs").update({
                "status": "scheduled",
                "scheduled_at": dt_mm.isoformat(),
                "updated_at": datetime.now(MM_TZ).isoformat(),
            }).eq("id", job_id).execute()
        )
        await update.message.reply_text(
            f"🕒 Job #{job_id} ကို `{dt_mm.strftime('%Y-%m-%d %H:%M MMT')}` မှာ တင်ဖို့ Schedule လုပ်ပြီးပါပြီရှင်။"
        )
        return True

    return False


async def handle_fbpub_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return
    uid = query.from_user.id
    if str(uid) != str(ADMIN_USER_ID):
        await query.answer()
        return
    data = query.data or ""
    parts = data.split(":")
    if len(parts) < 3 or parts[0] != "fbpub":
        return
    try:
        await query.answer()
    except Exception:
        pass

    sub_act = parts[1]
    try:
        job_id = int(parts[2])
    except ValueError:
        return

    sports_db = _get_sports_db()
    res = await asyncio.to_thread(
        lambda: sports_db.table("sports_media_jobs").select("*").eq("id", job_id).limit(1).execute()
    )
    row = (res.data or [{}])[0]
    if not row:
        await query.message.reply_text(f"⚠️ Job #{job_id} မတွေ့ပါရှင်။")
        return

    if sub_act == "now":
        msg_txt = (row.get("draft_message") or row.get("output_facebook") or "").strip()
        photo_bytes = _decode_draft_photo_bytes(row)
        ok_fb, info_fb, post_id = await asyncio.to_thread(_publish_fb_page_now, msg_txt, photo_bytes)
        if ok_fb:
            await asyncio.to_thread(
                lambda: sports_db.table("sports_media_jobs").update({
                    "status": "published",
                    "fb_post_id": post_id,
                    "delivered": True,
                    "updated_at": datetime.now(MM_TZ).isoformat(),
                }).eq("id", job_id).execute()
            )
            await query.message.reply_text(f"✅ Facebook Page ပေါ် တင်ပြီးပါပြီရှင်! (Job #{job_id} · {info_fb})")
        else:
            await query.message.reply_text(f"❌ Facebook Publish မအောင်မြင်ပါရှင်: {info_fb}")
        return

    if sub_act == "edit":
        _PENDING_FB_DRAFT_INPUT[uid] = {"action": "edit", "job_id": job_id}
        await query.message.reply_text(
            f"✏️ Job #{job_id} အတွက် ပြင်ဆင်ထားတဲ့ စာသားပေးပါရှင်။"
        )
        return

    if sub_act == "sched":
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("+30 Min", callback_data=f"fbpub:smin:{job_id}:30"),
                InlineKeyboardButton("+1 Hour", callback_data=f"fbpub:smin:{job_id}:60"),
                InlineKeyboardButton("+2 Hours", callback_data=f"fbpub:smin:{job_id}:120"),
            ],
            [
                InlineKeyboardButton("⌨️ Custom Time (MMT)", callback_data=f"fbpub:scust:{job_id}"),
            ],
        ])
        await query.message.reply_text(
            f"🕒 Job #{job_id} ကို ဘယ်အချိန်မှာ တင်ချင်လဲ ရွေးပါရှင် (MMT +06:30):",
            reply_markup=kb,
        )
        return

    if sub_act == "smin" and len(parts) >= 4:
        try:
            mins = int(parts[3])
        except ValueError:
            return
        target_dt = datetime.now(MM_TZ) + timedelta(minutes=mins)
        await asyncio.to_thread(
            lambda: sports_db.table("sports_media_jobs").update({
                "status": "scheduled",
                "scheduled_at": target_dt.isoformat(),
                "updated_at": datetime.now(MM_TZ).isoformat(),
            }).eq("id", job_id).execute()
        )
        await query.message.reply_text(
            f"🕒 Job #{job_id} ကို `{target_dt.strftime('%Y-%m-%d %H:%M MMT')}` မှာ တင်ဖို့ Schedule လုပ်ပြီးပါပြီရှင်။"
        )
        return

    if sub_act == "scust":
        _PENDING_FB_DRAFT_INPUT[uid] = {"action": "sched_custom", "job_id": job_id}
        await query.message.reply_text(
            f"⌨️ Job #{job_id} တင်လိုသည့် ရက်/အချိန် (MMT) ကို `YYYY-MM-DD HH:MM` (ဥပမာ `2026-12-13 21:00`) ပုံစံနဲ့ ရိုက်ပို့ပေးပါရှင်။"
        )
        return

    if sub_act == "cancel":
        await asyncio.to_thread(
            lambda: sports_db.table("sports_media_jobs").update({
                "status": "cancelled",
                "updated_at": datetime.now(MM_TZ).isoformat(),
            }).eq("id", job_id).execute()
        )
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text(f"🗑 Job #{job_id} Draft ကို Cancel လုပ်လိုက်ပါပြီရှင်။")


async def handle_sports_quick_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return
    if query.from_user.id != ADMIN_USER_ID:
        await query.answer()
        return
    data = query.data or ""
    if not data.startswith("sports_quick:"):
        return
    try:
        await query.answer()
    except Exception:
        pass

    body = data.split(":", 1)[1].strip()
    if body == "__RUN_ONLY__":
        ok_d, info_d = await asyncio.to_thread(_dispatch_sports_worker_gh)
        txt = "✅ Sports Worker စတင်ခိုင်းပြီးပါပြီ။" if ok_d else f"❌ Dispatch fail: {info_d}"
        await query.message.reply_text(txt)
        return

    ok, msg = await _enqueue_sports_job(query.from_user.id, body)
    ok_d, info_d = await asyncio.to_thread(_dispatch_sports_worker_gh)
    dispatch_line = "✅ Worker နှိုးပြီးပါပြီ။" if ok_d else f"⚠️ Queue ဝင်ပေမဲ့ Worker မနှိုးရသေးပါ ({info_d})"
    await query.message.reply_text(f"{msg}\n{dispatch_line}" if ok else msg)
    
async def skills_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    await update.message.reply_text(
        "⚙️ Core Rules စီမံရန် ရွေးချယ်ပါရှင်:",
        reply_markup=_build_skills_menu_keyboard(),
    )


async def setrule_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    raw = (update.message.text or "").strip()
    parts = raw.split(maxsplit=1)
    rule_text = parts[1].strip() if len(parts) > 1 else ""
    if not rule_text:
        await update.message.reply_text(
            "⚙️ Core Rules စီမံရန် ရွေးချယ်ပါရှင်:",
            reply_markup=_build_skills_menu_keyboard(),
        )
        return
    msg = update_core_rule_version(update.effective_user.id, rule_text, note=f"/setrule: {rule_text[:60]}")
    await update.message.reply_text(msg)


async def handle_rule_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return
    user_id = query.from_user.id
    if user_id != ADMIN_USER_ID:
        await query.answer()
        return

    data = query.data or ""
    await query.answer()

    if data == "rule:menu":
        _PENDING_RULE_INPUT.pop(user_id, None)
        await query.message.edit_text(
            "⚙️ Core Rules စီမံရန် ရွေးချယ်ပါရှင်:",
            reply_markup=_build_skills_menu_keyboard(),
        )
        return

    if data == "rule:view":
        summary = get_skill_versions_summary(user_id)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="rule:menu")]])
        await query.message.edit_text(summary, reply_markup=kb)
        return

    if data == "rule:add_prompt":
        _PENDING_RULE_INPUT[user_id] = {"mode": "add"}
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="rule:menu")]])
        await query.message.edit_text(
            "➕ ထည့်လိုသည့် Core Rule အသစ်ကို စာရိုက်ပို့ပေးပါရှင်:",
            reply_markup=kb,
        )
        return

    if data == "rule:edit_list":
        rule_lines = get_core_rule_lines(user_id)
        rows = []
        for idx, r_txt in enumerate(rule_lines):
            short_txt = r_txt[:34] + ("..." if len(r_txt) > 34 else "")
            rows.append([InlineKeyboardButton(f"{idx + 1}. {short_txt}", callback_data=f"rule:pick:{idx}")])
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="rule:menu")])
        await query.message.edit_text(
            "✏️ ပြင်ဆင်/ဖျက်လိုသည့် Rule ကို ရွေးပါရှင်:",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("rule:pick:"):
        try:
            idx = int(data.split(":", 2)[2])
        except ValueError:
            return
        rule_lines = get_core_rule_lines(user_id)
        if not (0 <= idx < len(rule_lines)):
            return
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✏️ ပြင်မယ်", callback_data=f"rule:do_edit:{idx}"),
                InlineKeyboardButton("🗑 ဖျက်မယ်", callback_data=f"rule:do_del:{idx}"),
            ],
            [InlineKeyboardButton("⬅️ Back", callback_data="rule:edit_list")],
        ])
        await query.message.edit_text(
            f"📌 Rule #{idx + 1}:\n{rule_lines[idx]}\n\nဘာလုပ်ချင်လဲ ရွေးပါရှင်:",
            reply_markup=kb,
        )
        return

    if data.startswith("rule:do_edit:"):
        try:
            idx = int(data.split(":", 2)[2])
        except ValueError:
            return
        rule_lines = get_core_rule_lines(user_id)
        if not (0 <= idx < len(rule_lines)):
            return
        _PENDING_RULE_INPUT[user_id] = {"mode": "edit", "index": idx}
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data=f"rule:pick:{idx}")]])
        await query.message.edit_text(
            f"✏️ Rule #{idx + 1} လက်ရှိစာသား:\n{rule_lines[idx]}\n\nအသစ်ပြင်လိုသည့် Rule စာသားကို ရိုက်ပို့ပေးပါရှင်:",
            reply_markup=kb,
        )
        return

    if data.startswith("rule:do_del:"):
        try:
            idx = int(data.split(":", 2)[2])
        except ValueError:
            return
        res_msg = delete_core_rule_line(user_id, idx)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Rule Menu", callback_data="rule:menu")]])
        await query.message.edit_text(res_msg, reply_markup=kb)
        return


async def groups_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    groups = get_available_group_names()
    if not groups:
        await update.message.reply_text("လက်ရှိ မှတ်တမ်းရှိတဲ့ Group စာရင်း မတွေ့သေးပါဘူးရှင်။")
        return
    await update.message.reply_text(
        "📌 ကြည့်လိုသည့် Group ကို ရွေးပါရှင်:",
        reply_markup=_build_groups_keyboard(groups),
    )


async def groupsummary_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    await update.message.reply_text(
        "📊 Group Summary ကြည့်လိုသည့် Period ကို ရွေးပါရှင်:",
        reply_markup=_build_period_keyboard("gsper"),
    )


async def handle_groupsummary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return
    if query.from_user.id != ADMIN_USER_ID:
        await query.answer()
        return
    data = query.data or ""
    try:
        await query.answer()
    except Exception:
        pass

    if data.startswith("grpsel:"):
        raw_idx = data.split(":", 1)[1].strip()
        try:
            idx = int(raw_idx)
        except ValueError:
            await query.message.reply_text("⚠️ Group index မှားနေပါတယ်ရှင်။")
            return
        groups = get_available_group_names()
        if not (0 <= idx < len(groups)):
            await query.message.reply_text("⚠️ Group list ပြောင်းသွားပါတယ်၊ /groups ကို ပြန်ခေါ်ပါရှင်။")
            return
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📅 Today", callback_data=f"grpper:{idx}:today"),
                InlineKeyboardButton("📆 Yesterday", callback_data=f"grpper:{idx}:yesterday"),
            ],
            [
                InlineKeyboardButton("🗓 This Week", callback_data=f"grpper:{idx}:this_week"),
                InlineKeyboardButton("🗓 Last Week", callback_data=f"grpper:{idx}:last_week"),
            ],
            [
                InlineKeyboardButton("🗃 This Month", callback_data=f"grpper:{idx}:this_month"),
            ],
            [
                InlineKeyboardButton("⬅️ Back to Groups", callback_data="grpback"),
            ],
        ])
        await query.message.reply_text(
            f"📁 Group: {groups[idx]}\nကြည့်လိုသည့် Period ကို ရွေးပါရှင်:",
            reply_markup=kb,
        )
        return

    if data == "grpallper":
        kb_rows = _build_period_keyboard("grpper:all").inline_keyboard + [
            [InlineKeyboardButton("⬅️ Back to Groups", callback_data="grpsel:all")]
        ]
        await query.message.edit_text(
            "🌐 Group: All Groups\nကြည့်လိုသည့် Period ကို ရွေးပါရှင်:",
            reply_markup=InlineKeyboardMarkup(kb_rows),
        )
        return

    if data == "grpback":
        groups = get_available_group_names()
        if not groups:
            await query.message.edit_text("လက်ရှိ မှတ်တမ်းရှိတဲ့ Group စာရင်း မတွေ့သေးပါဘူးရှင်။")
            return
        await query.message.edit_text(
            "📌 ကြည့်လိုသည့် Group ကို ရွေးပါရှင်:",
            reply_markup=_build_groups_keyboard(groups),
        )
        return

    if data.startswith("grpper:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, idx_s, period = parts
        try:
            idx = int(idx_s)
        except ValueError:
            return
        groups = get_available_group_names()
        if not (0 <= idx < len(groups)):
            return
        period_q = {
            "today": "today",
            "yesterday": "yesterday",
            "this_week": "this week",
            "last_week": "last week",
            "this_month": "this month",
        }.get(period, "today")
        await context.bot.send_chat_action(chat_id=query.message.chat.id, action="typing")
        wait_msg = await query.message.reply_text("⏳ Report ပြင်ဆင်နေပါတယ်ရှင်...")
        try:
            rep = await asyncio.to_thread(
                get_group_report,
                exact_group_name=groups[idx],
                day_mode=period_q,
                user_query=f"{groups[idx]} {period_q} report",
            )
        except Exception as e:
            rep = f"⚠️ Report ထုတ်ရာမှာ အမှားတစ်ခု ဖြစ်သွားပါတယ်: {e}"
        await _send_long_message(wait_msg, rep, edit_first=True)
        return

    if data.startswith("gsper:"):
        period = data.split(":", 1)[1].strip().lower()
        kb = _build_report_mode_keyboard(f"gsmode:{period}", "gsback")
        await query.message.edit_text(
            f"🗓 Period: {period.replace('_', ' ').title()}\nReport အမျိုးအစားကို ရွေးပါရှင်:",
            reply_markup=kb,
        )
        return

    if data == "gsback":
        await query.message.edit_text(
            "📊 Group Summary ကြည့်လိုသည့် Period ကို ရွေးပါရှင်:",
            reply_markup=_build_period_keyboard("gsper"),
        )
        return

    if data.startswith("gsmode:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, period, report_mode = parts
        period_q = {
            "today": "today",
            "yesterday": "yesterday",
            "this_week": "this week",
            "last_week": "last week",
            "this_month": "this month",
        }.get(period, "today")
        await context.bot.send_chat_action(chat_id=query.message.chat.id, action="typing")
        wait_msg = await query.message.reply_text("⏳ Group Summary ပြင်ဆင်နေပါတယ်ရှင်...")
        try:
            if report_mode == "mgmt":
                summary_text = await asyncio.to_thread(
                    get_group_report,
                    exact_group_name=None,
                    day_mode=period_q,
                    user_query=f"All groups {period_q} management report for AGM and UMG",
                )
            else:
                summary_text = await asyncio.to_thread(generate_all_groups_summary, period_q)
        except Exception as e:
            summary_text = f"⚠️ Summary ထုတ်ရာမှာ အမှားတစ်ခု ဖြစ်သွားပါတယ်: {e}"
        await _send_long_message(wait_msg, summary_text, edit_first=True)
        return


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    await update.message.reply_text(
        "📋 Command Menu:\n"
        "• /tasks — လက်ရှိ Task စာရင်း\n"
        "• /groups — Group ရွေးပြီး Report ထုတ်ရန်\n"
        "• /groupsummary — Group Summary (Today/Yesterday)\n"
        "• /news — သတင်းအနှစ်ချုပ်\n"
        "• /skills — Core Rules (ကြည့်ရန် / ပြင်ရန် / အသစ်ထည့်ရန်)\n"
        "• /patch — GitHub ဖိုင် patch လုပ်ရန်\n"
        "• /getfile — GitHub ဖိုင်ဆွဲချရန်"
    )


# --- Background Reminder Loop ---
async def reminder_loop(app):
    print("[reminder_loop] started", flush=True)
    last_logged_count = None
    last_log_ts = 0.0
    while True:
        try:
            if ADMIN_USER_ID:
                now_mm = datetime.now(MM_TZ)
                await asyncio.to_thread(cleanup_old_done_tasks)
                await asyncio.to_thread(cleanup_old_group_messages)

                res = await asyncio.to_thread(
                    lambda: supabase.table("tasks").select("*").eq("status", "pending").execute()
                )
                tasks = res.data or []
                cur_count = len(tasks)
                now_mono = asyncio.get_running_loop().time()
                if cur_count != last_logged_count or (now_mono - last_log_ts) >= 300:
                    print(f"[reminder_loop] now_mm={now_mm.strftime('%H:%M:%S')} pending_count={cur_count}", flush=True)
                    last_logged_count = cur_count
                    last_log_ts = now_mono
                for t in tasks:
                    rem_raw = t.get("due_at") or t.get("remind_at") or t.get("reminder_at")
                    if not rem_raw:
                        continue
                    if t.get("reminded") is True:
                        continue
                    try:
                        rem_dt = datetime.fromisoformat(str(rem_raw).replace("Z", "+00:00"))
                        rem_mm = rem_dt.replace(tzinfo=MM_TZ) if rem_dt.tzinfo is None else rem_dt.astimezone(MM_TZ)
                    except Exception:
                        continue

                    if rem_mm <= now_mm:
                        title = t.get("title", "Task")
                        clean_reason, cat, prio = _unpack_task_meta(t)
                        use_maung = (cat in ("health", "family")) or _is_health_or_family_task(title, clean_reason)
                        prefix = "မောင်ရေ — " if use_maung else ""
                        ending = "နော်" if use_maung else "ရှင်"

                        cat_lbl = _category_label_mm(cat)
                        prio_badge = _priority_badge_mm(prio)
                        badge_line = f"{cat_lbl}" + (f" · {prio_badge}" if prio_badge else "")
                        mm_cal_short = format_myanmar_date_short(rem_mm)

                        print(f"[Reminder Trigger] id={t.get('id')} title={title!r} rem_mm={rem_mm.isoformat()} now_mm={now_mm.isoformat()}")
                        low_title = f"{title} {clean_reason or ''}".lower()
                        query_text = f"{title} {clean_reason or ''}".strip()
                        is_all_summary = any(k in low_title for k in ("all groups summary", "all group summary", "groups summary"))
                        is_mgmt_report = any(k in low_title for k in ("management report", "umg report", "agm report", "management", "umg"))
                        is_single_or_any_report = ("group report" in low_title) or ("report" in low_title and "group" in low_title)
                        is_report_task = is_mgmt_report or is_all_summary or ("group summary" in low_title) or is_single_or_any_report

                        if is_report_task:
                            msg = f"📊 \"{title}\" အတွက် မှတ်တမ်းကို ပြင်ဆင်ပြီး ပို့ပေးလိုက်ပါပြီ{ending}\n🗓 {mm_cal_short}"
                            if clean_reason:
                                msg += f"\n📝 အကြောင်းရင်း — {clean_reason}"
                        else:
                            msg = f"⏰ {prefix}{title} အချိန်ရောက်ပြီ{ending}"

                        if is_mgmt_report:
                            try:
                                q_mgmt = f"{query_text} today management report for AGM and UMG".strip()
                                sum_txt = await asyncio.wait_for(
                                    asyncio.to_thread(
                                        get_group_report,
                                        exact_group_name=None,
                                        day_mode="today",
                                        user_query=q_mgmt,
                                    ),
                                    timeout=90,
                                )
                                msg += f"\n\n👔 Management / UMG Report\n{sum_txt or 'မှတ်တမ်း မတွေ့ပါရှင်။'}"
                            except Exception as e:
                                print(f"[Reminder Mgmt Report Error]: {e}")
                                msg += f"\n\n⚠️ Management / UMG report ထုတ်ရာမှာ အဆင်မပြေပါ: {e}"
                        elif is_all_summary or "group summary" in low_title:
                            try:
                                sum_txt = await asyncio.wait_for(
                                    asyncio.to_thread(generate_all_groups_summary, "today"),
                                    timeout=90,
                                )
                                msg += f"\n\n📊 All Groups Summary\n{sum_txt or 'မှတ်တမ်း မတွေ့ပါရှင်။'}"
                            except Exception as e:
                                print(f"[Reminder All Summary Error]: {e}")
                                msg += f"\n\n⚠️ Group summary ထုတ်ရာမှာ အဆင်မပြေပါ: {e}"
                        elif is_single_or_any_report:
                            try:
                                q_grp = f"{query_text} today report".strip()
                                print(f"[Reminder Calling get_group_report] q_grp={q_grp!r}")
                                sum_txt = await asyncio.wait_for(
                                    asyncio.to_thread(
                                        get_group_report,
                                        exact_group_name=None,
                                        day_mode="today",
                                        user_query=q_grp,
                                    ),
                                    timeout=90,
                                )
                                print(f"[Reminder get_group_report Done] len={len(sum_txt or '')}")
                                msg += f"\n\n📊 Group Report\n{sum_txt or 'မှတ်တမ်း မတွေ့ပါရှင်။'}"
                            except Exception as e:
                                print(f"[Reminder Group Report Error]: {type(e).name}: {e}")
                                msg += f"\n\n⚠️ Group report ထုတ်ရာမှာ အဆင်မပြေပါ ({type(e).name}): {e}"

                        rep_type = (t.get("repeat_type") or "once").strip().lower()
                        next_rem_dt = _compute_next_repeat_datetime(rem_mm, rep_type, now_mm)

                        if next_rem_dt:
                            await _send_bot_long_message(app.bot, ADMIN_USER_ID, msg)
                            try:
                                supabase.table("tasks").update({
                                    "due_at": next_rem_dt.isoformat(),
                                    "reminded": False,
                                    "updated_at": now_mm.isoformat(),
                                }).eq("id", t["id"]).execute()
                            except Exception as e_upd:
                                print(f"[Reminder Next Repeat Update Error]: {e_upd}")
                        else:
                            pass
                            sent_ok = False
                            for _attempt in range(3):
                                try:
                                    await _send_bot_long_message(app.bot, ADMIN_USER_ID, msg)
                                    sent_ok = True
                                    break
                                except Exception as e_send:
                                    print(f"[Reminder Send Retry {_attempt + 1} Error] id={t.get('id')}: {e_send}")
                                    await asyncio.sleep(2)
                            if sent_ok:
                                try:
                                    await asyncio.to_thread(
                                        lambda tid=t["id"], upd_ts=now_mm.isoformat(): supabase.table("tasks").update({
                                            "reminded": True,
                                            "updated_at": upd_ts,
                                        }).eq("id", tid).execute()
                                    )
                                except Exception as e_done_upd:
                                    print(f"[Reminder Mark Reminded Error]: {e_done_upd}", flush=True)

        except Exception as e:
            print(f"Reminder loop error: {e}")

        await asyncio.sleep(20)


# --- Message & Photo Handler ---
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return

    chat = update.effective_chat
    user = update.effective_user
    user_id = user.id if user else 0
    sender_name = (
        f"{user.first_name or ''} {user.last_name or ''}".strip()
        if user else "Member"
    ) or (user.username if user and user.username else "Member")

    if chat and chat.type in ("group", "supergroup"):
        chat_title = chat.title or f"Group {chat.id}"
        text_content = (update.message.text or update.message.caption or "").strip()

        if update.message.photo and not text_content:
            from group_news_search import _allow_group_media_ai
            if _allow_group_media_ai():
                try:
                    photo = update.message.photo[-1]
                    tg_file = await context.bot.get_file(photo.file_id)
                    img_bytes = await tg_file.download_as_bytearray()
                    caption_res = call_ai_with_3tier_fallback(
                        "ဤပုံထဲတွင် မြင်ရသော အဓိကအချက်အလက် သို့မဟုတ် စာသားကို မြန်မာဘာသာဖြင့် တိုတိုတုတ်တုတ် ဖော်ပြပါ။",
                        image_bytes=img_bytes,
                        mime_type="image/jpeg",
                    )
                    if caption_res and "ခဏအလုပ်များနေပါတယ်" not in caption_res:
                        text_content = f"[ဓာတ်ပုံ]: {caption_res}"
                    else:
                        text_content = "[ဓာတ်ပုံ ပေးပို့ခဲ့သည်]"
                except Exception:
                    text_content = "[ဓာတ်ပုံ ပေးပို့ခဲ့သည်]"
            else:
                text_content = "[ဓာတ်ပုံ ပေးပို့ခဲ့သည်]"
        elif update.message.document and not text_content:
            doc_name = update.message.document.file_name or "document"
            text_content = f"[ဖိုင်]: {doc_name}"

        if text_content:
            save_group_message(chat.id, chat_title, sender_name, text_content)
        return

    if user_id != ADMIN_USER_ID:
        return

    if update.message.document and await handle_py_file_upload(update, context):
        return

    if await consume_pending_task_input(update, context):
        return

    if await _consume_pending_fb_draft_input(update, context):
        return

    user_text = (update.message.text or update.message.caption or "").strip()
    image_bytes = None
    mime_type = None

    if update.message.photo:
        photo = update.message.photo[-1]
        tg_file = await context.bot.get_file(photo.file_id)
        image_bytes = await tg_file.download_as_bytearray()
        mime_type = "image/jpeg"
        if not user_text:
            user_text = "ဤပုံထဲက အချက်အလက်များကို ဖတ်ပြီး ရှင်းပြပေးပါရှင်"

    if not user_text and not image_bytes:
        return

    if user_id in _PENDING_RULE_INPUT and user_text and not image_bytes:
        pending_rule = _PENDING_RULE_INPUT.pop(user_id)
        mode = pending_rule.get("mode")
        if mode == "add":
            res_msg = update_core_rule_version(user_id, user_text, note=f"Add rule: {user_text[:60]}")
        elif mode == "edit":
            res_msg = edit_core_rule_line(user_id, int(pending_rule.get("index", -1)), user_text)
        else:
            res_msg = "လုပ်ဆောင်ချက် မသေချာပါဘူးရှင်"
        await update.message.reply_text(res_msg, reply_markup=_build_skills_menu_keyboard())
        return

    await context.bot.send_chat_action(chat_id=chat.id, action="typing")
    save_chat_message(user_id, "user", user_text)

    if image_bytes:
        history_ctx = recall_relevant_history(user_id, user_text, recent_limit=6, search_limit=6)
        cal_ctx = get_myanmar_calendar_context()
        prompt = f"""
Current Myanmar Calendar & Time:
{cal_ctx}

အသုံးပြုသူက ပုံတစ်ပုံ ပေးပို့ထားသည်။
Memory & User Context:
{history_ctx}

User Prompt: {user_text}

သင်ဇာ (Thinzar) အမည်ရှိ မြန်မာမိန်းကလေးဟန် AI Assistant အဖြစ် ပုံထဲမှ အချက်အလက်များကို တိကျစွာ ဖတ်ရှုဖြေဆိုပါ။
'မောင်' ဟု လုံးဝ မသုံးပါနှင့်။
"""
        reply = call_ai_with_3tier_fallback(prompt, image_bytes=image_bytes, mime_type=mime_type)
        save_chat_message(user_id, "assistant", reply)
        evolve_user_profile(user_id, user_text, reply)
        await update.message.reply_text(reply)
        return

    if re.search(r"\blivescore\b|လိုက်စကော", user_text, flags=re.IGNORECASE):
        reply = await asyncio.to_thread(analyze_livescore_query, user_text)
        cleaned_reply = re.sub(r"\s*\[(?:Verified|Deduced|Unverified)\]\s*", " ", reply or "", flags=re.IGNORECASE)
        cleaned_reply = re.sub(r"[ \t]+([။၊,.!?])", r"\1", cleaned_reply)
        cleaned_reply = re.sub(r"[ \t]{2,}", " ", cleaned_reply).strip()
        save_chat_message(user_id, "assistant", cleaned_reply)
        evolve_user_profile(user_id, user_text, cleaned_reply)
        await update.message.reply_text(cleaned_reply)
        return

    history_ctx = recall_relevant_history(user_id, user_text, recent_limit=8, search_limit=10)
    available_groups = get_available_group_names()
    route = smart_route_and_parse(
        user_text,
        available_groups,
        recent_ctx=history_ctx[-1400:],
        user_pref_ctx=history_ctx[:1000],
    )
    intent = route.get("intent", "GENERAL")

    if intent == "TASK":
        if (route.get("task_action") or "").upper() == "LIST":
            await send_smart_task_list(update, context, show_done=False)
            return
        reply = handle_task_intent(user_text, route)
    elif intent == "GROUP":
        reply = handle_group_query(user_text, route)
    elif intent == "WEB_SEARCH":
        search_q = route.get("search_query") or user_text
        eng_q = route.get("english_search_query")
        reply = perform_hybrid_web_search(search_q, english_query=eng_q, history_ctx=history_ctx)
    else:
        cal_ctx = get_myanmar_calendar_context()
        prompt = f"""
Current Myanmar Calendar & Time:
{cal_ctx}

Memory & User Context:
{history_ctx}

Latest User Message: "{user_text}"

ညွှန်ကြားချက်များ:
1. သင်ဇာ (Thinzar) အမည်ရှိ မြန်မာမိန်းကလေးဟန် ကိုယ်ပိုင် AI Assistant အဖြစ် သဘာဝကျကျ၊ ရင်းနှီးနွေးထွေးစွာ ဖြေဆိုပါ။
2. အကြံဉာဏ် / ရွေးချယ်စရာ / ဆုံးဖြတ်ချက် အကူအညီ တောင်းလျှင် အကျိုး/အပြစ်၊ လက်တွေ့အသုံးဝင်မှု နှင့် အကြံပြုချက်များကို ရှင်းရှင်းလင်းလင်း စဉ်းစားသုံးသပ် ဖြေဆိုပါ။
3. မြန်မာပြက္ခဒိန် / ဥပုသ် / ရက်ရာဇာ / ပြဿဒါး မေးလျှင် အထက်ပါ Calendar Context ကို အခြေခံ၍ တိကျစွာ ဖြေပါ။
4. အတိတ်မှတ်တမ်း / Profile နှင့် ပတ်သက်၍ မေးလျှင် Memory & User Context ထဲမှ အချက်အလက်များကို အခြေခံ၍ တိကျစွာ ဖြေပါ။
5. 'မောင်' ဟူသော အသုံးအနှုန်းကို ဆေးသောက်ရန် နှင့် မိသားစု/ကလေး Task/Reminder များမှလွဲ၍ အခြားနေရာများတွင် လုံးဝ မသုံးပါနှင့်။
"""
        reply = call_ai_with_3tier_fallback(prompt, prefer_external=True)

    cleaned_reply = re.sub(r"\s*\[(?:Verified|Deduced|Unverified)\]\s*", " ", reply or "", flags=re.IGNORECASE)
    cleaned_reply = re.sub(r"[ \t]+([။၊,.!?])", r"\1", cleaned_reply)
    cleaned_reply = re.sub(r"[ \t]{2,}", " ", cleaned_reply).strip()
    save_chat_message(user_id, "assistant", cleaned_reply)
    evolve_user_profile(user_id, user_text, cleaned_reply)
    await update.message.reply_text(cleaned_reply)


async def post_init(application):
    try:
        await application.bot.delete_my_commands(scope=BotCommandScopeDefault())
        await application.bot.delete_my_commands(scope=BotCommandScopeAllPrivateChats())
        await application.bot.delete_my_commands(scope=BotCommandScopeAllGroupChats())
        await application.bot.delete_my_commands(scope=BotCommandScopeAllChatAdministrators())
    except Exception as e:
        print(f"delete_my_commands error: {e}")

    try:
        await notify_render_deploy_if_pending(application)
    except Exception as e:
        print(f"notify_render_deploy_if_pending error: {e}")

    pass


_LAST_CONFLICT_EXIT_TS = 0.0


async def _on_error(update, context):
    global _LAST_CONFLICT_EXIT_TS
    try:
        err = getattr(context, "error", None)
        _m_et = re.search(r"'([^']+)'", str(type(err))) if err is not None else None
        err_type = _m_et.group(1) if _m_et else "UnknownError"
        err_str = f"{err_type}: {err}" if err is not None else "Unknown error"
        print(f"Telegram Bot Error: {err_str}", flush=True)

        if err is not None and "Conflict" in err_str:
            import time
            now = time.monotonic()
            if now - _LAST_CONFLICT_EXIT_TS > 45.0:
                _LAST_CONFLICT_EXIT_TS = now
                print("Telegram Conflict detected; waiting 12s before clean restart...", flush=True)
                await asyncio.sleep(12)
                os._exit(1)
            return

        if update and getattr(update, "effective_message", None):
            try:
                await update.effective_message.reply_text(
                    f"⚠️ ခဏအဆင်မပြေ ဖြစ်သွားပါတယ်ရှင် ({err_type})။ ထပ်စမ်းကြည့်ပေးပါဦးနော်။"
                )
            except Exception:
                pass
    except Exception as e_h:
        _m_eh = re.search(r"'([^']+)'", str(type(e_h)))
        print(f"_on_error fallback caught: {_m_eh.group(1) if _m_eh else 'Err'}: {e_h}", flush=True)


def _build_application():
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("menu", menu_command))
    app.add_handler(CommandHandler("tasks", tasks_command))
    app.add_handler(CommandHandler("groups", groups_command))
    app.add_handler(CommandHandler("groupsummary", groupsummary_command))
    app.add_handler(CommandHandler("news", news_command))
    app.add_handler(CommandHandler("livescore", livescore_command))
    app.add_handler(CommandHandler("results", results_command))
    app.add_handler(CommandHandler("highlights", highlights_command))
    app.add_handler(CommandHandler("ffmpegcheck", ffmpegcheck_command))
    app.add_handler(CommandHandler("sports", sports_command))
    app.add_handler(CallbackQueryHandler(handle_sports_quick_callback, pattern=r"^sports_quick:"))
    app.add_handler(CallbackQueryHandler(handle_fbpub_callback, pattern=r"^fbpub:"))
    app.add_handler(CommandHandler("skills", skills_command))
    app.add_handler(CommandHandler("setrule", setrule_command))
    app.add_handler(CommandHandler("patch", handle_patch_command))
    app.add_handler(CommandHandler("getfile", getfile_command))
    app.add_handler(CallbackQueryHandler(handle_getfile_callback, pattern=r"^getfile:"))
    app.add_handler(CallbackQueryHandler(handle_patch_callback, pattern=r"^patch(ok|no):"))
    app.add_handler(CallbackQueryHandler(handle_upload_callback, pattern=r"^up(ok|no):"))
    app.add_handler(CallbackQueryHandler(handle_rule_callback, pattern=r"^rule:"))
    app.add_handler(CallbackQueryHandler(handle_task_callback, pattern=r"^(tskview:|tskact:|tskquick:|tskpage:|tsknoop)"))
    app.add_handler(CallbackQueryHandler(
        handle_groupsummary_callback,
        pattern=r"^(gsper:|gsmode:|gsback|grpsel:|grpallper|grpper:|grpmode:|grpback)",
    ))

    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice_message))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO | filters.Document.ALL) & ~filters.COMMAND, handle_message))
    app.add_error_handler(_on_error)
    return app


async def _run_bot_async():
    app = _build_application()
    await app.initialize()
    try:
        await app.bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:
        print(f"delete_webhook error: {e}")
    await asyncio.sleep(3)
    await app.start()
    asyncio.create_task(reminder_loop(app))
    await app.updater.start_polling(drop_pending_updates=True)
    if ADMIN_USER_ID:
        try:
            now_str = datetime.now(MM_TZ).strftime("%Y-%m-%d %H:%M MMT")
            await app.bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=f"✅ Render Deployed Success!\nသင်ဇာ (Thinzar) Bot online ဖြစ်ပါပြီ။\n🕒 {now_str}",
            )
        except Exception as e:
            print(f"Deploy notify error: {e}")
    print("သင်ဇာ (Thinzar) Telegram Bot is running...")
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing.")

    _start_port_server()
    print("သင်ဇာ (Thinzar) Telegram Bot is starting...")
    asyncio.run(_run_bot_async())


if __name__ == "__main__":
    main()




























































































































