import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sports_data import (
    supabase,
    SPORTS_BOT_TOKEN,
    MAIN_BOT_TOKEN,
    ADMIN_USER_ID,
    _now_mm_dt,
    _now_mm_str,
    _normalize_mode,
    _collect_live_match_snapshot,
    _match_football_data_event,
    _fetch_football_data_match_events,
    _fetch_rss_breaking_items,
    _fetch_the_news_api_items,
    _is_breaking_candidate,
    _breaking_dedup_key,
    _already_seen_breaking,
    _mark_seen_breaking,
    _poll_prematch_odds_cache,
    _poll_daily_results_odds,
)
from sports_publisher import (
    _build_media_package,
    _build_live_update_message,
    _normalize_live_match_key,
    _prepare_post_photo_bytes,
    _publish_facebook_feed,
    _publish_or_update_facebook_live,
    _send_telegram_text,
    _send_telegram_with_markup,
    _send_telegram_photo_with_markup,
)

FB_PAGE_ID = (
    os.getenv("SPORTS_FB_PAGE_ID", "").strip()
    or os.getenv("FB_PAGE_ID", "").strip()
)
FB_PAGE_ACCESS_TOKEN = (
    os.getenv("SPORTS_FB_PAGE_ACCESS_TOKEN", "").strip()
    or os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
)

WORKER_POLL_SECONDS = max(5, int(os.getenv("SPORTS_WORKER_POLL_SECONDS", "8")))
LIVE_POLL_SECONDS = max(25, int(os.getenv("SPORTS_LIVE_POLL_SECONDS", "60")))
BREAKING_POLL_SECONDS = max(180, int(os.getenv("SPORTS_BREAKING_POLL_SECONDS", "900")))
ENABLE_AUTO_BREAKING = (os.getenv("SPORTS_AUTO_BREAKING", "false").strip().lower() in ("1", "true", "yes", "on"))
AUTO_PUBLISH_FB = (os.getenv("SPORTS_AUTO_PUBLISH_FB", "false").strip().lower() in ("1", "true", "yes", "on"))


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def _start_health_server():
    port_raw = (os.getenv("PORT") or "").strip()
    if not port_raw.isdigit():
        return
    port = int(port_raw)
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        print(f"[sports_worker] Health HTTP server listening on 0.0.0.0:{port}", flush=True)
    except Exception as e:
        print(f"[sports_worker] Health server warning: {e}", flush=True)


def _mark_job(job_id, payload: dict):
    if not supabase:
        return
    try:
        supabase.table("sports_media_jobs").update(payload).eq("id", job_id).execute()
    except Exception as e:
        print(f"[sports_worker] Failed updating job {job_id}: {e}", flush=True)


def _notify_user(job: dict, text: str):
    chat_id = job.get("requested_by") or ADMIN_USER_ID
    if not chat_id:
        return
    _send_telegram_text(chat_id, text)


def _notify_user_with_approval(job: dict, text: str, photo_bytes: bytes | None = None):
    chat_id = job.get("requested_by") or ADMIN_USER_ID
    if not chat_id:
        return
    job_id = job.get("id")
    markup = {
        "inline_keyboard": [[
            {"text": "✅ FB တင်မည်", "callback_data": f"fbpub:approve:{job_id}"},
            {"text": "✏️ ပြင်မည်", "callback_data": f"fbpub:edit:{job_id}"},
            {"text": "❌ ပယ်ဖျက်", "callback_data": f"fbpub:cancel:{job_id}"},
        ]]
    }
    if photo_bytes:
        sent_photo = _send_telegram_photo_with_markup(chat_id, photo_bytes, text, markup)
        if sent_photo:
            return
    _send_telegram_with_markup(chat_id, text, markup)


