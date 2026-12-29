import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone


MM_TZ = timezone(timedelta(hours=6, minutes=30))


def env_str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def send_telegram(
    token: str,
    chat_id: int | str,
    text: str,
    reply_markup: dict | None = None,
    parse_mode: str | None = None,
) -> None:
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = [text[i : i + 4000] for i in range(0, len(text), 4000)] or ["OK"]
    for idx, chunk in enumerate(chunks):
        body: dict = {
            "chat_id": chat_id,
            "text": chunk,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            body["parse_mode"] = parse_mode
        if reply_markup and idx == len(chunks) - 1:
            body["reply_markup"] = reply_markup
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            print(f"Telegram send error {e.code}: {err_body}")


def answer_callback(token: str, callback_query_id: str, text: str = "OK") -> None:
    if not token or not callback_query_id:
        return
    url = f"https://api.telegram.org/bot{token}/answerCallbackQuery"
    payload = json.dumps({"callback_query_id": callback_query_id, "text": text[:180]}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except Exception as e:
        print(f"answerCallbackQuery error: {e}")


def fb_draft_markup(job_id: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Publish Now", "callback_data": f"fbpub:now:{job_id}"},
                {"text": "✏️ Edit Text", "callback_data": f"fbpub:edit:{job_id}"},
            ],
            [
                {"text": "🕒 Schedule", "callback_data": f"fbpub:sched:{job_id}"},
                {"text": "❌ Cancel", "callback_data": f"fbpub:cancel:{job_id}"},
            ],
        ]
    }


def sports_guide_html() -> str:
    return (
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
        "<code>/sports Premier League | breaking | fb</code>\n\n"
        "7️⃣ <b>ရလဒ်နဲ့ ဈေးကွက် (Results & Odds):</b>\n"
        "<code>/results</code>"
    )


def sports_menu_markup() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "⚽ EPL Today (Predictions)", "callback_data": "spjob:predictions:epl_today"},
                {"text": "⚽ Bundesliga Today", "callback_data": "spjob:predictions:bundesliga"},
            ],
            [
                {"text": "⚽ La Liga Today", "callback_data": "spjob:predictions:laliga"},
                {"text": "⚽ Serie A Today", "callback_data": "spjob:predictions:seriea"},
            ],
            [
                {"text": "📋 Preview (EPL)", "callback_data": "spjob:preview:epl_today"},
                {"text": "📊 Results & Odds", "callback_data": "spjob:results_odds:all_leagues"},
            ],
            [
                {"text": "🚨 Football Breaking News", "callback_data": "spjob:breaking:breaking_fb"},
                {"text": "▶️ Run Worker Now", "callback_data": "spjob:run_only:run"},
            ],
        ]
    }


def _http_get_json(url: str, headers: dict[str, str]) -> list[dict]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _sports_db_config() -> tuple[str, str]:
    sp_url = env_str("SPORTS_SUPABASE_URL") or env_str("SUPABASE_URL")
    sp_key = (
        env_str("SPORTS_SUPABASE_SERVICE_ROLE_KEY")
        or env_str("SPORTS_SUPABASE_KEY")
        or env_str("SUPABASE_KEY")
    )
    return sp_url.rstrip("/"), sp_key


def _get_sports_job(job_id: str) -> dict | None:
    sp_url, sp_key = _sports_db_config()
    if not sp_url or not sp_key or not job_id.isdigit():
        return None
    url = f"{sp_url}/rest/v1/sports_media_jobs?id=eq.{int(job_id)}&select=*&limit=1"
    headers = {
        "apikey": sp_key,
        "Authorization": f"Bearer {sp_key}",
        "Accept": "application/json",
    }
    rows = _http_get_json(url, headers)
    return rows[0] if rows else None


def _find_pending_draft_job_by_status(statuses: list[str]) -> dict | None:
    sp_url, sp_key = _sports_db_config()
    if not sp_url or not sp_key or not statuses:
        return None
    in_list = ",".join(statuses)
    url = (
        f"{sp_url}/rest/v1/sports_media_jobs"
        f"?status=in.({urllib.parse.quote(in_list)})&order=updated_at.desc.nullslast,id.desc&limit=1"
    )
    headers = {
        "apikey": sp_key,
        "Authorization": f"Bearer {sp_key}",
        "Accept": "application/json",
    }
    try:
        rows = _http_get_json(url, headers)
        return rows[0] if rows else None
    except Exception as e:
        print(f"Pending draft lookup error: {e}")
        return None


def _patch_sports_job(job_id: str, values: dict) -> tuple[bool, str]:
    sp_url, sp_key = _sports_db_config()
    if not sp_url or not sp_key or not job_id.isdigit():
        return False, "SPORTS_SUPABASE_URL/KEY missing"
    url = f"{sp_url}/rest/v1/sports_media_jobs?id=eq.{int(job_id)}"
    payload = json.dumps(values).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "apikey": sp_key,
            "Authorization": f"Bearer {sp_key}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
        method="PATCH",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        return True, "updated"
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return False, f"HTTP {e.code}: {body[:160]}"
    except Exception as e:
        return False, str(e)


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


