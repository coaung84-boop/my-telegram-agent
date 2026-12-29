import argparse
import asyncio
from datetime import datetime
from telegram import Bot

from config import TELEGRAM_BOT_TOKEN, ADMIN_USER_ID, MM_TZ
from database import supabase
from group_news_search import cleanup_old_group_messages, generate_all_groups_summary, get_group_report
from task_manager import (
    cleanup_old_done_tasks,
    format_myanmar_date_short,
    _compute_next_repeat_datetime,
    _is_health_or_family_task,
    _unpack_task_meta,
)


async def _send_bot_long_message(bot: Bot, chat_id: int, text: str):
    clean = (text or "").strip() or "မှတ်တမ်း မတွေ့ပါရှင်။"
    for idx in range(0, len(clean), 3900):
        await bot.send_message(chat_id=chat_id, text=clean[idx:idx + 3900])


async def run_once():
    if not TELEGRAM_BOT_TOKEN or not ADMIN_USER_ID:
        print("[reminder_worker] Missing TELEGRAM_BOT_TOKEN or ADMIN_USER_ID", flush=True)
        return

    now_mm = datetime.now(MM_TZ)
    await asyncio.to_thread(cleanup_old_done_tasks)
    await asyncio.to_thread(cleanup_old_group_messages)

    res = await asyncio.to_thread(
        lambda: supabase.table("tasks").select("*").eq("status", "pending").execute()
    )
    tasks = res.data or []
    print(f"[reminder_worker] now_mm={now_mm.isoformat()} pending={len(tasks)}", flush=True)

    bot = Bot(token=TELEGRAM_BOT_TOKEN)
    sent_count = 0
    for t in tasks:
        rem_raw = t.get("due_at") or t.get("remind_at") or t.get("reminder_at")
        if not rem_raw or t.get("reminded") is True:
            continue
        try:
            rem_dt = datetime.fromisoformat(str(rem_raw).replace("Z", "+00:00"))
            rem_mm = rem_dt.replace(tzinfo=MM_TZ) if rem_dt.tzinfo is None else rem_dt.astimezone(MM_TZ)
        except Exception:
            continue

        if rem_mm > now_mm:
            continue

        title = t.get("title", "Task")
        clean_reason, cat, prio = _unpack_task_meta(t)
        use_maung = (cat in ("health", "family")) or _is_health_or_family_task(title, clean_reason)
        prefix = "မောင်ရေ — " if use_maung else ""
        ending = "နော်" if use_maung else "ရှင်"
        mm_cal_short = format_myanmar_date_short(rem_mm)
        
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
            sum_txt = await asyncio.to_thread(
                get_group_report,
                exact_group_name=None,
                day_mode="today",
                user_query=f"{query_text} today management report for AGM and UMG".strip(),
            )
            msg += f"\n\n👔 Management / UMG Report\n{sum_txt or 'မှတ်တမ်း မတွေ့ပါရှင်။'}"
        elif is_all_summary or "group summary" in low_title:
            sum_txt = await asyncio.to_thread(generate_all_groups_summary, "today")
            msg += f"\n\n📊 All Groups Summary\n{sum_txt or 'မှတ်တမ်း မတွေ့ပါရှင်။'}"
        elif is_single_or_any_report:
            sum_txt = await asyncio.to_thread(
                get_group_report,
                exact_group_name=None,
                day_mode="today",
                user_query=f"{query_text} today report".strip(),
            )
            msg += f"\n\n📊 Group Report\n{sum_txt or 'မှတ်တမ်း မတွေ့ပါရှင်။'}"

        rep_type = (t.get("repeat_type") or "once").strip().lower()
        next_rem_dt = _compute_next_repeat_datetime(rem_mm, rep_type, now_mm)

        await _send_bot_long_message(bot, int(ADMIN_USER_ID), msg)
        task_id = t["id"]
        upd_iso = now_mm.isoformat()
        if next_rem_dt:
            nxt_iso = next_rem_dt.isoformat()
            await asyncio.to_thread(
                lambda tid=task_id, n_iso=nxt_iso, u_iso=upd_iso: supabase.table("tasks").update({
                    "due_at": n_iso,
                    "reminded": False,
                    "updated_at": u_iso,
                }).eq("id", tid).execute()
            )
        else:
            await asyncio.to_thread(
                lambda tid=task_id, u_iso=upd_iso: supabase.table("tasks").update({
                    "reminded": True,
                    "updated_at": u_iso,
                }).eq("id", tid).execute()
            )
        sent_count += 1

    print(f"[reminder_worker] Done sent={sent_count}", flush=True)
        else:
            await asyncio.to_thread(
                lambda: supabase.table("tasks").update({
                    "reminded": True,
                    "updated_at": now_mm.isoformat(),
                }).eq("id", t["id"]).execute()
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    asyncio.run(run_once())


if __name__ == "__main__":
    main()