def _upsert_live_tracker(
    job: dict,
    match_key: str,
    fb_post_id: str | None,
    last_sig: str,
    is_finished: bool,
    last_message: str = "",
):
    if not supabase:
        return
    now_iso = _now_mm_dt().isoformat()
    row = {
        "match_key": match_key,
        "topic": (job.get("topic") or "")[:200],
        "fb_post_id": fb_post_id,
        "last_message": (last_message or "")[:2000],
        "last_signature": last_sig[:500],
        "is_tracking": not bool(is_finished),
        "last_checked_at": now_iso,
        "updated_at": now_iso,
    }
    try:
        supabase.table("sports_live_posts").upsert(row, on_conflict="match_key").execute()
    except Exception as e:
        print(f"[sports_worker] Live tracker upsert warning: {e}", flush=True)


def _process_one_job(job: dict):
    job_id = job.get("id")
    topic = (job.get("topic") or "").strip()
    mode = _normalize_mode(job.get("job_type"))
    platforms = job.get("platforms") if isinstance(job.get("platforms"), list) else ["facebook"]

    if not topic:
        _mark_job(job_id, {
            "status": "failed",
            "error_log": "Topic is empty",
            "updated_at": _now_mm_dt().isoformat(),
        })
        return

    _mark_job(job_id, {
        "status": "processing",
        "updated_at": _now_mm_dt().isoformat(),
    })

    try:
        if mode == "live":
            fd_match, fd_blob, is_fin = _match_football_data_event(topic)
            snap = _collect_live_match_snapshot(topic)
            fd_sig = fd_blob.split(" :: ", 1)[0] if " :: " in fd_blob else ""
            fd_detail = fd_blob.split(" :: ", 1)[1] if " :: " in fd_blob else fd_blob
            if fd_match and fd_match.get("id"):
                ev_txt = _fetch_football_data_match_events(fd_match.get("id"))
                if ev_txt:
                    fd_detail = f"{fd_detail}\n\n[Match Events]\n{ev_txt}"
            msg = _build_live_update_message(topic, snap, fd_detail, update_count=1, is_finished=is_fin)
            fb_ok, fb_ref, _ = _publish_or_update_facebook_live(
                FB_PAGE_ID,
                FB_PAGE_ACCESS_TOKEN,
                None,
                msg,
            )
            match_key = _normalize_live_match_key(topic)
            sig = fd_sig or f"snap:{hash(snap[:1200])}"
            _upsert_live_tracker(
                job,
                match_key,
                fb_ref if fb_ok else None,
                sig,
                is_fin,
                last_message=msg,
            )

            if fb_ok:
                _mark_job(job_id, {
                    "status": "published",
                    "delivered": True,
                    "fb_post_id": fb_ref,
                    "draft_message": msg[:2150],
                    "output_facebook": msg[:2150],
                    "error_log": None,
                    "updated_at": _now_mm_dt().isoformat(),
                })
                _notify_user(
                    job,
                    f"🔴 Live Tracker စတင်ပြီး FB တင်ပြီးပါပြီ! (Job #{job_id})\n"
                    f"Post ID: {fb_ref}\n"
                    f"Status: {'Finished' if is_fin else 'Tracking live every ' + str(LIVE_POLL_SECONDS) + 's'}\n\n"
                    f"{msg[:1200]}",
                )
            else:
                _mark_job(job_id, {
                    "status": "failed",
                    "delivered": False,
                    "draft_message": msg[:2150],
                    "error_log": f"FB live post failed: {fb_ref}",
                    "updated_at": _now_mm_dt().isoformat(),
                })
                _notify_user(job, f"❌ Live FB တင်မရပါ (Job #{job_id}): {fb_ref}")
            return

        pkg = _build_media_package(topic=topic, mode=mode, platforms=platforms)
        fb_caption = (pkg.get("fb_caption") or "").strip()

        if mode == "preview":
            _mark_job(job_id, {
                "status": "done",
                "delivered": True,
                "draft_message": fb_caption[:2150],
                "output_facebook": fb_caption[:2150],
                "error_log": None,
                "updated_at": _now_mm_dt().isoformat(),
            })
            _notify_user(
                job,
                f"✅ Sports Preview Ready (Job #{job_id} • {topic})\n\n{fb_caption[:3400]}",
            )
            return

        photo_bytes = _prepare_post_photo_bytes(topic, fb_caption, mode=mode)

        if not AUTO_PUBLISH_FB:
            _mark_job(job_id, {
                "status": "pending_approval",
                "delivered": False,
                "draft_message": fb_caption[:2150],
                "output_facebook": fb_caption[:2150],
                "error_log": None,
                "updated_at": _now_mm_dt().isoformat(),
            })
            _notify_user_with_approval(
                job,
                f"📝 Sports Post အသင့်ဖြစ်ပါပြီ (Job #{job_id} • {mode})\n"
                f"Topic: {topic}\n\n"
                f"{fb_caption[:900]}",
                photo_bytes=photo_bytes,
            )
            return

        fb_ok, fb_ref = _publish_facebook_feed(FB_PAGE_ID, FB_PAGE_ACCESS_TOKEN, fb_caption, photo_bytes=photo_bytes)
        if fb_ok:
            _mark_job(job_id, {
                "status": "published",
                "delivered": True,
                "fb_post_id": fb_ref,
                "draft_message": fb_caption[:2150],
                "output_facebook": fb_caption[:2150],
                "error_log": None,
                "updated_at": _now_mm_dt().isoformat(),
            })
            _notify_user(
                job,
                f"✅ Facebook Page မှာ တိုက်ရိုက်တင်ပြီးပါပြီ! (Job #{job_id})\n"
                f"Post ID: {fb_ref}\n\n"
                f"{fb_caption[:1200]}",
            )
        else:
            _mark_job(job_id, {
                "status": "failed",
                "delivered": False,
                "draft_message": fb_caption[:2150],
                "error_log": f"FB publish failed: {fb_ref}",
                "updated_at": _now_mm_dt().isoformat(),
            })
            _notify_user(job, f"❌ Facebook တင်မရပါ (Job #{job_id}): {fb_ref}")

    except Exception as e:
        print(f"[sports_worker] Error processing job {job_id}: {e}", flush=True)
        _mark_job(job_id, {
            "status": "failed",
            "delivered": False,
            "error_log": str(e)[:500],
            "updated_at": _now_mm_dt().isoformat(),
        })
        _notify_user(job, f"❌ Sports job #{job_id} error: {str(e)[:300]}")