def _consume_pending_draft_input(token: str, chat_id: str | int, text: str) -> bool:
    if text.startswith("/"):
        return False

    editing_job = _find_pending_draft_job_by_status(["editing"])
    if editing_job:
        job_id = str(editing_job.get("id"))
        ok_db, info_db = _patch_sports_job(
            job_id,
            {
                "draft_message": text,
                "output_facebook": text,
                "status": "pending_approval",
                "error_log": None,
                "updated_at": datetime.now(MM_TZ).isoformat(),
            },
        )
        if ok_db:
            send_telegram(
                token,
                chat_id,
                f"✅ Draft #{job_id} ကို ပြင်ဆင်ပြီးပါပြီ။ Confirm / Schedule လုပ်ပါ —",
                reply_markup=fb_draft_markup(job_id),
            )
        else:
            send_telegram(token, chat_id, f"⚠️ Draft #{job_id} update မရပါ: {info_db}")
        return True

    sched_job = _find_pending_draft_job_by_status(["sched_wait"])
    if sched_job:
        job_id = str(sched_job.get("id"))
        dt_mm = _parse_schedule_time_mm(text)
        if not dt_mm:
            send_telegram(
                token,
                chat_id,
                "⚠️ Format မှားနေပါတယ်။ 2026-12-26 21:30 သို့မဟုတ် +30m / +2h ပုံစံနဲ့ ပြန်ပို့ပါ။",
            )
            return True
        ok_db, info_db = _patch_sports_job(
            job_id,
            {
                "status": "scheduled",
                "scheduled_at": dt_mm.isoformat(),
                "error_log": None,
                "updated_at": datetime.now(MM_TZ).isoformat(),
            },
        )
        if ok_db:
            send_telegram(
                token,
                chat_id,
                f"🕒 Job #{job_id} ကို {dt_mm.strftime('%Y-%m-%d %H:%M MMT')} မှာ တင်ဖို့ Schedule လုပ်ပြီးပါပြီ။",
            )
        else:
            send_telegram(token, chat_id, f"⚠️ Schedule update မရပါ: {info_db}")
        return True

    return False


def _publish_facebook_post(message: str, photo_b64: str | None = None) -> tuple[bool, str, str | None]:
    page_id = env_str("FB_PAGE_ID")
    access_token = env_str("FB_PAGE_ACCESS_TOKEN")
    if not page_id or not access_token:
        return False, "FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN missing", None

    if photo_b64:
        try:
            raw_bytes = base64.b64decode(photo_b64, validate=False)
            boundary = "----DispatchBoundary7MA4YWxkTrZu0gW"
            body = bytearray()
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(b'Content-Disposition: form-data; name="caption"\r\n\r\n')
            body.extend(message.encode("utf-8") + b"\r\n")
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(b'Content-Disposition: form-data; name="access_token"\r\n\r\n')
            body.extend(access_token.encode("utf-8") + b"\r\n")
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(b'Content-Disposition: form-data; name="source"; filename="post.jpg"\r\n')
            body.extend(b"Content-Type: image/jpeg\r\n\r\n")
            body.extend(raw_bytes + b"\r\n")
            body.extend(f"--{boundary}--\r\n".encode())
            req = urllib.request.Request(
                f"https://graph.facebook.com/v21.0/{page_id}/photos",
                data=bytes(body),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
            post_id = data.get("post_id") or data.get("id")
            if post_id:
                return True, f"FB photo post: {post_id}", str(post_id)
        except Exception as e:
            print(f"FB photo fallback error: {e}")

    form_data = urllib.parse.urlencode({"message": message, "access_token": access_token}).encode("utf-8")
    req = urllib.request.Request(
        f"https://graph.facebook.com/v21.0/{page_id}/feed",
        data=form_data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        post_id = data.get("id") or data.get("post_id")
        if post_id:
            return True, f"FB feed post: {post_id}", str(post_id)
        return False, f"FB response missing id: {data}", None
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return False, f"FB HTTP {e.code}: {err_body[:200]}", None
    except Exception as e:
        return False, str(e), None


def handle_fbpub_callback(token: str, cq_id: str, chat_id: str | int, cq_data: str) -> None:
    parts = cq_data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    job_id = parts[2] if len(parts) > 2 else ""
    print(f"fbpub callback: action={action} job_id={job_id}")

    job = _get_sports_job(job_id)
    if not job:
        answer_callback(token, cq_id, "Job not found")
        send_telegram(token, chat_id, f"⚠️ Job #{job_id} ကို Supabase ထဲမှာ မတွေ့ပါ။")
        return

    cur_status = str(job.get("status") or "").strip().lower()
    if action in ("edit", "sched", "smin") and cur_status == "published":
        answer_callback(token, cq_id, "Already published")
        send_telegram(token, chat_id, f"✅ Job #{job_id} က Facebook ပေါ် တင်ပြီးသားပါ။")
        return
    if action in ("edit", "sched", "smin") and cur_status == "cancelled":
        answer_callback(token, cq_id, "Already cancelled")
        send_telegram(token, chat_id, f"🗑 Job #{job_id} က Cancel လုပ်ပြီးသားပါ။")
        return

    if action == "now":
        msg = (job.get("draft_message") or job.get("output_facebook") or "").strip()
        if not msg:
            answer_callback(token, cq_id, "Empty draft")
            send_telegram(token, chat_id, f"⚠️ Job #{job_id} မှာ တင်ရမယ့် စာသား မရှိပါ။")
            return
        ok_fb, info_fb, post_id = _publish_facebook_post(msg, job.get("draft_photo_base64"))
        if ok_fb:
            _patch_sports_job(
                job_id,
                {
                    "status": "published",
                    "fb_post_id": post_id,
                    "delivered": True,
                    "error_log": None,
                    "updated_at": datetime.now(MM_TZ).isoformat(),
                },
            )
            answer_callback(token, cq_id, "Published!")
            send_telegram(token, chat_id, f"✅ Job #{job_id} Facebook ပေါ် တင်ပြီးပါပြီ။\n{info_fb}")
        else:
            _patch_sports_job(job_id, {"status": "failed", "error_log": info_fb[:300]})
            answer_callback(token, cq_id, "Publish failed")
            send_telegram(token, chat_id, f"❌ Job #{job_id} FB တင်မရပါ:\n{info_fb}")
        return

    if action == "cancel":
        ok_db, info_db = _patch_sports_job(
            job_id,
            {"status": "cancelled", "updated_at": datetime.now(MM_TZ).isoformat()},
        )
        answer_callback(token, cq_id, "Cancelled")
        status_txt = f"🗑 Job #{job_id} ကို Cancel လုပ်လိုက်ပါပြီ။" if ok_db else f"⚠️ Cancel error: {info_db}"
        send_telegram(token, chat_id, status_txt)
        return

    if action == "edit":
        ok_db, info_db = _patch_sports_job(
            job_id,
            {"status": "editing", "error_log": "EDIT_WAIT", "updated_at": datetime.now(MM_TZ).isoformat()},
        )
        answer_callback(token, cq_id, "Send edited text")
        if ok_db:
            send_telegram(token, chat_id, f"✏️ Job #{job_id} အတွက် ပြင်ဆင်ထားတဲ့ စာသားကို ပြန်ပို့ပေးပါ။")
        else:
            send_telegram(token, chat_id, f"⚠️ Edit state error: {info_db}")
        return

    if action == "sched":
        _patch_sports_job(
            job_id,
            {"status": "sched_wait", "error_log": "SCHED_WAIT", "updated_at": datetime.now(MM_TZ).isoformat()},
        )
        answer_callback(token, cq_id, "Choose schedule")
        kb = {
            "inline_keyboard": [
                [
                    {"text": "+30 Min", "callback_data": f"fbpub:smin:{job_id}:30"},
                    {"text": "+1 Hour", "callback_data": f"fbpub:smin:{job_id}:60"},
                    {"text": "+2 Hours", "callback_data": f"fbpub:smin:{job_id}:120"},
                ],
            ]
        }
        send_telegram(
            token,
            chat_id,
            f"🕒 Job #{job_id} ကို ခလုတ်နှိပ်ပြီး ရွေးပါ သို့မဟုတ် 2026-12-26 21:00 / +30m ရိုက်ပို့ပါ —",
            reply_markup=kb,
        )
        return

    if action == "smin" and len(parts) > 3 and parts[3].isdigit():
        target_dt = datetime.now(MM_TZ) + timedelta(minutes=int(parts[3]))
        ok_db, info_db = _patch_sports_job(
            job_id,
            {
                "status": "scheduled",
                "scheduled_at": target_dt.isoformat(),
                "error_log": None,
                "updated_at": datetime.now(MM_TZ).isoformat(),
            },
        )
        answer_callback(token, cq_id, "Scheduled!")
        if ok_db:
            send_telegram(
                token,
                chat_id,
                f"🕒 Job #{job_id} ကို {target_dt.strftime('%Y-%m-%d %H:%M MMT')} မှာ တင်ဖို့ Schedule လုပ်ပြီးပါပြီ။",
            )
        else:
            send_telegram(token, chat_id, f"⚠️ Schedule error: {info_db}")
        return

    answer_callback(token, cq_id, "Unknown action")


def fetch_tasks_summary() -> str:
    supabase_url = env_str("SUPABASE_URL")
    supabase_key = env_str("SUPABASE_KEY")
    if not supabase_url or not supabase_key:
        return "Supabase env မစုံသေးပါ။ (SUPABASE_URL / SUPABASE_KEY စစ်ပါ)"

    base = supabase_url.rstrip("/")
    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Accept": "application/json",
    }

    endpoints = [
        f"{base}/rest/v1/tasks?select=id,title,status&order=id.desc&limit=10",
        f"{base}/rest/v1/tasks?select=*&limit=10",
    ]

    last_err = None
    rows = None
    for ep in endpoints:
        try:
            rows = _http_get_json(ep, headers)
            break
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            last_err = f"HTTP {e.code}: {body[:180]}"
            if e.code != 400:
                break
        except Exception as e:
            last_err = str(e)
            break

    if rows is None:
        return f"Tasks ဖတ်မရပါ: {last_err}"
    if not rows:
        return "Tasks ထဲမှာ လက်ရှိ မှတ်တမ်း မရှိပါ။"

    lines = ["📋 Tasks (Latest 10):"]
    for r in rows:
        title = r.get("title") or r.get("text") or r.get("name") or r.get("id")
        status = r.get("status", "open")
        lines.append(f"- [{status}] {title}")
    return "\n".join(lines)


def _resolve_topic(topic_code: str) -> str:
    topic_map = {
        "epl_today": "Premier League today",
        "bundesliga": "Bundesliga today",
        "laliga": "La Liga today",
        "seriea": "Serie A today",
        "all_leagues": "Premier League La Liga Serie A Bundesliga Ligue 1",
        "breaking_fb": "football transfer injury manager",
    }
    return topic_map.get(topic_code, topic_code)


def _normalize_mode_and_platform(raw_mode: str, raw_plat: str) -> tuple[str, list[str]]:
    mode_map = {
        "preview": "preview",
        "pre": "preview",
        "post": "post",
        "news": "news",
        "transfer": "transfers",
        "transfers": "transfers",
        "debate": "debate",
        "predictions": "predictions",
        "prediction": "predictions",
        "live": "live",
        "breaking": "breaking",
        "banter": "banter",
        "results_odds": "results_odds",
        "results": "results_odds",
    }
    plat_map = {
        "fb": "facebook",
        "facebook": "facebook",
        "tt": "tiktok",
        "tiktok": "tiktok",
        "yt": "youtube",
        "youtube": "youtube",
    }
    mode = mode_map.get((raw_mode or "").strip().lower(), "preview")
    first_plat = (raw_plat or "facebook").split(",")[0].strip().lower()
    plat = plat_map.get(first_plat, "facebook")
    return mode, [plat]


def insert_sports_job(
    job_type: str,
    topic: str,
    user_id: str,
    platforms: list[str] | None = None,
) -> tuple[bool, str]:
    sp_url, sp_key = _sports_db_config()
    if not sp_url or not sp_key:
        return False, "SPORTS_SUPABASE_URL/KEY missing"

    resolved_topic = _resolve_topic(topic)
    row: dict = {
        "topic": resolved_topic,
        "platforms": platforms or ["facebook"],
        "job_type": job_type,
        "status": "queued",
        "delivered": False,
    }
    if user_id.isdigit():
        row["requested_by"] = int(user_id)

    url = f"{sp_url}/rest/v1/sports_media_jobs"
    payload = json.dumps(row).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "apikey": sp_key,
            "Authorization": f"Bearer {sp_key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8") or "[]")
        job_id = data[0].get("id") if isinstance(data, list) and data else None
        return True, f"Job #{job_id}" if job_id else "queued"
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return False, f"HTTP {e.code}: {body[:160]}"
    except Exception as e:
        return False, str(e)