def _process_due_scheduled_jobs():
    if not supabase:
        return
    try:
        now_iso = _now_mm_dt().isoformat()
        res = (
            supabase.table("sports_media_jobs")
            .select("*")
            .eq("status", "scheduled")
            .lte("scheduled_at", now_iso)
            .order("scheduled_at", desc=False)
            .limit(5)
            .execute()
        )
        rows = res.data or []
        for row in rows:
            _mark_job(row["id"], {
                "status": "queued",
                "updated_at": now_iso,
            })
    except Exception as e:
        print(f"[sports_worker] Scheduled job check warning: {e}", flush=True)


def _poll_tracked_live_matches():
    if not supabase or not FB_PAGE_ID or not FB_PAGE_ACCESS_TOKEN:
        return
    try:
        res = (
            supabase.table("sports_live_posts")
            .select("*")
            .eq("is_tracking", True)
            .order("updated_at", desc=False)
            .limit(5)
            .execute()
        )
        rows = res.data or []
        for row in rows:
            topic = (row.get("topic") or "").strip()
            if not topic:
                continue
            fd_match, fd_blob, is_fin = _match_football_data_event(topic)
            snap = _collect_live_match_snapshot(topic)
            fd_sig = fd_blob.split(" :: ", 1)[0] if " :: " in fd_blob else ""
            fd_detail = fd_blob.split(" :: ", 1)[1] if " :: " in fd_blob else fd_blob
            if fd_match and fd_match.get("id"):
                ev_txt = _fetch_football_data_match_events(fd_match.get("id"))
                if ev_txt:
                    fd_detail = f"{fd_detail}\n\n[Match Events]\n{ev_txt}"

            new_sig = fd_sig or f"snap:{hash(snap[:1200])}"
            prev_sig = (row.get("last_signature") or "").strip()
            if new_sig == prev_sig and not is_fin:
                continue

            msg = _build_live_update_message(topic, snap, fd_detail, update_count=2, is_finished=is_fin)
            existing_post_id = row.get("fb_post_id")
            fb_ok, fb_ref, edited = _publish_or_update_facebook_live(
                FB_PAGE_ID,
                FB_PAGE_ACCESS_TOKEN,
                existing_post_id,
                msg,
            )
            if fb_ok:
                _upsert_live_tracker(
                    {"topic": topic},
                    row.get("match_key") or _normalize_live_match_key(topic),
                    fb_ref,
                    new_sig,
                    is_fin,
                    last_message=msg,
                )
                if ADMIN_USER_ID:
                    verb = "Edit" if edited else "New Post"
                    _send_telegram_text(
                        ADMIN_USER_ID,
                        f"⚽ Live Update ({verb}) • {topic}\nPost ID: {fb_ref}\n\n{msg[:1000]}",
                    )
    except Exception as e:
        print(f"[sports_worker] Live poll warning: {e}", flush=True)