def trigger_sports_workflow() -> str:
    gh_token = env_str("GH_PAT") or env_str("GITHUB_TOKEN")
    gh_repo = env_str("GITHUB_REPOSITORY") or "coaung84-boop/my-telegram-agent"
    if not gh_token:
        return "Sports trigger မရပါ: GH_PAT secret မရှိပါ။"

    url = (
        f"https://api.github.com/repos/{gh_repo}"
        "/actions/workflows/sports_worker.yml/dispatches"
    )
    payload = json.dumps({"ref": "main"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        return "✅ Sports Worker စတင်ခိုင်းလိုက်ပါပြီ။"
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return f"❌ Sports trigger fail (HTTP {e.code}): {body[:180]}"
    except Exception as e:
        return f"❌ Sports trigger error: {e}"


def run_ai_summary(prompt: str) -> str:
    api_key = env_str("OPENROUTER_API_KEY")
    if not api_key:
        return "OPENROUTER_API_KEY မထည့်ရသေးပါ။"

    body = json.dumps(
        {
            "model": "openrouter/free",
            "messages": [
                {"role": "system", "content": "Reply concisely in Burmese."},
                {"role": "user", "content": prompt},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = (
            data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
        return content or "AI response ဗလာဖြစ်နေပါတယ်။"
    except Exception as e:
        return f"AI call error: {e}"


def menu_text() -> str:
    return (
        "🤖 My_assistant Commands\n"
        "- /ping : Dispatch ချိတ်ဆက်မှု စစ်ရန်\n"
        "- /tasks : Supabase task စာရင်း ကြည့်ရန်\n"
        "- /news <topic> : သတင်း/အကျဉ်းချုပ် မေးရန်\n"
        "- /ask <prompt> : AI ကို တိုက်ရိုက်မေးရန်\n"
        "- /sports : Sports Worker workflow ခေါ်ရန်\n"
        "- /results : ယမန်နေ့ ရလဒ်နဲ့ ဈေးကွက် ခေါ်ရန်\n"
        "- /getfile : GitHub ဖိုင်စာရင်းရွေးပြီး ဆွဲချရန်\n"
        "- /patch <file> : GitHub ဖိုင် SEARCH/REPLACE patch တင်ရန် (dispatch)"
    )


GITHUB_OPS_FILES = [
    "main.py",
    "config.py",
    "database.py",
    "ai_engine.py",
    "memory_manager.py",
    "task_manager.py",
    "group_news_search.py",
    "livescore_tracker.py",
    "voice_handler.py",
    "github_ops.py",
    "dispatch_runner.py",
    "sports_worker.py",
    "sports_media.py",
    "sports_data.py",
    "sports_highlights.py",
]


def send_telegram_document(
    token: str,
    chat_id: int | str,
    filename: str,
    content_bytes: bytes,
    caption: str = "",
) -> None:
    if not token or not chat_id:
        return
    boundary = "----DispatchDocBoundary987654321"
    body = bytearray()

    def _add_field(name: str, value: str) -> None:
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend(value.encode("utf-8") + b"\r\n")

    _add_field("chat_id", str(chat_id))
    if caption:
        _add_field("caption", caption[:1000])

    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'.encode("utf-8"))
    body.extend(b"Content-Type: text/x-python; charset=utf-8\r\n\r\n")
    body.extend(content_bytes + b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"Telegram sendDocument error {e.code}: {err_body}")


def _github_repo_and_token() -> tuple[str, str, str]:
    repo = env_str("GITHUB_REPO") or env_str("GITHUB_REPOSITORY") or "coaung84-boop/my-telegram-agent"
    token = env_str("GH_PAT") or env_str("GITHUB_TOKEN")
    branch = env_str("GITHUB_BRANCH") or "main"
    return repo, token, branch


def _fetch_github_file_bytes(filename: str) -> tuple[bool, bytes, str]:
    clean_name = (filename or "").strip().strip("`").lstrip("/")
    if clean_name not in GITHUB_OPS_FILES:
        return False, b"", f"'{clean_name}' ကို ခွင့်ပြုထားသော ဖိုင်စာရင်းထဲ မတွေ့ပါ။"

    repo, token, branch = _github_repo_and_token()
    if not token:
        return False, b"", "GH_PAT / GITHUB_TOKEN secret မရှိပါ။"

    url = f"https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(clean_name)}?ref={urllib.parse.quote(branch)}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        raw_b64 = (data.get("content") or "").replace("\n", "")
        content_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
        return True, content_bytes, f"{clean_name} ({branch})"
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return False, b"", f"GitHub read failed ({e.code}): {err_body[:180]}"
    except Exception as e:
        return False, b"", f"GitHub read error: {e}"


def getfile_menu_markup() -> dict:
    rows = []
    for i in range(0, len(GITHUB_OPS_FILES), 2):
        chunk = GITHUB_OPS_FILES[i : i + 2]
        row = [{"text": f"📄 {fn}", "callback_data": f"getfile:{fn}"[:64]} for fn in chunk]
        rows.append(row)
    return {"inline_keyboard": rows}



def _normalize_python_whitespace(code_text: str) -> str:
    cleaned = code_text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"[\u00a0\u200b\u200c\u200d\ufeff]", " ", cleaned)
    lines = []
    for ln in cleaned.split("\n"):
        stripped_leading = ln.lstrip("\t")
        tab_cnt = len(ln) - len(stripped_leading)
        fixed_ln = ("    " * tab_cnt) + stripped_leading
        lines.append(fixed_ln.rstrip())
    return "\n".join(lines) + ("\n" if cleaned.endswith("\n") else "")


def _parse_patch_hunks(raw_body: str) -> list[tuple[str, str]]:
    if not raw_body:
        return []
    hunks: list[tuple[str, str]] = []
    if "<<<<<<< SEARCH" in raw_body and "=======" in raw_body and ">>>>>>> REPLACE" in raw_body:
        pattern = re.compile(
            r"<{3,7}\s*SEARCH\s*\r?\n(.*?)\r?\n={3,}\s*\r?\n(.*?)\r?\n>{3,7}\s*REPLACE",
            re.DOTALL,
        )
        for m in pattern.finditer(raw_body):
            old_b = m.group(1).strip("\r\n")
            new_b = m.group(2).strip("\r\n")
            if old_b:
                hunks.append((old_b, new_b))
        if hunks:
            return hunks
    if "<<<OLD>>>" in raw_body and "<<<NEW>>>" in raw_body:
        chunks = raw_body.split("<<<OLD>>>")
        for part in chunks[1:]:
            if "<<<NEW>>>" not in part:
                continue
            old_raw, new_raw = part.split("<<<NEW>>>", 1)
            old_clean = old_raw.strip("\r\n")
            new_clean = new_raw.strip("\r\n")
            if old_clean:
                hunks.append((old_clean, new_clean))
    return hunks


def _align_new_block_indent(matched_old_block: str, new_block: str) -> str:
    old_lines = matched_old_block.splitlines()
    new_lines = new_block.splitlines()
    if not old_lines or not new_lines:
        return new_block
    first_old = old_lines[0]
    target_indent = " " * max(0, len(first_old) - len(first_old.lstrip(" ")))
    non_empty = [ln for ln in new_lines if ln.strip()]
    if not non_empty:
        return "\n".join(["" for _ in new_lines])
    min_new_indent = min((len(ln) - len(ln.lstrip(" ")) for ln in non_empty), default=0)
    aligned = []
    for ln in new_lines:
        if not ln.strip():
            aligned.append("")
        else:
            cur_ind = len(ln) - len(ln.lstrip(" "))
            rel_extra = max(0, cur_ind - min_new_indent)
            aligned.append(target_indent + (" " * rel_extra) + ln.lstrip(" "))
    return "\n".join(aligned)


def _find_matching_block_in_text(source_text: str, old_block: str) -> tuple[str | None, str]:
    src_norm = source_text.replace("\r\n", "\n")
    old_norm = old_block.replace("\r\n", "\n")
    if not old_norm.strip():
        return None, "အစားထိုးမယ့် မူရင်းစာသား (OLD/SEARCH) လိုအပ်ပါတယ်ရှင်"
    exact_cnt = src_norm.count(old_norm)
    if exact_cnt == 1:
        return old_norm, ""
    if exact_cnt > 1:
        return None, f"တူညီနေတဲ့ စာသား {exact_cnt} နေရာ တွေ့နေပါတယ်၊ ပိုတိကျအောင် ထည့်ပေးပါရှင်"
    old_lines = [ln.strip() for ln in old_norm.splitlines()]
    while old_lines and old_lines[0] == "":
        old_lines.pop(0)
    while old_lines and old_lines[-1] == "":
        old_lines.pop()
    src_lines = src_norm.splitlines()
    if not old_lines or len(src_lines) < len(old_lines):
        return None, "အစားထိုးမယ့် မူရင်းစာသားကို ဖိုင်ထဲမှာ မတွေ့ပါဘူးရှင်"
    n_old = len(old_lines)
    candidates = [
        "\n".join(src_lines[i : i + n_old])
        for i in range(len(src_lines) - n_old + 1)
        if [w.strip() for w in src_lines[i : i + n_old]] == old_lines
    ]
    if len(candidates) == 1:
        return candidates[0], ""
    if len(candidates) > 1:
        return None, f"Line-level မှာ တူညီနေတဲ့ စာသား {len(candidates)} နေရာ တွေ့နေပါတယ်"
    return None, "အစားထိုးမယ့် မူရင်းစာသားကို ဖိုင်ထဲမှာ မတွေ့ပါဘူးရှင်"


def _apply_hunks_to_source(source_text: str, hunks: list[tuple[str, str]]) -> tuple[bool, str, str]:
    cur_text = _normalize_python_whitespace(source_text)
    for idx, (old_b, new_b) in enumerate(hunks, start=1):
        old_clean = _normalize_python_whitespace(old_b).strip("\n")
        new_clean = _normalize_python_whitespace(new_b).strip("\n")
        matched_old, err = _find_matching_block_in_text(cur_text, old_clean)
        if not matched_old:
            return False, cur_text, f"Hunk #{idx}: {err}"
        aligned_new = _align_new_block_indent(matched_old, new_clean)
        cur_text = cur_text.replace(matched_old, aligned_new, 1)
    return True, _normalize_python_whitespace(cur_text), ""


def _fetch_github_file_with_sha(filename: str) -> tuple[bool, str, str, str]:
    clean_name = (filename or "").strip().strip("`").lstrip("/")
    if clean_name not in GITHUB_OPS_FILES:
        return False, "", "", f"'{clean_name}' ကို ခွင့်ပြုထားသော ဖိုင်စာရင်းထဲ မတွေ့ပါ။"
    repo, token, branch = _github_repo_and_token()
    if not token:
        return False, "", "", "GH_PAT / GITHUB_TOKEN secret မရှိပါ။"
    url = f"https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(clean_name)}?ref={urllib.parse.quote(branch)}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        raw_b64 = (data.get("content") or "").replace("\n", "")
        content_str = base64.b64decode(raw_b64).decode("utf-8") if raw_b64 else ""
        return True, content_str, str(data.get("sha") or ""), ""
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return False, "", "", f"GitHub read failed ({e.code}): {err_body[:180]}"
    except Exception as e:
        return False, "", "", f"GitHub read error: {e}"


def _commit_github_file(filename: str, new_content: str, commit_message: str, sha: str | None = None) -> tuple[bool, str]:
    clean_name = (filename or "").strip().strip("`").lstrip("/")
    if clean_name not in GITHUB_OPS_FILES:
        return False, f"'{clean_name}' ကို ခွင့်ပြုထားသော ဖိုင်စာရင်းထဲ မတွေ့ပါ။"
    repo, token, branch = _github_repo_and_token()
    if not token:
        return False, "GH_PAT / GITHUB_TOKEN secret မရှိပါ။"
    if not sha:
        ok_r, _, fetched_sha, err_r = _fetch_github_file_with_sha(clean_name)
        sha = fetched_sha if ok_r else None
    url = f"https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(clean_name)}"
    encoded = base64.b64encode(new_content.encode("utf-8")).decode("ascii")
    payload: dict = {
        "message": (commit_message or f"Patch {clean_name} via dispatch")[:120],
        "content": encoded,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        commit_sha = ((data.get("commit") or {}).get("sha") or "")[:7]
        return True, f"✅ `{clean_name}` ကို `{branch}` ပေါ် commit တင်ပြီးပါပြီ (`{commit_sha}`)"
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return False, f"GitHub commit failed ({e.code}): {err_body[:180]}"
    except Exception as e:
        return False, f"GitHub commit error: {e}"


def handle_patch_command_dispatch(token: str, chat_id: int | str, text: str) -> None:
    body = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
    if not body.strip():
        send_telegram(
            token,
            chat_id,
            "Patch အသုံးပြုပုံ:\n"
            "/patch sports_media.py | commit message\n"
            "<<<<<<< SEARCH\nမူရင်း code\n=======\nအသစ်ပြင်မယ့် code\n>>>>>>> REPLACE",
        )
        return
    first_line = body.splitlines()[0].strip()
    header_parts = [x.strip() for x in first_line.split("|", 1)]
    target_file = (header_parts[0] or "").strip().strip("`").lstrip("/")
    if not target_file.endswith(".py") and f"{target_file}.py" in GITHUB_OPS_FILES:
        target_file = f"{target_file}.py"
    commit_msg = header_parts[1] if len(header_parts) > 1 and header_parts[1] else f"Patch {target_file}"
    patch_body = body.split("\n", 1)[1] if "\n" in body else ""
    hunks = _parse_patch_hunks(patch_body)
    if not hunks:
        send_telegram(token, chat_id, "❌ SEARCH / REPLACE (သို့မဟုတ် OLD / NEW) block ကို မှန်ကန်စွာ ထည့်ပေးပါရှင်")
        return
    ok_r, orig_content, sha, err_r = _fetch_github_file_with_sha(target_file)
    if not ok_r:
        send_telegram(token, chat_id, f"❌ {err_r}")
        return
    ok_apply, updated_content, apply_err = _apply_hunks_to_source(orig_content, hunks)
    if not ok_apply:
        send_telegram(token, chat_id, f"❌ {apply_err}")
        return
    orig_lines_cnt = max(1, len(orig_content.splitlines()))
    new_lines_cnt = len(updated_content.splitlines())
    if orig_lines_cnt >= 20 and new_lines_cnt < int(orig_lines_cnt * 0.5):
        send_telegram(
            token,
            chat_id,
            f"❌ Safety guard: Line count လျော့နည်းလွန်းနေပါတယ် ({orig_lines_cnt} → {new_lines_cnt} lines)",
        )
        return
    if target_file.endswith(".py"):
        import ast as _ast
        try:
            _ast.parse(updated_content)
        except SyntaxError as se:
            send_telegram(token, chat_id, f"❌ SyntaxError line {se.lineno}: {se.msg}\nCommit မတင်ပါဘူးရှင်။")
            return
    ok_c, msg_c = _commit_github_file(target_file, updated_content, commit_msg, sha=sha)
    send_telegram(token, chat_id, msg_c if ok_c else f"❌ {msg_c}")


def main() -> None:
    token = env_str("MAIN_BOT_TOKEN") or env_str("TELEGRAM_BOT_TOKEN")
    admin_id = env_str("ADMIN_USER_ID")
    raw_payload = env_str("PAYLOAD_JSON", "{}")
    manual_text = env_str("MANUAL_TEXT")

    try:
        parsed = json.loads(raw_payload) if raw_payload else {}
    except json.JSONDecodeError:
        parsed = {}
    payload = parsed if isinstance(parsed, dict) else {}

    cq = payload.get("callback_query")
    if isinstance(cq, dict):
        cq_id = str(cq.get("id") or "")
        cq_data = str(cq.get("data") or "")
        cq_from = cq.get("from") or {}
        cq_user_id = str(cq_from.get("id") or admin_id)
        cq_chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id") or admin_id
        if admin_id and cq_user_id != admin_id:
            print(f"Ignored unauthorized callback user_id={cq_user_id}")
            return
        if cq_data.startswith("fbpub:"):
            handle_fbpub_callback(token, cq_id, cq_chat_id, cq_data)
            return
        if cq_data.startswith("spjob:"):
            parts = cq_data.split(":", 2)
            job_type = parts[1] if len(parts) > 1 else "preview"
            topic = parts[2] if len(parts) > 2 else "epl_today"
            if job_type == "run_only":
                trig = trigger_sports_workflow()
                answer_callback(token, cq_id, "Triggered!")
                send_telegram(token, cq_chat_id, trig)
                return
            ok_db, info_db = insert_sports_job(job_type, topic, cq_user_id)
            trig = trigger_sports_workflow()
            answer_callback(token, cq_id, "Queued!")
            db_line = f"🗄 {info_db} ({job_type}) queued" if ok_db else f"⚠️ DB skip: {info_db}"
            send_telegram(token, cq_chat_id, f"{db_line}\n{trig}")
            return
        if cq_data.startswith("getfile:"):
            target_fn = cq_data.split(":", 1)[1].strip()
            ok_f, raw_bytes, info_f = _fetch_github_file_bytes(target_fn)
            if not ok_f:
                answer_callback(token, cq_id, "Read failed")
                send_telegram(token, cq_chat_id, f"❌ {info_f}")
                return
            answer_callback(token, cq_id, f"Sending {target_fn}")
            send_telegram_document(token, cq_chat_id, target_fn, raw_bytes, caption=f"📄 {info_f}")
            return

    chat_type = str(payload.get("chat_type") or "private").strip().lower()
    if chat_type and chat_type != "private":
        print(f"Ignored non-private chat_type={chat_type}")
        return

    chat_id = payload.get("chat_id") or admin_id
    user_id = str(payload.get("user_id") or admin_id)
    text = (payload.get("text") or manual_text or "/menu").strip()

    if admin_id and user_id != admin_id:
        print(f"Ignored unauthorized user_id={user_id}")
        return

    if _consume_pending_draft_input(token, chat_id, text):
        return

    cmd_lower = text.lower()

    if cmd_lower == "/ping":
        send_telegram(token, chat_id, "pong — GitHub Actions dispatch ok.")
    elif cmd_lower in ("/menu", "/help", "/start"):
        send_telegram(token, chat_id, menu_text())
    elif cmd_lower.startswith("/tasks"):
        send_telegram(token, chat_id, fetch_tasks_summary())
    elif cmd_lower.startswith("/results"):
        arg = text[8:].strip()
        topic = arg or "Premier League La Liga Serie A Bundesliga Ligue 1 Champions League Europa League Conference League"
        ok_db, info_db = insert_sports_job("results_odds", topic, user_id, platforms=["facebook"])
        trig = trigger_sports_workflow()
        db_line = f"🗄 {info_db} (results_odds) queued" if ok_db else f"⚠️ DB skip: {info_db}"
        send_telegram(token, chat_id, f"{db_line}\n{trig}")
    elif cmd_lower.startswith("/patch"):
        handle_patch_command_dispatch(token, chat_id, text)
    elif cmd_lower.startswith("/getfile"):
        arg = text[8:].strip()
        if arg:
            ok_f, raw_bytes, info_f = _fetch_github_file_bytes(arg)
            if not ok_f:
                send_telegram(token, chat_id, f"❌ {info_f}")
            else:
                send_telegram_document(token, chat_id, arg.strip(), raw_bytes, caption=f"📄 {info_f}")
        else:
            send_telegram(
                token,
                chat_id,
                "ဆွဲချလိုသည့် ဖိုင်ကို ရွေးပါရှင်:",
                reply_markup=getfile_menu_markup(),
            )
    elif cmd_lower.startswith("/sports"):
        body = text[7:].strip()
        if "|" in body:
            parts = [p.strip() for p in body.split("|")]
            topic = parts[0] or "Premier League today"
            raw_mode = parts[1] if len(parts) > 1 else "preview"
            raw_plat = parts[2] if len(parts) > 2 else "facebook"
            job_type, platforms = _normalize_mode_and_platform(raw_mode, raw_plat)
            ok_db, info_db = insert_sports_job(job_type, topic, user_id, platforms=platforms)
            trig = trigger_sports_workflow()
            db_line = f"🗄 {info_db} ({job_type}) queued" if ok_db else f"⚠️ DB skip: {info_db}"
            send_telegram(token, chat_id, f"{db_line}\n{trig}")
        else:
            send_telegram(
                token,
                chat_id,
                sports_guide_html(),
                reply_markup=sports_menu_markup(),
                parse_mode="HTML",
            )
    elif cmd_lower.startswith("/news"):
        topic = text[5:].strip() or "Myanmar and international headlines"
        send_telegram(token, chat_id, run_ai_summary(f"Summarize key news about: {topic}"))
    elif cmd_lower.startswith("/ask"):
        question = text[4:].strip()
        send_telegram(token, chat_id, run_ai_summary(question) if question else "မေးခွန်းထည့်ပါ: /ask <text>")
    else:
        send_telegram(token, chat_id, run_ai_summary(text))


if __name__ == "__main__":
    main()