def _poll_breaking_news():
    if not ENABLE_AUTO_BREAKING or not supabase:
        return
    try:
        items = _fetch_rss_breaking_items(limit_per_feed=8)
        if not items:
            items = _fetch_the_news_api_items()
        candidates = [it for it in items if _is_breaking_candidate(it)]
        for it in candidates[:3]:
            dkey = _breaking_dedup_key(it)
            if _already_seen_breaking(dkey):
                continue
            title = (it.get("title") or "").strip()
            summary = (it.get("summary") or "").strip()
            src_name = (it.get("source") or "Breaking").strip()
            topic_txt = f"{title} ({src_name}) - {summary}"[:240]
            ins = (
                supabase.table("sports_media_jobs")
                .insert({
                    "requested_by": int(ADMIN_USER_ID) if ADMIN_USER_ID.isdigit() else None,
                    "topic": topic_txt,
                    "platforms": ["facebook"],
                    "job_type": "breaking",
                    "status": "queued",
                    "delivered": False,
                    "updated_at": _now_mm_dt().isoformat(),
                })
                .execute()
            )
            job_id = (ins.data or [{}])[0].get("id")
            _mark_seen_breaking(it, dkey, job_id=job_id)
    except Exception as e:
        print(f"[sports_worker] Breaking poll warning: {e}", flush=True)


def _worker_loop():
    print(f"[sports_worker] Started at {_now_mm_str()} (poll={WORKER_POLL_SECONDS}s)", flush=True)
    if not supabase:
        print("[sports_worker] WARNING: Supabase client not initialized. Check SPORTS_SUPABASE_URL / SPORTS_SUPABASE_KEY.", flush=True)

    last_live_poll = 0.0
    last_breaking_poll = 0.0

    while True:
        try:
            now_mono = time.monotonic()
            _process_due_scheduled_jobs()
            _poll_prematch_odds_cache()
            _poll_daily_results_odds()

            if (now_mono - last_live_poll) >= LIVE_POLL_SECONDS:
                last_live_poll = now_mono
                _poll_tracked_live_matches()

            if (now_mono - last_breaking_poll) >= BREAKING_POLL_SECONDS:
                last_breaking_poll = now_mono
                _poll_breaking_news()

            if supabase:
                res = (
                    supabase.table("sports_media_jobs")
                    .select("*")
                    .eq("status", "queued")
                    .order("created_at", desc=False)
                    .limit(1)
                    .execute()
                )
                jobs = res.data or []
                for job in jobs:
                    _process_one_job(job)

        except Exception as e:
            print(f"[sports_worker] Loop error: {e}", flush=True)

        time.sleep(WORKER_POLL_SECONDS)


def main():
    _start_health_server()
    _worker_loop()


if __name__ == "__main__":
    main()
